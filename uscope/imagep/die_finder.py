"""
Die (chip) edge / corner finding for automatic panorama setup
Pure numpy / OpenCV: no microscope access (see uscope/script/die_setup.py)

Coordinate conventions
-Image: pixels, x right, y down
-Stage: mm, x right, y up
    Image up is stage +y and image right is stage +x
    (same assumption as the planner: ll origin, row 0 at the top)

Pipeline
-SubstrateClassifier: per block substrate vs not substrate classifier
    (Mahalanobis distance on simple color / texture features), trained from
    the first view where the substrate is known to be in the lower left
    Anything unlike the substrate is die: bond metal, bumps, circuit, seal ring
-clean_mask(): morphological cleanup, single die blob, holes filled
-edge_samples() / fit_line() / find_corner(): die edges and corners in pixels
    Corners are verified: die inside, substrate on the three outer sides
-Observation: the above in stage coordinates
-find_die(): walk the die edges given an observe(center) callback
-xy3p_corners(): die corners + border => XY3P "Set" button positions
"""

import math

import cv2
import numpy as np


class DieFindError(Exception):
    pass


# Die sides adjacent to each corner
CORNER_SIDES = {
    "ll": ("bottom", "left"),
    "lr": ("bottom", "right"),
    "ul": ("top", "left"),
    "ur": ("top", "right"),
}

# Downscale large images to about this width before analysis
ANALYSIS_WIDTH = 1024
# Analysis blocks per image width
BLOCKS_WIDTH = 64
"""
Image classification
"""


def image_to_array(im):
    """
    PIL image or numpy array => float32 HxWxC array scaled to 0 to 1
    """
    a = np.asarray(im)
    if a.dtype == np.uint16:
        scale = 65535.0
    elif a.dtype == np.uint8:
        scale = 255.0
    else:
        scale = 1.0
    a = a.astype(np.float32) / scale
    if a.ndim == 2:
        a = a[:, :, None]
    # Drop alpha
    return a[:, :, :3]


