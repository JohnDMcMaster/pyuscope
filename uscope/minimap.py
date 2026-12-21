"""
Low resolution stage "minimap" built by dead reckoning

Frames are downscaled and pasted into a sparse tiled canvas at the location
given by the stage position. No registration is done: accuracy is whatever
the stage and um/pixel calibration give

Coordinates
-stage: mm, (x, y) is the center of the field of view
-map: minimap pixels, u increases to the right, v increases down
    u = x / mm_per_pix
    v = -y / mm_per_pix for "ll" origin (stage +Y is image up)
    v = +y / mm_per_pix for "ul" origin (stage +Y is image down)
    This matches how the planner lays out images (see XYPlanner2P)

Pure numpy / PIL: no Qt
"""

from collections import OrderedDict
import bisect
import itertools
import math
import threading

import numpy as np
from PIL import Image

TILE_PIX = 256
# RGBA uint8 tiles
TILE_BYTES = TILE_PIX * TILE_PIX * 4
DEFAULT_MAX_BYTES = 256 * 1024 * 1024


def nice_mm_per_pix(fov_w_mm, target_pix=128):
    """
    Pick a round (1, 2, 5 * 10^n) resolution such that a field of view
    is roughly target_pix wide
    """
    assert fov_w_mm > 0
    raw = fov_w_mm / target_pix
    exp = math.floor(math.log10(raw))
    base = 10**exp
    for mult in (1, 2, 5, 10):
        if base * mult >= raw * 0.999:
            return base * mult
    return base * 10


def explore_axis(lo, hi, view, overlap):
    """
    Field of view centers (mm) covering [lo, hi] with at least overlap
    (fraction of view) between neighbors. Same spacing rule as PlannerAxis
    """
    span = hi - lo
    if span <= view:
        return [(lo + hi) / 2]
    ideal = 1.0 + (span - view) / ((1.0 - overlap) * view)
    # Within 1% of fitting: don't take an extra image
    n = max(1, int(math.ceil(ideal - 0.01)))
    if n == 1:
        return [(lo + hi) / 2]
    step = (span - view) / (n - 1)
    return [lo + view / 2 + i * step for i in range(n)]


def explore_points(x0,
                   y0,
                   x1,
                   y1,
                   fov_w,
                   fov_h,
                   overlap,
                   reverse_x=False,
                   serpentine=True):
    """
    Field of view centers covering the stage area (x0, y0) to (x1, y1) mm
    Row order follows the planner (XYPosGenerator): rows from -Y,
    each row from -X (+X if reverse_x), alternating direction if serpentine
    """
    xs = explore_axis(min(x0, x1), max(x0, x1), fov_w, overlap)
    ys = explore_axis(min(y0, y1), max(y0, y1), fov_h, overlap)
    if reverse_x:
        xs = xs[::-1]
    ret = []
    for row, y in enumerate(ys):
        row_xs = xs[::-1] if serpentine and row % 2 == 1 else xs
        ret += [(x, y) for x in row_xs]
    return ret


class PositionTimeline:
    """
    Stage positions reported while moving, by the time they were reported
    Thread safe: add() from the motion thread, at() from anywhere
    """

    def __init__(self, max_samples=10000):
        self.lock = threading.Lock()
        self.max_samples = max_samples
        self.ts = []
        self.xys = []

    def add(self, t, pos):
        with self.lock:
            # Status polls are sequential but be robust to clock hiccups
            if self.ts and t <= self.ts[-1]:
                return
            self.ts.append(t)
            self.xys.append((pos["x"], pos["y"]))
            if len(self.ts) > self.max_samples:
                drop = len(self.ts) - self.max_samples // 2
                del self.ts[:drop]
                del self.xys[:drop]

    def hold(self, t):
        """
        Still at the last reported position through t
        Reports stop once a move is done
        """
        with self.lock:
            if not self.ts or t <= self.ts[-1]:
                return
            self.ts.append(t)
            self.xys.append(self.xys[-1])

    def predict(self, t):
        """
        at(t), or extrapolated from the last two samples if t is after them
        (status reports are far apart: ex GRBL polls every 0.1 s)
        None if there aren't any
        """
        ret = self.at(t)
        if ret is not None:
            return ret
        with self.lock:
            if not self.ts or t < self.ts[0]:
                return None
            if len(self.ts) < 2:
                return self.xys[-1]
            ta, tb = self.ts[-2], self.ts[-1]
            (xa, ya), (xb, yb) = self.xys[-2], self.xys[-1]
        f = (t - tb) / (tb - ta)
        return xb + f * (xb - xa), yb + f * (yb - ya)

    def at(self, t):
        """
        Linearly interpolated (x, y) at time t
        None if t isn't between two samples
        """
        with self.lock:
            i = bisect.bisect_left(self.ts, t)
            if i == 0 or i >= len(self.ts):
                return None
            ta, tb = self.ts[i - 1], self.ts[i]
            (xa, ya), (xb, yb) = self.xys[i - 1], self.xys[i]
        f = (t - ta) / (tb - ta)
        return xa + f * (xb - xa), ya + f * (yb - ya)


