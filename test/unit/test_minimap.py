#!/usr/bin/env -S uv run
"""
Stage minimap canvas / coordinate logic (no Qt)
"""

import math
import unittest

import numpy as np
from PIL import Image

from uscope import minimap
from uscope.minimap import Minimap, MinimapStack, TILE_PIX, TILE_BYTES


def solid(w, h, rgb):
    ret = np.zeros((h, w, 3), dtype=np.uint8)
    ret[:, :] = rgb
    return ret


class TestMinimap(unittest.TestCase):

    def test_nice_mm_per_pix(self):
        self.assertAlmostEqual(minimap.nice_mm_per_pix(1.28, 128), 0.01)
        self.assertAlmostEqual(minimap.nice_mm_per_pix(1.5, 128), 0.02)
        self.assertAlmostEqual(minimap.nice_mm_per_pix(4.0, 128), 0.05)
        self.assertAlmostEqual(minimap.nice_mm_per_pix(10.0, 128), 0.1)
        # Never coarser than requested by more than one step
        for fov in (0.05, 0.3, 2.7, 33.0):
            mpp = minimap.nice_mm_per_pix(fov, 128)
            self.assertGreaterEqual(mpp, fov / 128 * 0.999)
            self.assertLess(mpp, fov / 128 * 2.5)

    def test_coordinate_roundtrip(self):
        for origin in ("ll", "ul"):
            m = Minimap(0.01, origin=origin)
            for x, y in ((0, 0), (1.5, -2.25), (-30.0, 12.0)):
                u, v = m.stage_to_map(x, y)
                x2, y2 = m.map_to_stage(u, v)
                self.assertAlmostEqual(x, x2)
                self.assertAlmostEqual(y, y2)

    def test_orientation(self):
        # ll: stage +Y is up on the map (smaller v)
        m = Minimap(0.01, origin="ll")
        self.assertLess(m.stage_to_map(0, 1)[1], m.stage_to_map(0, 0)[1])
        self.assertGreater(m.stage_to_map(1, 0)[0], m.stage_to_map(0, 0)[0])
        m = Minimap(0.01, origin="ul")
        self.assertGreater(m.stage_to_map(0, 1)[1], m.stage_to_map(0, 0)[1])

    def test_paste_location(self):
        m = Minimap(0.01, origin="ll")
        # 1 x 0.5 mm FoV => 100 x 50 pix
        small = m.downscale(solid(1000, 500, (10, 20, 30)), 1.0, 0.5)
        self.assertEqual(small.shape, (50, 100, 3))
        # Mark the image's top row so we can check it lands on the +Y side
        small = small.copy()
        small[0, :] = (255, 0, 0)
        m.paste(small, 5.0, 2.0)
        u0, v0, u1, v1 = m.bounds()
        self.assertEqual((u1 - u0, v1 - v0), (100, 50))
        self.assertEqual((u0, v0), (450, -225))
        out = m.render(u0, v0, 100, 50)
        self.assertEqual(tuple(out[0, 0]), (255, 0, 0, 255))
        self.assertEqual(tuple(out[1, 0]), (10, 20, 30, 255))
        # Top of image is the high Y edge of the FoV
        x, y = m.map_to_stage(u0, v0)
        self.assertAlmostEqual(x, 4.5)
        self.assertAlmostEqual(y, 2.25)
        # Map center back to stage center
        x, y = m.map_to_stage((u0 + u1) / 2, (v0 + v1) / 2)
        self.assertAlmostEqual(x, 5.0)
        self.assertAlmostEqual(y, 2.0)

    def test_fov_map_rect(self):
        m = Minimap(0.01, origin="ll")
        u0, v0, w, h = m.fov_map_rect(1.0, 1.0, 0.4, 0.2)
        self.assertAlmostEqual(u0, 80)
        self.assertAlmostEqual(v0, -110)
        self.assertAlmostEqual(w, 40)
        self.assertAlmostEqual(h, 20)

    def test_paste_spans_tiles(self):
        m = Minimap(0.01)
        # Straddles map origin => 4 tiles
        m.paste(solid(100, 100, (1, 2, 3)), 0.0, 0.0)
        self.assertEqual(set(m.tiles.keys()), {(-1, -1), (0, -1), (-1, 0),
                                               (0, 0)})
        self.assertEqual(m.bounds(), (-50, -50, 50, 50))
        out = m.render(-60, -60, 120, 120)
        alpha = out[:, :, 3]
        self.assertEqual(int((alpha == 255).sum()), 100 * 100)
        self.assertTrue((out[10:110, 10:110, 0:3] == (1, 2, 3)).all())
        dirty = m.pop_dirty()
        self.assertEqual(len(dirty), 4)
        self.assertEqual(m.pop_dirty(), {})

    def test_overwrite(self):
        m = Minimap(0.01)
        m.paste(solid(10, 10, (1, 1, 1)), 1.0, 1.0)
        m.paste(solid(10, 10, (9, 9, 9)), 1.05, 1.0)
        u, v = m.stage_to_map(1.0, 1.0)
        out = m.render(int(u) - 5, int(v) - 5, 15, 10)
        self.assertEqual(tuple(out[0, 0, 0:3]), (1, 1, 1))
        self.assertEqual(tuple(out[0, 14, 0:3]), (9, 9, 9))

    def test_memory_cap(self):
        m = Minimap(0.01, max_bytes=4 * TILE_BYTES)
        self.assertEqual(m.max_tiles, 4)
        # One tile each, far apart
        step = TILE_PIX * 0.01 * 3
        for i in range(10):
            m.paste(solid(8, 8, (i, i, i)), i * step + 1.28, -1.28)
            self.assertLessEqual(len(m.tiles), 4)
        self.assertEqual(m.memory_bytes(), 4 * TILE_BYTES)
        self.assertEqual(m.evictions, 6)
        # Most recent kept
        u, v = m.stage_to_map(9 * step + 1.28, -1.28)
        out = m.render(int(u) - 2, int(v) - 2, 4, 4)
        self.assertEqual(tuple(out[0, 0]), (9, 9, 9, 255))
        # Evicted tiles reported as None so views can drop them
        dirty = m.pop_dirty()
        self.assertEqual(sum([1 for t in dirty.values() if t is None]), 6)

    def test_clear(self):
        m = Minimap(0.01)
        m.paste(solid(10, 10, (1, 1, 1)), 0.0, 0.0)
        m.pop_dirty()
        self.assertFalse(m.empty())
        m.clear()
        self.assertTrue(m.empty())
        self.assertIsNone(m.bounds())
        self.assertEqual(m.memory_bytes(), 0)
        dirty = m.pop_dirty()
        self.assertTrue(dirty)
        self.assertTrue(all([t is None for t in dirty.values()]))

    def test_downscale_pil(self):
        m = Minimap(0.01)
        im = Image.new("RGB", (5440, 3648), (50, 60, 70))
        small = m.downscale(im, 2.72, 1.824)
        self.assertEqual(small.shape, (182, 272, 3))
        self.assertEqual(tuple(small[5, 5]), (50, 60, 70))
        # Tiny FoV still gives at least a pixel
        small = m.downscale(im, 0.001, 0.001)
        self.assertEqual(small.shape, (1, 1, 3))