class BlockImage:
    """
    An image reduced to analysis blocks
    px_per_block: original image pixels per block
    """
    def __init__(self, im, blocks_width=BLOCKS_WIDTH, block=None):
        """
        block: analysis block size in image pixels, no downscaling
            (ex: a mosaic at a fixed resolution)
        """
        a = image_to_array(im)
        self.h, self.w = a.shape[:2]
        scale = 1.0 if block else min(1.0, ANALYSIS_WIDTH / self.w)
        if scale < 1.0:
            a = cv2.resize(a, (max(1, int(round(self.w * scale))),
                               max(1, int(round(self.h * scale)))),
                           interpolation=cv2.INTER_AREA)
            if a.ndim == 2:
                a = a[:, :, None]
        ah, aw = a.shape[:2]
        if not block:
            block = max(2, aw // blocks_width)
        self.rows = ah // block
        self.cols = aw // block
        self.px_per_block = block * self.w / aw
        self.features = self._features(a[:self.rows * block, :self.cols *
                                         block], block)

    def _features(self, a, block):
        rows, cols = self.rows, self.cols

        def bmean(x):
            return x.reshape(rows, block, cols, block).mean(axis=(1, 3))

        gray = a.mean(axis=2)
        gx = np.abs(np.diff(gray, axis=1, append=gray[:, -1:]))
        gy = np.abs(np.diff(gray, axis=0, append=gray[-1:, :]))
        feats = [bmean(a[:, :, c]) for c in range(a.shape[2])]
        mean = bmean(gray)
        feats.append(np.sqrt(np.maximum(bmean(gray * gray) - mean * mean,
                                        0.0)))
        feats.append(bmean(gx + gy))
        return np.stack(feats, axis=2).astype(np.float64)

    def region(self, x0, y0, x1, y1):
        """
        Features in a region given as fractions of the image size
        Returns (N, F)
        """
        r0 = int(math.floor(y0 * self.rows))
        r1 = max(r0 + 1, int(math.ceil(y1 * self.rows)))
        c0 = int(math.floor(x0 * self.cols))
        c1 = max(c0 + 1, int(math.ceil(x1 * self.cols)))
        f = self.features[r0:r1, c0:c1]
        return f.reshape(-1, f.shape[2])


def block_all(valid, bim):
    """
    Per pixel bool array => per BlockImage block: all pixels True
    Image must not have been downscaled (BlockImage block=)
    """
    block = int(round(bim.px_per_block))
    v = np.asarray(valid, dtype=bool)[:bim.rows * block, :bim.cols * block]
    return v.reshape(bim.rows, block, bim.cols, block).all(axis=(1, 3))


class SubstrateClassifier:
    """
    One class model of the substrate: squared Mahalanobis distance on
    standardized BlockImage features. Blocks far from the substrate are die
    A die vs background model learns whatever die texture is in the training
    view (ex: bond metal) and calls the rest (bumps, circuit) background
    """
    # chi2 99.9% for 6 features is about 22.5; real substrate is messier
    MIN_THRESHOLD = 25.0

    def __init__(self, min_rel_scale=0.0):
        """
        min_rel_scale: feature scale at least this fraction of its substrate
            mean. Ex: a mosaic of a large area where the lighting varies more
            than within the training view
        """
        self.min_rel_scale = min_rel_scale
        self.threshold = None
        # sqrt(median die distance / threshold): > 1 => die mostly classified die
        self.separation = None

    def fit(self, substrate, die=None):
        """
        die: optional die samples to place the threshold between the classes
        """
        s = np.asarray(substrate, dtype=np.float64)
        if len(s) < 8:
            raise DieFindError("Not enough substrate samples")
        self.offset = s.mean(axis=0)
        self.scale = np.maximum(s.std(axis=0),
                                self.min_rel_scale * np.abs(self.offset)) + 1e-6
        z = (s - self.offset) / self.scale
        cov = np.atleast_2d(np.cov(z, rowvar=False)) + 1e-2 * np.eye(
            z.shape[1])
        self.icov = np.linalg.inv(cov)
        # Generous: substrate away from the training patch varies more
        base = max(self.MIN_THRESHOLD, 2.5 * np.percentile(self.d2(s), 99))
        self.threshold = base
        if die is not None:
            dd = float(np.median(self.d2(np.asarray(die, dtype=np.float64))))
            # Geometric midpoint between substrate and die distances
            self.threshold = max(base, math.sqrt(base * max(base, dd)))
            self.separation = math.sqrt(dd / self.threshold)
        return self.separation

    def d2(self, f):
        z = (f - self.offset) / self.scale
        return np.einsum("ij,jk,ik->i", z, self.icov, z)

    def score(self, bim):
        """
        Per block score: > 0 => die
        """
        f = bim.features
        return self.d2(f.reshape(-1, f.shape[2])).reshape(
            f.shape[:2]) - self.threshold

    def classify(self, bim):
        return self.score(bim) > 0


def trimmed_fit(samples, die, keep=0.6, iterations=3, min_rel_scale=0.0):
    """
    Fit the substrate model on samples that may be partly die:
    iteratively refit on the keep fraction closest to the model
    Starts from the median / MAD: a mean / std start sits between the classes
    """
    n = max(8, int(keep * len(samples)))
    median = np.median(samples, axis=0)
    mad = 1.4826 * np.median(np.abs(samples - median), axis=0) + 1e-6
    dist = (((samples - median) / mad)**2).sum(axis=1)
    clf = SubstrateClassifier(min_rel_scale)
    clf.fit(substrate=samples[np.argsort(dist)[:n]], die=die)
    for _ in range(iterations):
        kept = samples[np.argsort(clf.d2(samples))[:n]]
        clf = SubstrateClassifier(min_rel_scale)
        clf.fit(substrate=kept, die=die)
    return clf


def substrate_training_region(bim, size=0.2):
    """
    Features (N, F) of the most uniform size x size patch at the lower left
    frame corner or along the left / bottom frame edges
    The substrate is flatter than anything on the die
    Smaller patches latch onto a trivially flat spot and reject ordinary substrate
    """
    f = bim.features
    scale = f.reshape(-1, f.shape[2]).std(axis=0) + 1e-6
    cands = [(0.0, 1.0 - size)]
    for t in np.linspace(0.0, 1.0 - size, 5):
        cands.append((0.0, t))
        cands.append((t, 1.0 - size))
    best = None
    for x0, y0 in cands:
        r = bim.region(x0, y0, x0 + size, y0 + size)
        spread = ((r / scale).std(axis=0)**2).sum()
        if best is None or spread < best[0]:
            best = (spread, r)
    return best[1]


def train_classifier(bim, region_frac=0.2, refine=True, min_rel_scale=0.0):
    """
    Train from a view at the die lower left corner:
    die in the upper right, substrate in the lower left

    refine: retrain the substrate model once on the (cleaned) substrate
        away from the die boundary
    """
    f = region_frac
    die = bim.region(1.0 - f, 0.0, 1.0, f)
    clf = trimmed_fit(substrate_training_region(bim, f),
                      die,
                      min_rel_scale=min_rel_scale)
    if refine:
        mask = clean_mask(clf.classify(bim))
        kernel = np.ones((3, 3), np.uint8)
        bg = cv2.erode((~mask).astype(np.uint8), kernel, iterations=2) > 0
        if bg.sum() >= 16:
            clf2 = SubstrateClassifier(min_rel_scale)
            clf2.fit(substrate=bim.features[bg], die=die)
            if clf2.separation > clf.separation / 2:
                clf = clf2
    return clf


def clean_mask(mask, max_hole=0.35, bridge=None):
    """
    Boolean die mask => single die blob with holes filled
    max_hole: also fill background touching the frame border if its extent is
        below this fraction of the frame in both directions (ex: a bump cut by
        the frame). Substrate spans most of the frame along a die edge
    bridge: (rows, cols) close gaps up to this size before picking the blob
        Ex: a narrow die band along a mosaic row cut by a texture change
    """
    m = np.asarray(mask, dtype=np.uint8)
    kernel = np.ones((3, 3), np.uint8)
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, kernel)
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, kernel)
    if bridge is not None:
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones(bridge, np.uint8))
    n, labels, stats, _centroids = cv2.connectedComponentsWithStats(
        m, connectivity=4)
    if n <= 1:
        return np.zeros(m.shape, dtype=bool)
    biggest = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
    die = labels == biggest
    rows, cols = die.shape
    n, labels, stats, _centroids = cv2.connectedComponentsWithStats(
        (~die).astype(np.uint8), connectivity=4)
    border = set(labels[0, :]) | set(labels[-1, :]) | set(
        labels[:, 0]) | set(labels[:, -1])
    for label in range(1, n):
        small = (stats[label, cv2.CC_STAT_WIDTH] < max_hole * cols
                 and stats[label, cv2.CC_STAT_HEIGHT] < max_hole * rows)
        if label not in border or small:
            die[labels == label] = True
    return die