def row_axis(row):
    """Axis a pushbroom row sweeps: "x" (default) or "y" """
    return row.get("axis", "x")


def row_across(row):
    """The fixed axis of a pushbroom row"""
    return "y" if row_axis(row) == "x" else "x"


def row_pos(row, along):
    """Stage position at along (mm on the swept axis) of a pushbroom row"""
    return {row_axis(row): along, row_across(row): row[row_across(row)]}


def row_direction(row, default=-1):
    """+1 / -1: the way a pushbroom row sweeps"""
    if row["end"] == row["start"]:
        return default
    return 1 if row["end"] > row["start"] else -1


def canonical_frame(small, axis):
    """
    Frame oriented so that the swept axis is columns increasing toward +axis
    (as an x sweep's frames already are): placement only deals in columns
    Stage +Y is image up (ll origin)
    """
    if axis == "x":
        return small
    return np.rot90(small, -1)


def canonical_strip(small, axis, col0, col1):
    """
    Part of a frame (as taken) that is columns col0:col1 of its
    canonical_frame(), and how far (canonical columns) its center is from
    the frame's along the swept axis
    """
    offset = (col0 + col1) / 2 - canonical_frame(small, axis).shape[1] / 2
    if axis == "x":
        return np.ascontiguousarray(small[:, col0:col1]), offset
    h = small.shape[0]
    return np.ascontiguousarray(small[h - col1:h - col0]), offset


def pushbroom_rows(x0, y0, x1, y1, fov_w, fov_h, overlap, direction):
    """
    Sweeps covering the stage area (x0, y0) to (x1, y1) mm
    Each starts and stops still at frame centers start / end: frames are
    placed by image shifts so speeding up / slowing down is fine
    direction: -1 => sweep toward -X, +1 => toward +X
    Return [{"y", "start", "end"}, ...] rows from -Y
    """
    assert direction in (-1, +1)
    xa, xb = min(x0, x1), max(x0, x1)
    ys = explore_axis(min(y0, y1), max(y0, y1), fov_h, overlap)
    # Centers whose fields of view cover [xa, xb]
    ca = xa + fov_w / 2
    cb = xb - fov_w / 2
    if ca > cb:
        ca = cb = (xa + xb) / 2
    start, end = (ca, cb) if direction > 0 else (cb, ca)
    ret = []
    for y in ys:
        ret.append({"y": y, "start": start, "end": end})
    return ret


def pushbroom_resolution(resolutions, current_wh, cropped_w, min_w):
    """
    Lowest camera resolution whose frames are still at least min_w pixels
    wide after crop: faster frame rate
    resolutions: [(w, h), ...] the camera can select
    Only binned versions of the current mode: same aspect ratio and evenly
    dividing the largest such mode. Others may see a different part of the
    sensor (field of view isn't recalculated per resolution)
    cropped_w: current frame width after crop
    Return (w, h) or None to keep the current resolution
    """
    cw, ch = current_wh
    same = [(w, h) for w, h in resolutions if w * ch == h * cw]
    if not same:
        return None
    biggest = max(same)[0]
    if biggest % cw:
        return None
    # Never up: slower
    ok = [(w, h) for w, h in same
          if w <= cw and biggest % w == 0 and cropped_w * w / cw >= min_w]
    if not ok:
        return None
    ret = min(ok)
    return None if ret == tuple(current_wh) else ret