class TestRegions(unittest.TestCase):

    def test_explore_axis(self):
        # Fits in one view: centered
        self.assertEqual(minimap.explore_axis(0.0, 0.5, 1.0, 0.1), [0.25])
        # Exactly two views with no overlap needs a third for 10% overlap
        xs = minimap.explore_axis(0.0, 2.0, 1.0, 0.1)
        self.assertEqual(len(xs), 3)
        self.assertAlmostEqual(xs[0], 0.5)
        self.assertAlmostEqual(xs[-1], 1.5)
        # Coverage: first / last views touch the ends, neighbors overlap
        for lo, hi, overlap in ((0.0, 7.3, 0.05), (-3.0, 4.0, 0.3)):
            xs = minimap.explore_axis(lo, hi, 1.0, overlap)
            self.assertAlmostEqual(xs[0] - 0.5, lo)
            self.assertAlmostEqual(xs[-1] + 0.5, hi)
            for a, b in zip(xs, xs[1:]):
                self.assertLessEqual(b - a, (1.0 - overlap) * 1.0 + 1e-9)

    def test_explore_points_order(self):
        points = minimap.explore_points(0.0, 0.0, 3.0, 2.0, 1.0, 1.0, 0.0)
        self.assertEqual(points, [(0.5, 0.5), (1.5, 0.5), (2.5, 0.5),
                                  (2.5, 1.5), (1.5, 1.5), (0.5, 1.5)])
        points = minimap.explore_points(0.0,
                                        0.0,
                                        3.0,
                                        2.0,
                                        1.0,
                                        1.0,
                                        0.0,
                                        reverse_x=True,
                                        serpentine=False)
        self.assertEqual(points, [(2.5, 0.5), (1.5, 0.5), (0.5, 0.5),
                                  (2.5, 1.5), (1.5, 1.5), (0.5, 1.5)])

    def test_selection_to_centers(self):
        self.assertEqual(
            minimap.selection_to_centers(4.0, 3.0, 0.0, 0.0, 1.0, 0.5),
            (0.5, 0.25, 3.5, 2.75))
        # Smaller than a view: collapse to the center
        self.assertEqual(
            minimap.selection_to_centers(0.0, 0.0, 0.5, 2.0, 1.0, 1.0),
            (0.25, 0.5, 0.25, 1.5))

    def test_roi_roundtrip(self):
        # Selection => planner corners => imaged area is the selection
        cx0, cy0, cx1, cy1 = minimap.selection_to_centers(
            1.0, 2.0, 5.0, 4.0, 1.0, 0.5)
        self.assertEqual(minimap.xy2p_roi((cx0, cy0), (cx1, cy1), 1.0, 0.5),
                         [(1.0, 2.0), (1.0, 4.0), (5.0, 4.0), (5.0, 2.0)])
        self.assertEqual(
            minimap.xy3p_roi((cx0, cy0), (cx0, cy1), (cx1, cy0), 1.0, 0.5),
            [(1.0, 2.0), (1.0, 4.0), (5.0, 4.0), (5.0, 2.0)])

    def test_xy3p_roi_skewed(self):
        ll, ul, ur, lr = minimap.xy3p_roi((0.0, 0.0), (1.0, 10.0), (10.0, 1.0),
                                          2.0, 2.0)
        self.assertEqual(ll, (-1.0, -1.0))
        self.assertEqual(ul, (0.0, 11.0))
        self.assertEqual(lr, (11.0, 0.0))
        self.assertEqual(ur, (12.0, 12.0))