"""
Edges
"""


def _canonical(mask, side):
    """
    View of mask where side is a bottom edge: die above, background below
    """
    if side == "bottom":
        return mask
    if side == "top":
        return mask[::-1, :]
    if side == "right":
        return mask.T
    if side == "left":
        return mask.T[::-1, :]
    raise ValueError(side)


def edge_samples(mask, side, window=None):
    """
    Return (N, 2) array of (x, y) die edge sample points in block units
    One sample per column (top / bottom) or row (left / right) where a clean
    die to background step is found
    Points are on the boundary between blocks
    """
    rows0, cols0 = mask.shape
    m = _canonical(np.asarray(mask, dtype=np.float64), side)
    rows, cols = m.shape
    if window is None:
        window = max(2, rows // 8)
    k = window
    if rows < 2 * k:
        return np.zeros((0, 2))
    cs = np.vstack((np.zeros((1, cols)), np.cumsum(m, axis=0)))
    # Candidate boundaries r in [k, rows - k]
    rs = np.arange(k, rows - k + 1)
    above = (cs[rs] - cs[rs - k]) / k
    below = (cs[rs + k] - cs[rs]) / k
    score = above - below
    valid = (above >= 0.8) & (below <= 0.2)
    score = np.where(valid, score, -np.inf)
    best = np.argmax(score, axis=0)
    ok = np.isfinite(score[best, np.arange(cols)])
    cs_ = np.nonzero(ok)[0]
    rs_ = rs[best[ok]]
    if side == "bottom":
        xs, ys = cs_ + 0.5, rs_
    elif side == "top":
        xs, ys = cs_ + 0.5, rows0 - rs_
    elif side == "right":
        xs, ys = rs_, cs_ + 0.5
    else:
        xs, ys = cols0 - rs_, cs_ + 0.5
    return np.stack((xs, ys), axis=1).astype(np.float64)


def _tls(pts):
    c = pts.mean(axis=0)
    _u, _s, vt = np.linalg.svd(pts - c)
    return c, vt[0]


def fit_line(pts, tol=1.5, min_points=2, max_pairs=2000):
    """
    Robust line fit: RANSAC over point pairs then total least squares on the inliers
    Edge samples next to a sloped perpendicular edge are high leverage outliers
    that defeat a simple iterative fit
    tol: inlier distance (same units as pts)
    Returns (point, unit direction, inlier points) or None
    """
    pts = np.asarray(pts, dtype=np.float64)
    n = len(pts)
    if n < min_points:
        return None
    if n < 3:
        c, d = _tls(pts)
        return c, d, pts
    i, j = np.triu_indices(n, k=1)
    if len(i) > max_pairs:
        rng = np.random.default_rng(0)
        pick = rng.choice(len(i), size=max_pairs, replace=False)
        i, j = i[pick], j[pick]
    d = pts[j] - pts[i]
    norm = np.linalg.norm(d, axis=1)
    good = norm > 0
    i, d, norm = i[good], d[good], norm[good]
    if not len(i):
        return None
    nrm = np.stack((-d[:, 1], d[:, 0]), axis=1) / norm[:, None]
    # (pairs, points) distances
    res = np.abs((pts[None, :, :] - pts[i][:, None, :]) * nrm[:, None, :]).sum(
        axis=2)
    counts = (res <= tol).sum(axis=1)
    inliers = pts[res[np.argmax(counts)] <= tol]
    if len(inliers) < min_points:
        return None
    c, d = _tls(inliers)
    # Refine the inlier set against the least squares line
    nn = np.array((-d[1], d[0]))
    keep = np.abs((pts - c) @ nn) <= tol
    if keep.sum() >= len(inliers):
        inliers = pts[keep]
        c, d = _tls(inliers)
    return c, d, inliers


def intersect_lines(p1, d1, p2, d2):
    """
    Intersection of lines p + t * d or None if (nearly) parallel
    """
    p1, d1, p2, d2 = [np.asarray(x, dtype=np.float64) for x in (p1, d1, p2, d2)]
    cross = d1[0] * d2[1] - d1[1] * d2[0]
    if abs(cross) < 1e-9:
        return None
    dp = p2 - p1
    t = (dp[0] * d2[1] - dp[1] * d2[0]) / cross
    return p1 + t * d1


def _orient(d, ref):
    d = np.asarray(d, dtype=np.float64)
    return d if np.dot(d, ref) >= 0 else -d


# Image (x right, y down) direction a die edge runs in, by side
SIDE_DIRECTION = {
    "bottom": (1.0, 0.0),
    "top": (1.0, 0.0),
    "left": (0.0, -1.0),
    "right": (0.0, -1.0),
}


def find_edge(mask,
              side,
              px_per_block=1.0,
              min_samples=4,
              min_span=0.15,
              window=None):
    """
    Fit a die edge
    Returns (point, unit direction) in pixels or None
    Direction is oriented toward image right (top / bottom) or up (left / right)
    min_span: required sample extent as a fraction of the image dimension along the edge
    window: see edge_samples()
    """
    pts = edge_samples(mask, side, window=window)
    if len(pts) < min_samples:
        return None
    fit = fit_line(pts)
    if fit is None:
        return None
    c, d, inliers = fit
    if len(inliers) < min_samples:
        return None
    d = _orient(d, SIDE_DIRECTION[side])
    # Edges are expected roughly axis aligned
    if abs(np.dot(d, SIDE_DIRECTION[side])) < math.cos(math.radians(30)):
        return None
    span = np.ptp(inliers @ d)
    extent = mask.shape[1] if side in ("top", "bottom") else mask.shape[0]
    if span < min_span * extent:
        return None
    return c * px_per_block, d


# Image (x right, y down) direction into the die from each side
SIDE_INWARD = {
    "bottom": (0.0, -1.0),
    "top": (0.0, 1.0),
    "left": (1.0, 0.0),
    "right": (-1.0, 0.0),
}


def verify_corner(mask,
                  corner,
                  p,
                  lines,
                  radius_frac=0.25,
                  max_outside=0.15,
                  min_inside=0.7,
                  min_blocks=6,
                  band_frac=0.5,
                  max_band=0.25):
    """
    Check a corner candidate against the mask around it
    p: corner, lines: ((point, direction), ...) for CORNER_SIDES[corner], block units
    Within a square of radius_frac of the frame around the corner, the die
    side of both edges must be mostly die and the three outer regions mostly
    substrate. Ex: a bump hole at the frame border fits as a straight edge
    but has die beyond it
    The band band_frac * radius wide just outside each edge must also be
    mostly substrate all the way to the frame (at most max_band die)
    Ex: debris on a die edge classified substrate is a notch whose inner
    boundary looks like a short perpendicular edge
    Returns True / False, or None if an outer region isn't in the frame
    """
    rows, cols = mask.shape
    radius = radius_frac * min(rows, cols)
    ys, xs = np.mgrid[0:rows, 0:cols]
    centers = np.stack((xs + 0.5, ys + 0.5), axis=2).reshape(-1, 2)
    signed = []
    for side, (lp, ld) in zip(CORNER_SIDES[corner], lines):
        nrm = _orient(np.array((-ld[1], ld[0])), SIDE_INWARD[side])
        signed.append((centers - lp) @ nrm)
    s1, s2 = signed
    near = np.abs(centers - p).max(axis=1) <= radius
    # Skip blocks on the edge lines themselves
    m = 1.0
    flat = mask.reshape(-1)
    regions = {
        "inside": near & (s1 > m) & (s2 > m),
        "out1": near & (s1 < -m) & (s2 > m),
        "out2": near & (s1 > m) & (s2 < -m),
        "out12": near & (s1 < -m) & (s2 < -m),
    }
    frac = {}
    for k, sel in regions.items():
        if sel.sum() < min_blocks:
            if k in ("out1", "out2"):
                return None
            continue
        frac[k] = flat[sel].mean()
    if frac.get("inside", 1.0) < min_inside:
        return False
    if not all(
            frac.get(k, 0.0) <= max_outside
            for k in ("out1", "out2", "out12")):
        return False
    band = max(2.0 * m, band_frac * radius)
    for sa, sb in ((s1, s2), (s2, s1)):
        sel = (sa < -m) & (sa >= -band) & (sb > m)
        if sel.sum() >= min_blocks and flat[sel].mean() > max_band:
            return False
    return True


def find_corner(mask, corner, px_per_block=1.0, margin=0.05):
    """
    Return the die corner position in pixels or None if not visible / verified
    margin: allow the corner this fraction of the image outside the frame
    """
    lines = []
    for side in CORNER_SIDES[corner]:
        line = find_edge(mask, side)
        if line is None:
            return None
        lines.append(line)
    (p1, d1), (p2, d2) = lines
    p = intersect_lines(p1, d1, p2, d2)
    if p is None:
        return None
    h, w = mask.shape
    if not (-margin * w <= p[0] <= (1 + margin) * w and -margin * h <= p[1] <=
            (1 + margin) * h):
        return None
    if not verify_corner(mask, corner, p, lines):
        return None
    return p * px_per_block


"""
Stage geometry
"""


class ViewGeometry:
    """
    Maps image pixels <=> stage mm for an image centered at center
    """
    def __init__(self, center, wh, mm_per_px):
        self.center = np.asarray(center, dtype=np.float64)
        self.w, self.h = wh
        self.mm_per_px = mm_per_px

    def px_to_stage(self, p):
        return np.array(
            (self.center[0] + (p[0] - self.w / 2) * self.mm_per_px,
             self.center[1] - (p[1] - self.h / 2) * self.mm_per_px))

    def stage_to_px(self, p):
        return np.array(
            (self.w / 2 + (p[0] - self.center[0]) / self.mm_per_px,
             self.h / 2 - (p[1] - self.center[1]) / self.mm_per_px))

    def dir_to_stage(self, d):
        return np.array((d[0], -d[1]))

    def view_wh(self):
        return self.w * self.mm_per_px, self.h * self.mm_per_px


class Observation:
    """
    Die analysis of one image in stage coordinates
    """
    def __init__(self,
                 im,
                 center,
                 mm_per_px,
                 classifier=None,
                 block=None,
                 valid=None,
                 min_rel_scale=0.0,
                 bridge=None):
        """
        im: PIL image or numpy array
        center: stage (x, y) at the image center
        mm_per_px: of im
        classifier: None => train assuming the lower left die corner view
        block: see BlockImage
        valid: per pixel bool array, False => not imaged: treated as substrate
        min_rel_scale: training, see SubstrateClassifier
        bridge: (rows, cols) blocks, see clean_mask()
        """
        self.bim = BlockImage(im, block=block)
        self.view = ViewGeometry(center, (self.bim.w, self.bim.h), mm_per_px)
        if classifier is None:
            classifier = train_classifier(self.bim,
                                          min_rel_scale=min_rel_scale)
        self.classifier = classifier
        mask = classifier.classify(self.bim)
        if valid is not None:
            mask &= block_all(valid, self.bim)
        self.mask = clean_mask(mask, bridge=bridge)

    def die_fraction(self):
        return float(self.mask.mean())

    def die_x_range(self):
        """
        Stage (x min, x max) of the die mask or None if no die
        """
        cols = np.nonzero(self.mask.any(axis=0))[0]
        if not len(cols):
            return None
        x0 = self.view.px_to_stage(
            (cols.min() * self.bim.px_per_block, 0.0))[0]
        x1 = self.view.px_to_stage(
            ((cols.max() + 1) * self.bim.px_per_block, 0.0))[0]
        return float(x0), float(x1)

    def die_y_range(self):
        """
        Stage (y min, y max) of the die mask or None if no die
        """
        rows = np.nonzero(self.mask.any(axis=1))[0]
        if not len(rows):
            return None
        y0 = self.view.px_to_stage(
            (0.0, (rows.max() + 1) * self.bim.px_per_block))[1]
        y1 = self.view.px_to_stage(
            (0.0, rows.min() * self.bim.px_per_block))[1]
        return float(y0), float(y1)

    def edge(self, side):
        """
        Returns (stage point, stage unit direction) or None
        Direction is +x for top / bottom and +y for left / right edges
        """
        line = find_edge(self.mask, side, px_per_block=self.bim.px_per_block)
        if line is None:
            return None
        p, d = line
        return self.view.px_to_stage(p), self.view.dir_to_stage(d)

    def edge_points(self, side, window=None):
        """
        Stage (N, 2) die edge sample points (see edge_samples())
        """
        pts = edge_samples(self.mask, side, window=window)
        return np.array([
            self.view.px_to_stage(p * self.bim.px_per_block) for p in pts
        ]).reshape(-1, 2)

    def corner(self, corner):
        p = find_corner(self.mask, corner, px_per_block=self.bim.px_per_block)
        if p is None:
            return None
        return self.view.px_to_stage(p)

    def die_bbox_corner(self, corner):
        """
        Stage position of a corner of the die mask bounding box or None if no die
        A rough corner estimate when the edges are too close to the frame to fit
        """
        rows, cols = np.nonzero(self.mask)
        if not len(rows):
            return None
        x = cols.min() if corner[1] == "l" else cols.max() + 1
        y = rows.max() + 1 if corner[0] == "l" else rows.min()
        return self.view.px_to_stage(
            np.array((x, y), dtype=np.float64) * self.bim.px_per_block)

    def mask_image(self):
        """
        Debug image: uint8 mask scaled up to about the original size
        """
        m = self.mask.astype(np.uint8) * 255
        scale = max(1, int(self.bim.px_per_block))
        return np.kron(m, np.ones((scale, scale), dtype=np.uint8))


def walk_to_corner(observe,
                   start,
                   walk_dir,
                   edge_side,
                   corner,
                   step,
                   max_distance,
                   max_turn=20.0,
                   max_off=0.1,
                   max_jump=0.1,
                   max_coast=4,
                   max_skew=10.0,
                   log=None):
    """
    Follow the die edge_side edge from start (a stage point on the edge)
    in direction walk_dir until corner comes into view
    observe(center) => Observation
    step: mm per view
    max_off: ignore corners further than this fraction of the view from the walked edge
    max_jump: ignore edges further than this fraction of the view from the walked edge
    max_coast: views to continue on the last heading while the edge isn't
        found (ex: glue / debris covering the edge)
    max_skew: ignore corners whose other edge is further than this (degrees)
        from perpendicular to the walked edge
    Returns the corner stage position, measured from a view centered on it
    """
    walk_dir0 = np.asarray(walk_dir, dtype=np.float64)
    walk_dir0 = walk_dir0 / np.linalg.norm(walk_dir0)
    d = walk_dir0
    pos = np.asarray(start, dtype=np.float64)
    traveled = 0.0
    coasting = 0
    # Stage points on the walked edge
    history = [pos]
    while traveled <= max_distance:
        center = pos + step * d
        obs = observe(center)
        normal = np.array((-d[1], d[0]))
        c = obs.corner(corner)
        if c is not None:
            off = abs(np.dot(c - pos, normal))
            if off > max_off * min(obs.view.view_wh()):
                log and log(
                    "  ignoring %s corner near %0.4f, %0.4f: %0.3f mm off the %s edge"
                    % (corner, c[0], c[1], off, edge_side))
                c = None
        if c is not None:
            (other, ) = set(CORNER_SIDES[corner]) - {edge_side}
            oe = obs.edge(other)
            skew = 90.0 if oe is None else math.degrees(
                math.asin(min(1.0, abs(np.dot(oe[1], d)))))
            if skew > max_skew:
                log and log(
                    "  ignoring %s corner near %0.4f, %0.4f: %s edge %0.1f deg off perpendicular"
                    % (corner, c[0], c[1], other, skew))
                c = None
        if c is not None:
            log and log("  %s corner in view near %0.4f, %0.4f" %
                        (corner, c[0], c[1]))
            refined = observe(c).corner(corner)
            if refined is None:
                log and log("  WARNING: lost %s corner while centering" %
                            corner)
                return c
            return refined
        edge = obs.edge(edge_side)
        if edge is not None:
            off = abs(np.dot(edge[0] - pos, normal))
            if off > max_jump * min(obs.view.view_wh()):
                log and log("  ignoring %s edge %0.3f mm off the walked edge" %
                            (edge_side, off))
                edge = None
        if edge is None:
            coasting += 1
            if coasting > max_coast:
                raise DieFindError(
                    "Lost the die %s edge near %0.4f, %0.4f (die fraction %0.2f)"
                    % (edge_side, center[0], center[1], obs.die_fraction()))
            log and log("  %s edge not found, continuing on the last heading" %
                        edge_side)
            pos = center
            traveled += step
            continue
        coasting = 0
        p, ed = edge
        history.append(p)
        # Die edges are straight: once there is enough of it, steer by a
        # fit of the whole walked edge rather than one view's fit
        if len(history) >= 3:
            p, ed = _tls(np.array(history))
        ed = _orient(ed, walk_dir0)
        # Don't let a bad fit steer far off the original heading
        if math.degrees(math.acos(min(1.0, np.dot(ed, walk_dir0)))) <= max_turn:
            d = ed
        # Re-center on the edge to keep it in the middle of the view
        pos = p + np.dot(center - p, d) * d
        traveled += step
    raise DieFindError("No %s corner within %0.3f mm" % (corner, max_distance))


def find_ll(observe, start, log=None):
    """
    Lower left die corner, measured from a view centered on it
    start: stage (x, y) with the die lower left corner in view
    observe(center) => Observation (classifier already trained)
    Returns (ll, bottom edge direction, left edge direction)
    """
    obs = observe(start)
    c = obs.corner("ll")
    if c is None:
        # Corner too close to the frame edge? Center on the die extent and retry
        guess = obs.die_bbox_corner("ll")
        if guess is not None and obs.die_fraction() < 0.95:
            log and log("  ll corner not found, retrying near %0.4f, %0.4f" %
                        (guess[0], guess[1]))
            c = observe(guess).corner("ll")
    if c is None:
        raise DieFindError(
            "Die lower left corner not found in the start view (die fraction %0.2f)."
            " The lower left of the view must show bare substrate" %
            obs.die_fraction())
    obs = observe(c)
    ll = obs.corner("ll")
    if ll is None:
        raise DieFindError("Lost the lower left corner while centering")
    bottom = obs.edge("bottom")
    left = obs.edge("left")
    log and log("  ll corner at %0.4f, %0.4f" % (ll[0], ll[1]))
    xdir = bottom[1] if bottom else np.array((1.0, 0.0))
    ydir = left[1] if left else np.array((0.0, 1.0))
    return ll, xdir, ydir


def find_die(observe, start, view_wh, step_frac=0.6, max_size=50.0, log=None):
    """
    Find the die lower left, lower right and upper left corners
    by walking the edges
    start: stage (x, y) with the die lower left corner in view
    view_wh: (x, y) mm field of view
    observe(center) => Observation (classifier already trained)
    Returns dict of corner name => stage (x, y) numpy array
    """
    ll, xdir, ydir = find_ll(observe, start, log=log)
    lr = walk_edge(observe, ll, xdir, "lr", view_wh, step_frac, max_size,
                   log)
    ul = walk_edge(observe, ll, ydir, "ul", view_wh, step_frac, max_size,
                   log)
    return {"ll": ll, "lr": lr, "ul": ul}


def walk_edge(observe, ll, direction, corner, view_wh, step_frac, max_size,
              log):
    """
    lr or ul corner by walking the bottom / left edge from ll
    """
    if corner == "lr":
        side, step = "bottom", step_frac * view_wh[0]
        log and log("Walking bottom edge to the lower right corner")
    else:
        side, step = "left", step_frac * view_wh[1]
        log and log("Walking left edge to the upper left corner")
    ret = walk_to_corner(observe,
                         ll,
                         direction,
                         side,
                         corner,
                         step=step,
                         max_distance=max_size,
                         log=log)
    log and log("  %s corner at %0.4f, %0.4f" % (corner, ret[0], ret[1]))
    return ret


def fit_offset(pts, direction, tol):
    """
    Robust line with a given direction through pts: the offset most points
    are within tol of, refined to their mean
    Returns (point, direction, inlier points) or None
    """
    pts = np.asarray(pts, dtype=np.float64).reshape(-1, 2)
    if not len(pts):
        return None
    d = np.asarray(direction, dtype=np.float64)
    d = d / np.linalg.norm(d)
    n = np.array((-d[1], d[0]))
    offs = pts @ n
    counts = (np.abs(offs[:, None] - offs[None, :]) <= tol).sum(axis=0)
    best = offs[np.argmax(counts)]
    keep = np.abs(offs - best) <= tol
    return float(offs[keep].mean()) * n, d, pts[keep]


def rough_corners(points, tol, min_points=8):
    """
    Die corners (ll, lr, ul, ur) from edge sample points: edge line intersections
    points: side => stage (N, 2) points (ex: Observation.edge_points() of
        mosaic areas where that side was imaged)
        The bottom and left edges should be sampled along most of their length
    tol: line fit inlier distance (mm)
    The top / right edges are fit parallel to the bottom / left edges
    (a parallelogram, as XY3P scans): they may only be sampled near their ends
    Returns dict of corner name => stage (x, y) numpy array
    Raises DieFindError if an edge isn't found
    """
    edges = {}
    for side, parallel in (("bottom", None), ("left", None),
                           ("top", "bottom"), ("right", "left")):
        pts = np.asarray(points.get(side, ()),
                         dtype=np.float64).reshape(-1, 2)
        if parallel:
            fit = fit_offset(pts, edges[parallel][1], tol)
        else:
            fit = fit_line(pts, tol=tol, min_points=min_points)
        if fit is None or len(fit[2]) < min_points:
            raise DieFindError("Die %s edge not found in the mosaic (%u points)"
                               % (side, len(pts)))
        edges[side] = fit[:2]
    ret = {}
    for corner, (s1, s2) in CORNER_SIDES.items():
        p = intersect_lines(*edges[s1], *edges[s2])
        if p is None:
            raise DieFindError("Die %s / %s edges don't intersect" % (s1, s2))
        ret[corner] = p
    return ret


def predict_corners(ll, xdir, ydir, points, ends, tol, slack, min_points=8):
    """
    Rough lr / ul corners from what a (partial) mosaic found
    Edges that fit intersect, a missing bottom / left edge runs from ll along
    xdir / ydir and a missing right / top edge is where the die was seen to end
    ll, xdir, ydir: see find_ll()
    points: side => stage (N, 2) edge sample points (ex:
        Observation.edge_points() of mosaic areas where that side was imaged)
        Bottom / left sampled along most of their length, top / right maybe
        only near their ends: fit parallel to the bottom / left
        (a parallelogram, as XY3P scans)
    ends: corner => how far the die was seen along the edge to it, or None
        lr: x of the right end, ul: y of the top end
    slack: (x, y) mm. A right / top edge fit this far short of the end is a
        misclassified die end (ex: a die texture change): the end is used
    Returns {corner: (stage (x, y), unit direction along the edge toward it,
        "edges" or "extent")}. Corners without an estimate are left out
    """
    ll = np.asarray(ll, dtype=np.float64)
    pts = {
        side: np.asarray(points.get(side, ()),
                         dtype=np.float64).reshape(-1, 2)
        for side in ("bottom", "left", "top", "right")
    }

    def line(side, default):
        default = np.asarray(default, dtype=np.float64)
        default = default / np.linalg.norm(default)
        fit = fit_line(pts[side], tol=tol, min_points=min_points)
        if fit is not None and abs(np.dot(fit[1], default)) > 0.9:
            return fit[0], _orient(fit[1], default)
        return ll, default

    bottom = line("bottom", xdir)
    left = line("left", ydir)
    ret = {}
    for corner, (p, d), other, side, axis in (("lr", bottom, left, "right",
                                               0), ("ul", left, bottom,
                                                    "top", 1)):
        c = None
        fit = fit_offset(pts[side], other[1], tol)
        if fit is not None and len(fit[2]) >= min_points:
            c = intersect_lines(p, d, *fit[:2])
            source = "edges"
        end = ends.get(corner)
        if end is not None and (c is None or c[axis] < end - slack[axis]):
            c = p + d * (end - p[axis]) / d[axis]
            source = "extent"
        if c is not None:
            ret[corner] = (c, d, source)
    return ret


def _measure_corner(observe, obs, corner, view_wh, recenter, log, retry):
    """
    corner in obs or None
    retry: if not found, look again centered on the die extent
        (ex: corner too close to the frame edge)
    Measured again centered on the corner if further than recenter (fraction
    of the view) from the view center
    """
    c = obs.corner(corner)
    if c is None and retry:
        guess = obs.die_bbox_corner(corner)
        if guess is not None and 0.0 < obs.die_fraction() < 0.95:
            log and log("  %s corner not found, retrying near %0.4f, %0.4f" %
                        (corner, guess[0], guess[1]))
            c = observe(guess).corner(corner)
    if c is None:
        return None
    if np.linalg.norm(c - obs.view.center) > recenter * min(view_wh):
        refined = observe(c).corner(corner)
        if refined is None:
            log and log("  WARNING: lost %s corner while centering" % corner)
        else:
            c = refined
    return c


def refine_corner(observe, rough, corner, view_wh, recenter=0.2, log=None):
    """
    Measure a corner from a view centered on its rough position
    rough: stage (x, y) estimate (ex: predict_corners())
    recenter: measure again centered on the corner if it's further than
        this fraction of the view from the rough position
    Returns the corner stage position
    Raises DieFindError if the corner isn't found
    """
    rough = np.asarray(rough, dtype=np.float64)
    obs = observe(rough)
    c = _measure_corner(observe, obs, corner, view_wh, recenter, log, True)
    if c is None:
        raise DieFindError(
            "%s corner not found near %0.4f, %0.4f (die fraction %0.2f)" %
            (corner, rough[0], rough[1], obs.die_fraction()))
    log and log("  %s corner %0.4f mm from the rough position" %
                (corner, np.linalg.norm(c - rough)))
    return c


# Edge leading from ll to a corner, axis along it
CORNER_WALK = {"lr": ("bottom", 0), "ul": ("left", 1)}


def search_corner(observe,
                  rough,
                  corner,
                  direction,
                  view_wh,
                  step_frac=0.6,
                  max_views=8,
                  recenter=0.2,
                  log=None):
    """
    Measure the lr / ul corner near a rough estimate (ex: predict_corners())
    The first view is refine_corner(). Without the corner in view, step along
    the edge leading to it: forward if the die runs past the view, back if
    there is no die, half the step after each reversal
    direction: along the edge toward the corner (ex: bottom edge for lr)
    Returns the corner stage position
    Raises DieFindError if it isn't found within max_views
    """
    side, axis = CORNER_WALK[corner]
    rough = np.asarray(rough, dtype=np.float64)
    d = np.asarray(direction, dtype=np.float64)
    d = d / np.linalg.norm(d)
    pos = rough
    step = step_frac * view_wh[axis]
    last = None
    for _ in range(max_views):
        obs = observe(pos)
        extent = obs.die_x_range() if axis == 0 else obs.die_y_range()
        block = obs.bim.px_per_block * obs.view.mm_per_px
        ends = (extent is not None
                and extent[1] < pos[axis] + view_wh[axis] / 2 - 2 * block)
        c = _measure_corner(observe, obs, corner, view_wh, recenter, log,
                            ends)
        if c is not None:
            log and log("  %s corner %0.4f mm from the rough position" %
                        (corner, np.linalg.norm(c - rough)))
            return c
        move = -1 if extent is None else 1
        if last is not None and move != last:
            step /= 2
        last = move
        edge = obs.edge(side)
        if edge is not None:
            on_edge = edge[0] + np.dot(pos - edge[0], d) * d
            # Keep on the edge unless it's something else (ex: debris)
            if np.linalg.norm(on_edge - pos) < min(view_wh) / 4:
                pos = on_edge
        pos = pos + move * step * d
        log and log("  %s corner not in view, %s along the %s edge" %
                    (corner, "on" if move > 0 else "back", side))
    raise DieFindError("%s corner not found near %0.4f, %0.4f" %
                       (corner, rough[0], rough[1]))


def die_summary(corners):
    """
    Width, height (mm) and skew angles (degrees) of a die from ll, lr, ul
    rotation: bottom edge angle vs stage x
    skew: deviation of the ll corner from 90 degrees
    """
    ll, lr, ul = (np.asarray(corners[k]) for k in ("ll", "lr", "ul"))
    u = lr - ll
    v = ul - ll
    rotation = math.degrees(math.atan2(u[1], u[0]))
    cosang = np.dot(u, v) / (np.linalg.norm(u) * np.linalg.norm(v))
    skew = 90.0 - math.degrees(math.acos(max(-1.0, min(1.0, cosang))))
    return {
        "width": float(np.linalg.norm(u)),
        "height": float(np.linalg.norm(v)),
        "rotation": rotation,
        "skew": skew,
    }


def predict_ur(corners):
    return np.asarray(corners["lr"]) + np.asarray(
        corners["ul"]) - np.asarray(corners["ll"])


def ur_outside(corners, found):
    """
    How far (mm) a found ur corner is past predict_ur(), along the die
    bottom (u) and left (v) edge directions. Negative: inside
    """
    ll, lr, ul = (np.asarray(corners[k], dtype=np.float64)
                  for k in ("ll", "lr", "ul"))
    u = (lr - ll) / np.linalg.norm(lr - ll)
    v = (ul - ll) / np.linalg.norm(ul - ll)
    delta = np.asarray(found, dtype=np.float64) - predict_ur(corners)
    return float(np.dot(delta, u)), float(np.dot(delta, v))


def scan_corners(corners, border):
    """
    Expand the die by border along its edges
    These are the planner XY3P corners (outer corners of the scan area)

    corners: stage ll, lr, ul die corners
    border: (x, y) mm to keep around the die
    """
    ll, lr, ul = (np.asarray(corners[k], dtype=np.float64)
                  for k in ("ll", "lr", "ul"))
    u = (lr - ll) / np.linalg.norm(lr - ll)
    v = (ul - ll) / np.linalg.norm(ul - ll)
    bx, by = border
    return {
        "ll": ll - bx * u - by * v,
        "lr": lr + bx * u - by * v,
        "ul": ul - bx * u + by * v,
    }


def xy3p_corners(corners, view_wh, border):
    """
    die corners => XY3P corner positions
    These are view center positions as the Argus XY3P "Set" buttons record
    (the planner then extends each by half a view)

    corners: stage ll, lr, ul die corners
    view_wh: (x, y) mm field of view
    border: (x, y) mm to keep around the die, along the die edges
    """
    scan = scan_corners(corners, border)
    xv, yv = view_wh
    return {
        "ll": scan["ll"] + (xv / 2, yv / 2),
        "ul": scan["ul"] + (xv / 2, -yv / 2),
        "lr": scan["lr"] + (-xv / 2, yv / 2),
    }