def pushbroom_time(rows, pos, velocity, move_time, row_overhead):
    """
    Seconds to sweep rows from stage position pos {"x", "y"}
    Each row: move to its start, sweep at velocity
    move_time(src, dst, velocity): see MotionHAL.estimate_move_time()
    row_overhead: still frames, ...
    """
    ret = 0.0
    pos = {"x": pos["x"], "y": pos["y"]}
    for row in rows:
        start = row_pos(row, row["start"])
        end = row_pos(row, row["end"])
        ret += move_time(pos, start, None)
        ret += move_time(start, end, velocity)
        ret += row_overhead
        pos = end
    return ret


class PushbroomRow:
    """
    Decide which columns of each frame of a sweep to paste
    Each frame contributes a strip around its center: the sharpest, least
    vignetted part. The first and last frames also fill out the row ends
    """

    def __init__(self, start, end, direction):
        self.start = start
        self.end = end
        self.direction = direction
        self.last_x = None
        # Stage x painted up to (along the sweep)
        self.covered = None
        self.done = False

    def strips(self, xs, width, mm_per_pix):
        """
        xs: frame center stage positions (mm) in the order they were taken
        width: frame width in map pixels
        Return [(index into xs, col0, col1), ...] columns of frames to paste
        Columns increase toward +X
        """
        d = self.direction
        first = None
        for i, x in enumerate(xs):
            if d * (x - self.start) >= 0:
                # The last frame running up covers the start of the row
                first = max(0, i - 1)
                break
        if first is None:
            return []
        # Don't paint past the selected area
        half = width * mm_per_pix / 2
        lo = min(self.start - d * half, self.end + d * half)
        hi = max(self.start - d * half, self.end + d * half)
        ret = []
        for i in range(first, len(xs)):
            cols = self.strip(xs[i], width, mm_per_pix, last=i == len(xs) - 1)
            if cols is None:
                break
            x = xs[i]
            col_lo = int(math.floor((lo - x) / mm_per_pix + width / 2))
            col_hi = int(math.ceil((hi - x) / mm_per_pix + width / 2))
            col0, col1 = max(cols[0], col_lo), min(cols[1], col_hi)
            if col0 < col1:
                ret.append((i, col0, col1))
        return ret

    def strip(self, x, width, mm_per_pix, last=False):
        """
        Next frame of the sweep, see strips()
        last: no more frames. Ex: the still frame at the end, placed a
            hair short of it
        Return (col0, col1) or None once past the end of the row
        """
        if self.done:
            return None
        d = self.direction
        c = width / 2
        if self.last_x is None:
            # The whole frame fills out the start of the row
            # Frames after it repaint from its center on
            self.last_x = self.covered = x
            return 0, width
        # Paint from where the last frame stopped (+1 pixel so rounding
        # doesn't leave gaps) to a bit ahead of center
        back = d * (self.covered - x) / mm_per_pix - 1
        lead = 0.5 * abs(x - self.last_x) / mm_per_pix + 1
        self.last_x = x
        if last or d * (x - self.end) >= 0:
            # Past the end: also fill out to the leading edge
            self.done = True
            lead = c
        near = min(width, max(0, int(math.floor(c + back))))
        far = min(width, max(0, int(math.ceil(c + lead))))
        self.covered = x + d * (far - c) * mm_per_pix
        if d > 0:
            return near, far
        return width - far, width - near


def frame_shifts(grays, expected=None, max_residual=None):
    """
    X shift (pixels) of each frame relative to the one before
    grays: HxW float32 arrays, ex: from pushbroom_gray()
    expected: rough shift of each frame (ex: from stage positions)
        Periodic patterns (ex: memory arrays) alias shifts near their period:
        only the overlap at the expected shift is correlated
    max_residual: use the expected shift when the image disagrees by more
        (ex: featureless area)
    Image content moves toward -columns as the stage moves +X
    """
    import cv2
    if not grays:
        return []
    if expected is None:
        expected = [0] * (len(grays) - 1)
    width = grays[0].shape[1]
    windows = {}
    ret = []
    for a, b, e in zip(grays, grays[1:], expected):
        e = int(round(e))
        # Too little overlap to say anything better
        if abs(e) > width // 2:
            ret.append(float(e))
            continue
        if e >= 0:
            a, b = a[:, :width - e], b[:, e:]
        else:
            a, b = a[:, -e:], b[:, :width + e]
        a, b = np.ascontiguousarray(a), np.ascontiguousarray(b)
        window = windows.get(a.shape)
        if window is None:
            window = cv2.createHanningWindow(a.shape[::-1], cv2.CV_32F)
            windows[a.shape] = window
        (dx, _dy), _response = cv2.phaseCorrelate(a, b, window)
        if max_residual is not None and abs(dx) > max_residual:
            dx = 0.0
        ret.append(e + dx)
    return ret