class TestMinimapStack(unittest.TestCase):

    def test_layer_per_resolution(self):
        s = MinimapStack()
        lo = s.layer(0.02)
        hi = s.layer(0.001)
        self.assertIs(s.layer(0.02), lo)
        self.assertIsNot(lo, hi)
        # Same 1 mm FoV at both resolutions
        s.paste(lo, solid(50, 50, (1, 1, 1)), 0.0, 0.0)
        s.paste(hi, solid(1000, 1000, (2, 2, 2)), 0.0, 0.0)
        # Centered on the origin => straddles tile boundaries
        self.assertEqual(len(lo.tiles), 4)
        self.assertEqual(len(hi.tiles), 16)
        x0, y0, x1, y1 = s.bounds_mm()
        for got, want in zip((x0, y0, x1, y1), (-0.5, -0.5, 0.5, 0.5)):
            self.assertAlmostEqual(got, want, delta=0.02)
        s.clear()
        self.assertTrue(s.empty())
        self.assertIsNone(s.bounds_mm())

    def test_shared_memory_cap(self):
        s = MinimapStack(max_bytes=4 * TILE_BYTES)
        a = s.layer(0.01)
        b = s.layer(0.002)
        step = TILE_PIX * 0.01 * 3
        s.paste(a, solid(8, 8, (1, 1, 1)), 1.28, -1.28)
        s.paste(b, solid(8, 8, (2, 2, 2)), 0.256, -0.256)
        s.paste(a, solid(8, 8, (3, 3, 3)), step + 1.28, -1.28)
        s.paste(b, solid(8, 8, (4, 4, 4)), 0.256 + step, -0.256)
        self.assertEqual(s.num_tiles(), 4)
        # Oldest overall (first paste, layer a) goes first
        s.paste(b, solid(8, 8, (5, 5, 5)), 0.256 + 2 * step, -0.256)
        self.assertEqual(s.num_tiles(), 4)
        self.assertEqual((len(a.tiles), len(b.tiles)), (1, 3))
        self.assertEqual(a.evictions, 1)
        self.assertEqual(s.memory_bytes(), 4 * TILE_BYTES)

    def test_moving_layer(self):
        s = MinimapStack()
        still = s.layer(0.01)
        moving = s.layer(0.01, moving=True)
        self.assertIsNot(still, moving)
        self.assertIs(s.layer(0.01, moving=True), moving)
        self.assertFalse(still.moving)
        self.assertTrue(moving.moving)
        s.paste(moving, solid(8, 8, (1, 1, 1)), 0.5, -0.5)
        # Separate canvases: still layer untouched
        self.assertTrue(still.empty())
        self.assertFalse(moving.empty())
        self.assertIsNotNone(s.bounds_mm())
        s.clear()
        self.assertTrue(s.empty())