def fuse_positions(stage_xs,
                   shifts,
                   mm_per_pix,
                   x_start,
                   x_end,
                   stage_pix=4.0,
                   shift_pix=0.5,
                   alias_pix=8.0,
                   window=5):
    """
    Stage x of each frame of a sweep
    stage_xs: x from status reports at each frame's exposure time (or None)
        Reports are too far apart to place moving frames to the pixel
        but they don't drift
    shifts: frame_shifts() of the frames: precise but periodic patterns
        occasionally alias by a period
    The first and last frames must be still at x_start and x_end
    *_pix: expected error of each (pixels)
    An aliased shift steps image positions away from the stage's by
    alias_pix or more, as seen over window frames either side: it's dropped
    Then least squares
    Return (xs, number of shifts dropped)
    """
    n = len(stage_xs)
    assert len(shifts) == n - 1
    stage = list(stage_xs)
    stage[0], stage[-1] = x_start, x_end
    keep = [True] * len(shifts)
    for _i in range(len(shifts)):
        # Image position less stage position, bridging dropped shifts by stage
        ximg = x_start
        diffs = [0.0]
        for i, dx in enumerate(shifts):
            if keep[i] or stage[i] is None or stage[i + 1] is None:
                ximg -= dx * mm_per_pix
            else:
                ximg += stage[i + 1] - stage[i]
            diffs.append(None if stage[i +
                                       1] is None else (ximg - stage[i + 1]) /
                         mm_per_pix)
        worst = None
        for i in range(len(shifts)):
            if not keep[i]:
                continue
            before = [
                d for d in diffs[max(0, i + 1 - window):i + 1] if d is not None
            ]
            after = [d for d in diffs[i + 1:i + 1 + window] if d is not None]
            if not before or not after:
                continue
            step = abs(float(np.median(after)) - float(np.median(before)))
            if worst is None or step > worst[1]:
                worst = (i, step)
        if worst is None or worst[1] < alias_pix:
            break
        keep[worst[0]] = False

    rows = []
    rhs = []

    def add(coefs, value, sigma):
        row = np.zeros(n)
        for i, c in coefs:
            row[i] = c / sigma
        rows.append(row)
        rhs.append(value / sigma)

    for i, x in enumerate(stage_xs):
        if x is not None:
            add([(i, 1.0)], x, stage_pix * mm_per_pix)
    add([(0, 1.0)], x_start, shift_pix * mm_per_pix)
    add([(n - 1, 1.0)], x_end, shift_pix * mm_per_pix)
    for i, dx in enumerate(shifts):
        if keep[i]:
            add([(i, -1.0), (i + 1, 1.0)], -dx * mm_per_pix,
                shift_pix * mm_per_pix)
    xs = np.linalg.lstsq(np.array(rows), np.array(rhs), rcond=None)[0]
    return [float(x) for x in xs], keep.count(False)


def pushbroom_gray(small):
    """Map resolution RGB frame => what fit_latency() correlates"""
    return np.asarray(small, dtype=np.float32).mean(axis=2).astype(np.float32)


def fit_latency(times,
                shifts,
                timeline,
                mm_per_pix,
                x_start,
                x_end=None,
                lo=-0.1,
                hi=0.5,
                step=0.002,
                axis="x"):
    """
    Camera latency: how long before time.time() at arrival a frame was exposed
    Relative to status report times, which arrive after the position was
    sampled: can come out a bit negative for a fast camera
    times: arrival time of each frame. The first frames should be from before
        the stage starts moving (from x_start)
    shifts: frame_shifts() of those frames
    x_end: the last frame is still there: scale image travel to match
        (field of view calibration is off a bit at some camera resolutions)
    Image positions are dead reckoned from x_start by the frame to frame
    shifts. Only speed changes (start / stop) tell latencies apart
    axis: the swept axis (x_start etc are along it)
    Return (latency, median error mm) or None if nothing fits
    """
    i_axis = 1 if axis == "y" else 0
    ximg = [x_start]
    for dx in shifts:
        ximg.append(ximg[-1] - dx * mm_per_pix)
    if x_end is not None and ximg[-1] != x_start:
        scale = (x_end - x_start) / (ximg[-1] - x_start)
        ximg = [x_start + (x - x_start) * scale for x in ximg]
    best = None
    for i in range(int(round((hi - lo) / step)) + 1):
        latency = lo + i * step
        errs = []
        for t, x in zip(times, ximg):
            p = timeline.at(t - latency)
            if p is not None:
                errs.append(abs(p[i_axis] - x))
        # Most frames must be explained, not just a few at the ends
        if len(errs) < 0.8 * len(times):
            continue
        err = float(np.median(errs))
        if best is None or err < best[1]:
            best = (latency, err)
    return best