class TestPushbroom(unittest.TestCase):
    MM_PER_PIX = 0.01
    # Frame size in map pixels
    W = 40
    H = 30

    def setUp(self):
        rng = np.random.default_rng(1)
        # Sample surface: map pixel (u, v) = world[v, u], x = u * MM_PER_PIX
        self.world = rng.integers(0, 256, (self.H, 400, 3), dtype=np.uint8)

    def frame(self, x):
        """Map resolution frame centered at stage x (mm), y = 0"""
        u0 = int(round(x / self.MM_PER_PIX - self.W / 2))
        return self.world[:, u0:u0 + self.W]

    def test_timeline(self):
        tl = minimap.PositionTimeline()
        self.assertIsNone(tl.at(1.0))
        self.assertIsNone(tl.predict(1.0))
        tl.add(1.0, {"x": 0.0, "y": 5.0})
        self.assertEqual(tl.predict(1.5), (0.0, 5.0))
        tl.add(2.0, {"x": 2.0, "y": 5.0})
        # Out of order samples are ignored
        tl.add(1.5, {"x": 100.0, "y": 5.0})
        self.assertEqual(tl.at(1.25), (0.5, 5.0))
        self.assertIsNone(tl.at(0.5))
        self.assertIsNone(tl.at(2.5))
        # Past the last report: extrapolated
        self.assertEqual(tl.predict(2.5), (3.0, 5.0))
        self.assertEqual(tl.predict(1.25), (0.5, 5.0))
        self.assertIsNone(tl.predict(0.5))

    def test_rows(self):
        for direction in (-1, +1):
            rows = minimap.pushbroom_rows(1.0, 2.0, 3.0, 2.5, 0.4, 0.3, 0.05,
                                          direction)
            self.assertEqual(len(rows),
                             len(minimap.explore_axis(2.0, 2.5, 0.3, 0.05)))
            for row in rows:
                self.assertAlmostEqual(min(row["start"], row["end"]), 1.2)
                self.assertAlmostEqual(max(row["start"], row["end"]), 2.8)
                self.assertAlmostEqual(direction * (row["end"] - row["start"]),
                                       1.6)

    def test_pushbroom_time(self):
        moves = []

        def move_time(src, dst, velocity):
            moves.append((dict(src), dst, velocity))
            return 1.0 if velocity else 2.0

        rows = [{
            "y": 0.0,
            "start": 3.0,
            "end": 1.0
        }, {
            "y": 1.0,
            "start": 3.0,
            "end": 1.0
        }]
        t = minimap.pushbroom_time(rows, {"x": 5.0, "y": 0.0}, 0.5, move_time,
                                   0.25)
        self.assertAlmostEqual(t, 2 * (2.0 + 1.0 + 0.25))
        self.assertEqual(moves, [
            ({"x": 5.0, "y": 0.0}, {"x": 3.0, "y": 0.0}, None),
            ({"x": 3.0, "y": 0.0}, {"x": 1.0, "y": 0.0}, 0.5),
            ({"x": 1.0, "y": 0.0}, {"x": 3.0, "y": 1.0}, None),
            ({"x": 3.0, "y": 1.0}, {"x": 1.0, "y": 1.0}, 0.5),
        ])

    def sweep(self, direction, xs):
        """Paste a sweep through frame centers xs. Return the rendered row"""
        m = Minimap(self.MM_PER_PIX, origin="ul")
        x0, x1 = 0.5, 3.5
        row = minimap.pushbroom_rows(x0, 0, x1, 0, self.W * self.MM_PER_PIX,
                                     self.H * self.MM_PER_PIX, 0.05,
                                     direction)[0]
        strips = minimap.PushbroomRow(row["start"], row["end"], direction)
        for i, col0, col1 in strips.strips(xs, self.W, self.MM_PER_PIX):
            x = xs[i]
            xc = x + ((col0 + col1) / 2 - self.W / 2) * self.MM_PER_PIX
            m.paste(np.ascontiguousarray(self.frame(x)[:, col0:col1]), xc,
                    self.H / 2 * self.MM_PER_PIX)
        u0, u1 = int(x0 / self.MM_PER_PIX), int(x1 / self.MM_PER_PIX)
        return m.render(u0, 0, u1 - u0, self.H), self.world[:, u0:u1]

    def test_strips_reassemble(self):
        """Strips of frames along a sweep (uneven spacing) rebuild the sample"""
        rng = np.random.default_rng(2)
        xs = [0.6]
        while xs[-1] < 4.0:
            xs.append(xs[-1] + rng.uniform(0.02, 0.12))
        for direction, order in ((+1, xs), (-1, xs[::-1])):
            got, want = self.sweep(direction, order)
            # Fully covered
            self.assertTrue(np.all(got[:, :, 3] == 255), direction)
            np.testing.assert_array_equal(got[:, :, 0:3], want)

    def test_strip_columns(self):
        # Binary exact: 1 pix = 1 / 64 mm
        p = 1 / 64
        strips = minimap.PushbroomRow(1.0, 2.0, +1)
        self.assertEqual(
            strips.strips([
                0.5, 1.0 - 4 * p, 1.0, 1.0 + 10 * p, 2.0 + 4 * p, 2.0 + 12 * p
            ], 40, p),
            [
                # Last frame running up: the whole frame within the selection
                (1, 4, 40),
                # From the last frame's coverage (- 1 pix) to half the
                # step (+ 1 pix) ahead of center
                (2, 15, 23),
                (3, 12, 26),
                # Past the end: through the leading edge of the selection,
                # then nothing more
                (4, 0, 36),
            ])
        # Mirrored sweeping -X
        # The last frame fills out its leading half even short of the end
        strips = minimap.PushbroomRow(2.0, 1.0, -1)
        self.assertEqual(
            strips.strips([2.0 + 4 * p, 2.0, 2.0 - 10 * p], 40, p),
            [(0, 0, 36), (1, 17, 25), (2, 0, 28)])
        # Still frame at the end placed a hair short of it
        strips = minimap.PushbroomRow(2.0, 1.0, -1)
        self.assertEqual(
            strips.strips([2.0, 1.5, 1.0 + p / 8], 40, p)[-1], (2, 0, 36))
        # Never got to the start
        self.assertEqual(
            minimap.PushbroomRow(1.0, 2.0, +1).strips([0.5, 0.9], 40, p), [])

    def test_frame_shifts(self):
        a = minimap.pushbroom_gray(self.frame(1.0))
        b = minimap.pushbroom_gray(self.frame(1.05))
        (dx, ) = minimap.frame_shifts([a, b])
        # Stage +X => content moves toward -columns
        self.assertAlmostEqual(dx, -5.0, delta=0.3)

    def test_frame_shifts_periodic(self):
        """A shift over a periodic pattern's period aliases without a guess"""
        rng = np.random.default_rng(1)
        world = np.tile(rng.random((30, 10), dtype=np.float32), (1, 20))
        a = np.ascontiguousarray(world[:, 20:80])
        b = np.ascontiguousarray(world[:, 33:93])
        (dx, ) = minimap.frame_shifts([a, b])
        self.assertNotAlmostEqual(dx, -13.0, delta=1.0)
        (dx, ) = minimap.frame_shifts([a, b], [-11.0])
        self.assertAlmostEqual(dx, -13.0, delta=0.3)

    def test_timeline_hold(self):
        tl = minimap.PositionTimeline()
        tl.hold(1.0)
        self.assertIsNone(tl.at(0.5))
        tl.add(0.0, {"x": 0.0, "y": 0.0})
        tl.add(1.0, {"x": 2.0, "y": 0.0})
        self.assertIsNone(tl.at(1.5))
        tl.hold(2.0)
        self.assertEqual(tl.at(1.5), (2.0, 0.0))

    def test_pushbroom_resolution(self):
        # lip-vm2: 16:9 modes are binned, 4:3 modes and 2560x1440 are sensor crops
        resolutions = [(3840, 2160), (2592, 1944), (2560, 1440), (1920, 1080),
                       (1280, 960), (1280, 720), (640, 480), (640, 360),
                       (320, 240)]
        pick = minimap.pushbroom_resolution
        self.assertEqual(pick(resolutions, (1920, 1080), 1440, 117),
                         (640, 360))
        self.assertEqual(pick(resolutions, (3840, 2160), 2880, 117),
                         (640, 360))
        # 1280 wide crops to 960: too narrow for 1 um / pix
        self.assertEqual(pick(resolutions, (3840, 2160), 2880, 1166),
                         (1920, 1080))
        # Already the lowest that works
        self.assertIsNone(pick(resolutions, (640, 360), 480, 117))
        self.assertIsNone(pick(resolutions, (1920, 1080), 1440, 2000))
        # A sensor crop mode: don't know how the others line up with it
        self.assertIsNone(pick(resolutions, (2560, 1440), 1920, 117))
        # None of the smaller 4:3 modes evenly divide 2592 x 1944
        self.assertIsNone(pick(resolutions, (2592, 1944), 1944, 117))

    def test_fuse_positions(self):
        """Jittery stage positions + precise shifts with one aliased by a period"""
        rng = np.random.default_rng(2)
        true = [3.0 - 0.1 * min(max(i - 2, 0), 20) for i in range(25)]
        stage = [x + rng.normal(0, 0.04) for x in true]
        stage[0], stage[-1] = None, None
        shifts = [-(b - a) / 0.01 for a, b in zip(true, true[1:])]
        shifts[10] += 19.0
        xs, dropped = minimap.fuse_positions(stage, shifts, 0.01, true[0],
                                             true[-1])
        self.assertEqual(dropped, 1)
        for got, want in zip(xs, true):
            self.assertAlmostEqual(got, want, delta=0.01)

    def test_fit_latency(self):
        """Frames dead reckoned from their shifts find the camera delay"""
        latency = 0.2

        def x_at(t):
            # Still at 3.0, sweep at -2 mm/s for 1 sec, still at 1.0
            return 3.0 - 2.0 * min(max(t - 1.0, 0.0), 1.0)

        tl = minimap.PositionTimeline()
        for i in range(40):
            t = i * 0.1
            tl.add(t, {"x": x_at(t), "y": 0.0})
        times = [0.6 + i * 0.05 for i in range(40)]
        xs = [x_at(t - latency) for t in times]
        shifts = [-(b - a) / self.MM_PER_PIX for a, b in zip(xs, xs[1:])]
        got, err = minimap.fit_latency(times, shifts, tl, self.MM_PER_PIX, 3.0)
        self.assertAlmostEqual(got, latency, delta=0.004)
        self.assertLess(err, 0.001)
        # Field of view 3% too small: scaled to the still end
        got, err = minimap.fit_latency(times, [dx * 1.03 for dx in shifts], tl,
                                       self.MM_PER_PIX, 3.0, 1.0)
        self.assertAlmostEqual(got, latency, delta=0.004)
        self.assertLess(err, 0.001)

    def test_row_helpers(self):
        row = {"y": 2.0, "start": 3.0, "end": 1.0}
        self.assertEqual(minimap.row_axis(row), "x")
        self.assertEqual(minimap.row_pos(row, 1.5), {"x": 1.5, "y": 2.0})
        self.assertEqual(minimap.row_direction(row), -1)
        row = {"axis": "y", "x": 5.0, "start": 1.0, "end": 4.0}
        self.assertEqual(minimap.row_across(row), "x")
        self.assertEqual(minimap.row_pos(row, 2.0), {"x": 5.0, "y": 2.0})
        self.assertEqual(minimap.row_direction(row), +1)
        self.assertEqual(minimap.row_direction(dict(row, end=1.0), default=+1),
                         +1)

    def test_canonical_frame(self):
        """Y sweeps: frame rows (image up = +Y) become columns toward +Y"""
        small = np.arange(3 * 4 * 3, dtype=np.uint8).reshape(3, 4, 3)
        self.assertIs(minimap.canonical_frame(small, "x"), small)
        c = minimap.canonical_frame(small, "y")
        self.assertEqual(c.shape, (4, 3, 3))
        # Bottom image row (most -Y) is the first column
        np.testing.assert_array_equal(c[:, 0], small[2])
        np.testing.assert_array_equal(c[:, 2], small[0])
        strip, offset = minimap.canonical_strip(small, "y", 1, 3)
        # Columns 1:3 => the top two image rows, centered half a row up
        np.testing.assert_array_equal(strip, small[0:2])
        self.assertAlmostEqual(offset, 0.5)
        strip, offset = minimap.canonical_strip(small, "x", 0, 2)
        np.testing.assert_array_equal(strip, small[:, 0:2])
        self.assertAlmostEqual(offset, -1.0)

    def test_strips_reassemble_y(self):
        """Y sweeps: strips of frame rows rebuild the sample (ll origin)"""
        p = self.MM_PER_PIX
        rng = np.random.default_rng(3)
        # world[v, u]: v = 0 at the top, y = (H - v) * p ... (ll origin)
        world = rng.integers(0, 256, (400, self.W, 3), dtype=np.uint8)
        top = 400 * p

        def frame(y):
            # Frame (H x W as taken) centered at stage y, x = W / 2 * p
            v0 = int(round((top - y) / p - self.H / 2))
            return world[v0:v0 + self.H]

        ys = [0.6]
        while ys[-1] < 3.6:
            ys.append(ys[-1] + rng.uniform(0.02, 0.12))
        x = self.W / 2 * p
        for direction, order in ((+1, ys), (-1, ys[::-1])):
            m = Minimap(p, origin="ll")
            row = {"axis": "y", "x": x, "start": 0.7, "end": 3.5}
            if direction < 0:
                row["start"], row["end"] = row["end"], row["start"]
            strips = minimap.PushbroomRow(row["start"], row["end"], direction)
            # Canonical width is the frame height
            for i, col0, col1 in strips.strips(order, self.H, p):
                strip, offset = minimap.canonical_strip(
                    frame(order[i]), "y", col0, col1)
                pos = minimap.row_pos(row, order[i] + offset * p)
                m.paste(strip, pos["x"], pos["y"])
            y0, y1 = 0.7 - self.H / 2 * p, 3.5 + self.H / 2 * p
            u0, v0 = m.stage_to_map(0.0, y1)
            u0, v0 = int(round(u0)), int(round(v0))
            h = int(round((y1 - y0) / p))
            got = m.render(u0, v0, self.W, h)
            self.assertTrue(np.all(got[:, :, 3] == 255), direction)
            vw = int(round((top - y1) / p))
            np.testing.assert_array_equal(got[:, :, 0:3], world[vw:vw + h])

    def test_fit_latency_y(self):
        latency = 0.1

        def y_at(t):
            return 1.0 + 2.0 * min(max(t - 1.0, 0.0), 1.0)

        tl = minimap.PositionTimeline()
        for i in range(40):
            t = i * 0.1
            tl.add(t, {"x": 9.0, "y": y_at(t)})
        times = [0.6 + i * 0.05 for i in range(40)]
        ys = [y_at(t - latency) for t in times]
        shifts = [-(b - a) / self.MM_PER_PIX for a, b in zip(ys, ys[1:])]
        got, err = minimap.fit_latency(times,
                                       shifts,
                                       tl,
                                       self.MM_PER_PIX,
                                       1.0,
                                       3.0,
                                       axis="y")
        self.assertAlmostEqual(got, latency, delta=0.004)
        self.assertLess(err, 0.001)


if __name__ == "__main__":
    unittest.main()