def selection_to_centers(x0, y0, x1, y1, fov_w, fov_h):
    """
    Planners take field of view centers: shrink a selected stage area (mm)
    so that the imaged area is the selection
    Return (x0, y0, x1, y1) with x0 <= x1, y0 <= y1
    """
    x0, x1 = min(x0, x1), max(x0, x1)
    y0, y1 = min(y0, y1), max(y0, y1)
    cx0, cx1 = x0 + fov_w / 2, x1 - fov_w / 2
    cy0, cy1 = y0 + fov_h / 2, y1 - fov_h / 2
    if cx0 > cx1:
        cx0 = cx1 = (x0 + x1) / 2
    if cy0 > cy1:
        cy0 = cy1 = (y0 + y1) / 2
    return cx0, cy0, cx1, cy1


def xy2p_roi(c0, c1, fov_w, fov_h):
    """
    Imaged area of an XY2P scan as a stage (x, y) polygon
    c0, c1: opposite corner field of view centers
    """
    x0 = min(c0[0], c1[0]) - fov_w / 2
    x1 = max(c0[0], c1[0]) + fov_w / 2
    y0 = min(c0[1], c1[1]) - fov_h / 2
    y1 = max(c0[1], c1[1]) + fov_h / 2
    return [(x0, y0), (x0, y1), (x1, y1), (x1, y0)]


def xy3p_roi(ll, ul, lr, fov_w, fov_h):
    """
    Imaged area of an XY3P scan as a stage (x, y) polygon
    ll, ul, lr: corner field of view centers. May be skewed
    """
    ll = (ll[0] - fov_w / 2, ll[1] - fov_h / 2)
    ul = (ul[0] - fov_w / 2, ul[1] + fov_h / 2)
    lr = (lr[0] + fov_w / 2, lr[1] - fov_h / 2)
    ur = (ul[0] + lr[0] - ll[0], ul[1] + lr[1] - ll[1])
    return [ll, ul, ur, lr]


class Tile:

    def __init__(self):
        self.rgba = np.zeros((TILE_PIX, TILE_PIX, 4), dtype=np.uint8)
        self.seq = 0
        # Painted area in local tile pixels: (u0, v0, u1, v1), exclusive end
        self.bbox = None

    def add_bbox(self, u0, v0, u1, v1):
        if self.bbox is None:
            self.bbox = (u0, v0, u1, v1)
        else:
            b = self.bbox
            self.bbox = (min(b[0], u0), min(b[1], v0), max(b[2],
                                                           u1), max(b[3], v1))


class MapCoords:

    def __init__(self, mm_per_pix, origin="ll"):
        assert mm_per_pix > 0
        assert origin in ("ll", "ul"), origin
        self.mm_per_pix = float(mm_per_pix)
        self.origin = origin

    def stage_to_map(self, x, y):
        u = x / self.mm_per_pix
        v = y / self.mm_per_pix
        if self.origin == "ll":
            v = -v
        return u, v

    def map_to_stage(self, u, v):
        x = u * self.mm_per_pix
        y = v * self.mm_per_pix
        if self.origin == "ll":
            y = -y
        return x, y

    def fov_map_rect(self, x, y, fov_w_mm, fov_h_mm):
        """
        Return (u0, v0, w, h) in map pixels of a field of view centered at x, y
        """
        cu, cv = self.stage_to_map(x, y)
        w = fov_w_mm / self.mm_per_pix
        h = fov_h_mm / self.mm_per_pix
        return cu - w / 2, cv - h / 2, w, h


class Minimap(MapCoords):

    def __init__(self,
                 mm_per_pix,
                 origin="ll",
                 max_bytes=DEFAULT_MAX_BYTES,
                 counter=None,
                 moving=False):
        """
        max_bytes: None => unlimited (ex: MinimapStack manages memory)
        counter: paste sequence numbers, shared to find the oldest tile across maps
        moving: frames taken while the stage was moving (may be blurred / misplaced)
        """
        super().__init__(mm_per_pix, origin)
        self.moving = moving
        if max_bytes is None:
            self.max_tiles = None
        else:
            self.max_tiles = max(1, int(max_bytes // TILE_BYTES))
        if counter is None:
            counter = itertools.count()
        self.counter = counter
        # (tu, tv) => Tile
        # Ordered least recently pasted first for eviction
        self.tiles = OrderedDict()
        # Tile keys changed (painted or evicted) since last pop_dirty()
        self.dirty = set()
        self.evictions = 0

    def scaled_wh(self, fov_w_mm, fov_h_mm):
        return (max(1, int(round(fov_w_mm / self.mm_per_pix))),
                max(1, int(round(fov_h_mm / self.mm_per_pix))))

    def downscale(self, image, fov_w_mm, fov_h_mm):
        """
        image: PIL image or HxWx3 / HxWx4 uint8 array as displayed
        Return HxWx3 uint8 array at minimap resolution
        Safe to call from any thread (doesn't touch the map)
        """
        if isinstance(image, np.ndarray):
            image = Image.fromarray(image)
        if image.mode != "RGB":
            image = image.convert("RGB")
        wh = self.scaled_wh(fov_w_mm, fov_h_mm)
        if image.size != wh:
            # reduce() first: much faster than a big BOX resize alone
            factor = min(image.size[0] // wh[0], image.size[1] // wh[1])
            if factor >= 2:
                image = image.reduce(factor)
            image = image.resize(wh, Image.BILINEAR)
        return np.asarray(image, dtype=np.uint8)

    def paste(self, small, x, y):
        """
        small: HxWx3 uint8 array at minimap resolution (see downscale())
        x, y: stage position (mm) at the center of the image
        """
        h, w = small.shape[0:2]
        cu, cv = self.stage_to_map(x, y)
        u0 = int(round(cu - w / 2))
        v0 = int(round(cv - h / 2))
        u1 = u0 + w
        v1 = v0 + h
        for tv in range(v0 // TILE_PIX, (v1 - 1) // TILE_PIX + 1):
            for tu in range(u0 // TILE_PIX, (u1 - 1) // TILE_PIX + 1):
                # Intersection in map pixels
                iu0 = max(u0, tu * TILE_PIX)
                iu1 = min(u1, (tu + 1) * TILE_PIX)
                iv0 = max(v0, tv * TILE_PIX)
                iv1 = min(v1, (tv + 1) * TILE_PIX)
                tile = self._get_tile((tu, tv))
                lu0 = iu0 - tu * TILE_PIX
                lu1 = iu1 - tu * TILE_PIX
                lv0 = iv0 - tv * TILE_PIX
                lv1 = iv1 - tv * TILE_PIX
                tile.rgba[lv0:lv1, lu0:lu1, 0:3] = small[iv0 - v0:iv1 - v0,
                                                         iu0 - u0:iu1 - u0]
                tile.rgba[lv0:lv1, lu0:lu1, 3] = 255
                tile.add_bbox(lu0, lv0, lu1, lv1)
                self.dirty.add((tu, tv))
        self._evict()

    def _get_tile(self, key):
        tile = self.tiles.get(key)
        if tile is None:
            tile = Tile()
            self.tiles[key] = tile
        else:
            self.tiles.move_to_end(key)
        tile.seq = next(self.counter)
        return tile

    def _evict(self):
        while self.max_tiles is not None and len(self.tiles) > self.max_tiles:
            self.evict_oldest()

    def oldest_seq(self):
        """Paste sequence number of the least recently pasted tile, or None"""
        for tile in self.tiles.values():
            return tile.seq
        return None

    def evict_oldest(self):
        key, _tile = self.tiles.popitem(last=False)
        self.dirty.add(key)
        self.evictions += 1

    def pop_dirty(self):
        """
        Return {(tu, tv): Tile or None (evicted)} changed since the last call
        """
        ret = dict([(key, self.tiles.get(key)) for key in self.dirty])
        self.dirty = set()
        return ret

    def clear(self):
        self.dirty.update(self.tiles.keys())
        self.tiles = OrderedDict()

    def empty(self):
        return len(self.tiles) == 0

    def memory_bytes(self):
        return len(self.tiles) * TILE_BYTES

    def tile_origin(self, key):
        """Map pixel of the tile's upper left corner"""
        return key[0] * TILE_PIX, key[1] * TILE_PIX

    def bounds(self):
        """
        Painted area as map pixels (u0, v0, u1, v1), exclusive end
        None if nothing painted
        """
        ret = None
        for (tu, tv), tile in self.tiles.items():
            if tile.bbox is None:
                continue
            b = tile.bbox
            this = (tu * TILE_PIX + b[0], tv * TILE_PIX + b[1],
                    tu * TILE_PIX + b[2], tv * TILE_PIX + b[3])
            if ret is None:
                ret = this
            else:
                ret = (min(ret[0], this[0]), min(ret[1], this[1]),
                       max(ret[2], this[2]), max(ret[3], this[3]))
        return ret

    def render(self, u0, v0, w, h):
        """
        Return an HxWx4 RGBA array of the given map area
        Unpainted area is transparent (all zero)
        """
        ret = np.zeros((h, w, 4), dtype=np.uint8)
        u1 = u0 + w
        v1 = v0 + h
        for tv in range(v0 // TILE_PIX, (v1 - 1) // TILE_PIX + 1):
            for tu in range(u0 // TILE_PIX, (u1 - 1) // TILE_PIX + 1):
                tile = self.tiles.get((tu, tv))
                if tile is None:
                    continue
                iu0 = max(u0, tu * TILE_PIX)
                iu1 = min(u1, (tu + 1) * TILE_PIX)
                iv0 = max(v0, tv * TILE_PIX)
                iv1 = min(v1, (tv + 1) * TILE_PIX)
                ret[iv0 - v0:iv1 - v0, iu0 - u0:iu1 -
                    u0] = tile.rgba[iv0 - tv * TILE_PIX:iv1 - tv * TILE_PIX,
                                    iu0 - tu * TILE_PIX:iu1 - tu * TILE_PIX]
        return ret


class MinimapStack:
    """
    One Minimap per resolution so that switching objectives keeps both
    the low magnification overview and high magnification detail
    Each resolution has a still and a moving layer: still frames are shown
    on top so moving frames only fill in where nothing still was taken
    Memory is shared: the least recently pasted tile of any layer is evicted first
    """

    def __init__(self, origin="ll", max_bytes=DEFAULT_MAX_BYTES):
        assert origin in ("ll", "ul"), origin
        self.origin = origin
        self.max_tiles = max(1, int(max_bytes // TILE_BYTES))
        self.counter = itertools.count()
        # (mm_per_pix, moving) => Minimap
        self.layers = {}

    def layer(self, mm_per_pix, moving=False):
        key = (float(mm_per_pix), bool(moving))
        ret = self.layers.get(key)
        if ret is None:
            ret = Minimap(key[0],
                          origin=self.origin,
                          max_bytes=None,
                          counter=self.counter,
                          moving=key[1])
            self.layers[key] = ret
        return ret

    def paste(self, layer, small, x, y):
        layer.paste(small, x, y)
        self._evict()

    def _evict(self):
        while self.num_tiles() > self.max_tiles:
            oldest = None
            for layer in self.layers.values():
                seq = layer.oldest_seq()
                if seq is not None and (oldest is None or seq < oldest[0]):
                    oldest = (seq, layer)
            oldest[1].evict_oldest()

    def num_tiles(self):
        return sum(len(layer.tiles) for layer in self.layers.values())

    def memory_bytes(self):
        return self.num_tiles() * TILE_BYTES

    def empty(self):
        return self.num_tiles() == 0

    def clear(self):
        for layer in self.layers.values():
            layer.clear()

    def bounds_mm(self):
        """
        Painted area across all layers as stage (x0, y0, x1, y1) mm, or None
        """
        ret = None
        for layer in self.layers.values():
            bounds = layer.bounds()
            if bounds is None:
                continue
            xa, ya = layer.map_to_stage(bounds[0], bounds[1])
            xb, yb = layer.map_to_stage(bounds[2], bounds[3])
            this = (min(xa, xb), min(ya, yb), max(xa, xb), max(ya, yb))
            if ret is None:
                ret = this
            else:
                ret = (min(ret[0], this[0]), min(ret[1], this[1]),
                       max(ret[2], this[2]), max(ret[3], this[3]))
        return ret
