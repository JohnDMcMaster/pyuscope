"""
Image metrics for objective evaluation (Qt free, numpy / OpenCV)

Images are numpy arrays, (h, w, 3) RGB or (h, w) gray, uint8 or uint16
(load_image()). An roi is (x, y, w, h) in pixels

Field radii are normalized to the half diagonal (0 center, 1 corner) like
lensfun's models
"""

import math

import cv2
import numpy as np

from uscope.cal.analysis.fitting import peak_quadratic

CHANNELS = ("r", "g", "b")


def load_image(fn):
    """RGB (h, w, 3) or gray (h, w) array at the file's bit depth"""
    arr = cv2.imread(fn, cv2.IMREAD_UNCHANGED)
    if arr is None:
        raise IOError("Failed to read %s" % fn)
    if arr.ndim == 3:
        if arr.shape[2] == 4:
            arr = arr[:, :, :3]
        arr = arr[:, :, ::-1]
    return np.ascontiguousarray(arr)


def to_gray(arr):
    """float32 gray"""
    arr = np.asarray(arr)
    if arr.ndim == 3:
        return arr.astype(np.float32).mean(axis=2)
    return arr.astype(np.float32)


def crop(arr, roi):
    if roi is None:
        return arr
    x, y, w, h = [int(v) for v in roi]
    return arr[y:y + h, x:x + w]


def center_roi(w, h, fraction):
    cw = max(1, int(round(w * fraction)))
    ch = max(1, int(round(h * fraction)))
    return (w - cw) // 2, (h - ch) // 2, cw, ch


def half_diagonal(w, h):
    return math.hypot(w / 2.0, h / 2.0)


def norm_radius(px, py, w, h):
    """Distance of (px, py) from the frame center over the half diagonal"""
    return math.hypot(px - w / 2.0, py - h / 2.0) / half_diagonal(w, h)


"""
Focus
"""


def focus_score(arr, roi=None, sigma=1.0):
    """
    (raw, normalized): Laplacian variance after a light blur, and the same
    over the squared mean level so a brighter objective / exposure doesn't
    score higher by itself. Both 0 for a flat image
    """
    g = to_gray(crop(arr, roi))
    # Flat: exactly 0, not float rounding noise from the blur
    if g.size < 9 or g.min() == g.max():
        return 0.0, 0.0
    if sigma > 0:
        g = cv2.GaussianBlur(g, (0, 0), sigma)
    lap = cv2.Laplacian(g, cv2.CV_32F)
    raw = float(lap.var())
    mean = float(g.mean())
    return raw, (raw / (mean * mean) if mean > 0 else 0.0)


def channel_focus_scores(arr, roi=None):
    """{channel: normalized focus score}, gray only images give {"g": ...}"""
    arr = crop(arr, roi)
    if np.asarray(arr).ndim != 3:
        return {"g": focus_score(arr)[1]}
    return {c: focus_score(arr[:, :, i])[1] for i, c in enumerate(CHANNELS)}


def focus_curve(zs, scores):
    """
    Best focus and curve width from scores vs Z
    Returns {best_z, peak, width (same unit as zs), baseline, clipped}
    width: full width at half the peak above the baseline, None if it
    can't be bracketed. clipped: the peak is at an end of the sweep
    """
    pairs = sorted(zip([float(z) for z in zs], [float(s) for s in scores]))
    if not pairs:
        return {
            "best_z": None,
            "peak": None,
            "width": None,
            "baseline": None,
            "clipped": True,
        }
    zs = np.array([p[0] for p in pairs])
    ss = np.array([p[1] for p in pairs])
    i = int(np.argmax(ss))
    best_z, peak = peak_quadratic(zs, ss)
    baseline = float(ss.min())
    half = baseline + (peak - baseline) / 2.0
    clipped = i == 0 or i == len(ss) - 1

    def cross(direction):
        j = i
        while 0 <= j + direction < len(ss):
            if ss[j + direction] < half:
                z1, s1 = zs[j], ss[j]
                z2, s2 = zs[j + direction], ss[j + direction]
                if s1 == s2:
                    return float(z2)
                return float(z1 + (half - s1) * (z2 - z1) / (s2 - s1))
            j += direction
        return None

    left = cross(-1)
    right = cross(+1)
    width = None
    if left is not None and right is not None:
        width = right - left
    return {
        "best_z": float(best_z),
        "peak": float(peak),
        "width": width,
        "baseline": baseline,
        "clipped": bool(clipped),
    }


"""
Feature location
"""


def local_contrast_map(arr, scale_w=512, sigma_hp=4.0, sigma_lp=12.0):
    """
    (map, scale): local high pass energy over the mean level on a
    downscaled copy; multiply map coordinates by scale for pixels
    """
    g = to_gray(arr)
    h, w = g.shape
    scale = 1.0
    if w > scale_w:
        scale = w / float(scale_w)
        g = cv2.resize(g, (scale_w, max(1, int(round(h / scale)))),
                       interpolation=cv2.INTER_AREA)
    mean = float(g.mean()) or 1.0
    hp = g - cv2.GaussianBlur(g, (0, 0), sigma_hp)
    energy = cv2.GaussianBlur(hp * hp, (0, 0), sigma_lp)
    return np.sqrt(np.maximum(energy, 0)) / mean, scale


def locate_feature(arr):
    """
    (px, py, contrast) of the most detailed spot: where the target is on an
    otherwise clear frame. contrast is local RMS high pass over the mean
    """
    m, scale = local_contrast_map(arr)
    iy, ix = np.unravel_index(int(np.argmax(m)), m.shape)
    return (ix + 0.5) * scale, (iy + 0.5) * scale, float(m[iy, ix])


def feature_contrast(arr):
    """Peak local contrast (locate_feature()[2])"""
    return locate_feature(arr)[2]


# Below this a frame is taken as clear glass
CLEAR_CONTRAST = 0.02


def is_clear(arr, threshold=CLEAR_CONTRAST):
    return feature_contrast(arr) < threshold


"""
Lateral color
"""


def channel_offsets(arr, roi=None):
    """
    Sub pixel shift of R and B relative to G by phase correlation:
    {"r": {"dx", "dy", "response"}, "b": {...}}, None for gray images
    """
    arr = crop(arr, roi)
    if np.asarray(arr).ndim != 3:
        return None
    chans = [arr[:, :, i].astype(np.float32) for i in range(3)]
    # Shapes only, not shading: illumination falloff would bias the peak
    chans = [c - cv2.GaussianBlur(c, (0, 0), 8.0) for c in chans]
    h, w = chans[0].shape
    window = cv2.createHanningWindow((w, h), cv2.CV_32F)
    g = chans[1]
    ret = {}
    for name, c in (("r", chans[0]), ("b", chans[2])):
        (dx, dy), response = cv2.phaseCorrelate(g, c, window)
        ret[name] = {
            "dx": float(dx),
            "dy": float(dy),
            "response": float(response)
        }
    return ret


def radial_component(dx, dy, px, py, w, h):
    """Component of a shift at (px, py) along the direction from center"""
    rx = px - w / 2.0
    ry = py - h / 2.0
    r = math.hypot(rx, ry)
    if r == 0:
        return 0.0
    return (dx * rx + dy * ry) / r


def tca_linear(samples):
    """
    lensfun tca linear model scale k (r_channel = k * r_green) from
    [(r_px, radial_offset_px)], radius weighted. 1.0 if no data
    """
    num = 0.0
    den = 0.0
    for r, off in samples:
        if r <= 0:
            continue
        num += r * off
        den += r * r
    if den == 0:
        return 1.0
    return 1.0 + num / den


"""
Vignetting / brightness
"""


def radial_profile(arr, n_rings=12):
    """
    Mean level per ring of normalized radius: {"r": [...], "mean": [...],
    "r_mean": [[...]], "g_mean", "b_mean"} (per channel keys only for RGB)
    r is the ring center radius over the half diagonal (corner = 1)
    """
    a = np.asarray(arr).astype(np.float32)
    h, w = a.shape[:2]
    yy, xx = np.mgrid[0:h, 0:w]
    rr = np.hypot(xx - w / 2.0 + 0.5, yy - h / 2.0 + 0.5) / half_diagonal(w, h)
    edges = np.linspace(0, 1.0, n_rings + 1)
    idx = np.clip((rr * n_rings).astype(int), 0, n_rings - 1)
    counts = np.bincount(idx.ravel(), minlength=n_rings)
    ret = {"r": [float((edges[i] + edges[i + 1]) / 2) for i in range(n_rings)]}
    gray = to_gray(a)
    ret["mean"] = [
        float(v) for v in
        np.bincount(idx.ravel(), weights=gray.ravel(), minlength=n_rings) /
        np.maximum(counts, 1)
    ]
    if a.ndim == 3:
        for i, c in enumerate(CHANNELS):
            ret[c + "_mean"] = [
                float(v) for v in np.bincount(
                    idx.ravel(), weights=a[:, :,
                                           i].ravel(), minlength=n_rings) /
                np.maximum(counts, 1)
            ]
    return ret


def vignetting_fit(rs, values):
    """
    lensfun pa model v(r) = 1 + k1 r^2 + k2 r^4 + k3 r^6 with v relative
    to the center. Returns (k1, k2, k3)
    """
    rs = np.asarray(rs, dtype=float)
    vs = np.asarray(values, dtype=float)
    if len(rs) < 3 or vs[0] == 0:
        return 0.0, 0.0, 0.0
    vs = vs / vs[0] - 1.0
    a = np.stack([rs**2, rs**4, rs**6], axis=1)
    k, _res, _rank, _sv = np.linalg.lstsq(a, vs, rcond=None)
    return tuple(float(v) for v in k)


def center_level(arr, fraction=0.1):
    """Mean of the central fraction of the frame, per channel for RGB"""
    a = np.asarray(arr)
    h, w = a.shape[:2]
    c = crop(a, center_roi(w, h, fraction)).astype(np.float32)
    if a.ndim == 3:
        return {ch: float(c[:, :, i].mean()) for i, ch in enumerate(CHANNELS)}
    return {"g": float(c.mean())}


"""
Slanted edge MTF
"""


def find_edge_rois(arr,
                   size=48,
                   step=16,
                   min_contrast=0.15,
                   angle_range=(1.5, 30.0),
                   max_rois=12):
    """
    Windows holding one straight, slightly slanted, high contrast edge for
    slanted_edge_mtf(): [{"roi": (x, y, w, h), "angle": deg off axis,
    "contrast": fraction of full scale, "score"}], best first
    min_contrast: of the image's level range
    """
    g = to_gray(arr)
    h, w = g.shape
    if h < size or w < size:
        return []
    full = float(np.percentile(g, 99.5) - np.percentile(g, 0.5))
    if full <= 0:
        return []
    kernel = np.ones((size, size), np.uint8)
    lo = cv2.erode(g, kernel)
    hi = cv2.dilate(g, kernel)
    contrast = (hi - lo) / full
    gx = cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)
    box = (size, size)
    jxx = cv2.boxFilter(gx * gx, -1, box, normalize=False)
    jyy = cv2.boxFilter(gy * gy, -1, box, normalize=False)
    jxy = cv2.boxFilter(gx * gy, -1, box, normalize=False)
    trace = jxx + jyy
    coherence = np.sqrt((jxx - jyy)**2 + 4 * jxy**2) / np.maximum(trace, 1e-6)
    theta = 0.5 * np.arctan2(2 * jxy, jxx - jyy)
    off = np.degrees(theta) % 90.0
    off = np.minimum(off, 90.0 - off)

    half = size // 2
    ys = np.arange(half, h - half, step)
    xs = np.arange(half, w - half, step)
    cy, cx = np.meshgrid(ys, xs, indexing="ij")
    ok = (contrast[cy, cx] >= min_contrast) & (coherence[cy, cx] >= 0.95) & (
        off[cy, cx] >= angle_range[0]) & (off[cy, cx] <= angle_range[1])
    cand = [(float(contrast[y, x] * coherence[y, x]), int(x), int(y))
            for y, x in zip(cy[ok], cx[ok])]
    cand.sort(reverse=True)
    out = []
    for score, x, y in cand[:400]:
        win = g[y - half:y + half, x - half:x + half]
        lo_v = float(np.percentile(win, 5))
        hi_v = float(np.percentile(win, 95))
        c = hi_v - lo_v
        if c <= 0:
            continue
        mask = win > (lo_v + hi_v) / 2.0
        frac = float(mask.mean())
        # Edge through the middle, flat on both sides (not a thin line)
        if not 0.3 <= frac <= 0.7:
            continue
        if win[mask].std() > 0.12 * c or win[~mask].std() > 0.12 * c:
            continue
        if any(
                abs(o["roi"][0] - (x - half)) < size and abs(o["roi"][1] -
                                                             (y - half)) < size
                for o in out):
            continue
        out.append({
            "roi": (x - half, y - half, size, size),
            "angle": float(off[y, x]),
            "contrast": c / full,
            "score": score,
        })
        if len(out) >= max_rois:
            break
    return out


def slanted_edge_mtf(arr, oversample=4, window_px=24):
    """
    ISO 12233 style MTF from one slanted edge window (find_edge_rois())
    Returns {ok, mtf50 (cycles / pixel), mtf_nyquist, angle_deg, contrast,
    freqs, mtf} or {ok: False, reason}
    """
    g = to_gray(arr)
    if g.ndim != 2 or min(g.shape) < 8:
        return {"ok": False, "reason": "too small"}
    # Make the edge roughly vertical: level changes along x
    if np.abs(np.diff(g, axis=0)).sum() > np.abs(np.diff(g, axis=1)).sum():
        g = g.T
    h, w = g.shape
    d = np.abs(np.diff(g, axis=1))
    rows = []
    xs = []
    for y in range(h):
        s = d[y].sum()
        if s <= 0:
            continue
        rows.append(y)
        xs.append(float((d[y] * (np.arange(w - 1) + 0.5)).sum() / s))
    if len(rows) < 4:
        return {"ok": False, "reason": "no edge"}
    a, b = np.polyfit(rows, xs, 1)
    angle = math.degrees(math.atan(a))
    yy, xx = np.mgrid[0:h, 0:w]
    dist = xx - (a * yy + b)
    bins = np.round(dist * oversample).astype(int)
    bins -= bins.min()
    nb = int(bins.max()) + 1
    counts = np.bincount(bins.ravel(), minlength=nb)
    sums = np.bincount(bins.ravel(), weights=g.ravel(), minlength=nb)
    filled = counts > 0
    if filled.sum() < 8:
        return {"ok": False, "reason": "no edge"}
    esf = np.interp(np.arange(nb), np.flatnonzero(filled),
                    sums[filled] / counts[filled])
    lsf = np.gradient(esf)
    peak = int(np.argmax(np.abs(lsf)))
    hw = window_px * oversample // 2
    lo = max(0, peak - hw)
    hi = min(nb, peak + hw)
    seg = lsf[lo:hi]
    if len(seg) < 8:
        return {"ok": False, "reason": "edge at the border"}
    seg = seg * np.hamming(len(seg))
    mtf = np.abs(np.fft.rfft(seg))
    if mtf[0] == 0:
        return {"ok": False, "reason": "flat"}
    mtf = mtf / mtf[0]
    # Bin spacing is 1 / oversample pixel
    freqs = np.fft.rfftfreq(len(seg), d=1.0 / oversample)
    contrast = float(abs(esf[-1] - esf[0]))

    def crossing(level):
        for i in range(1, len(mtf)):
            if mtf[i] < level:
                f1, f2 = freqs[i - 1], freqs[i]
                m1, m2 = mtf[i - 1], mtf[i]
                return float(f1 + (level - m1) * (f2 - f1) / (m2 - m1))
        return None

    return {
        "ok": True,
        "mtf50": crossing(0.5),
        "mtf_nyquist": float(np.interp(0.5, freqs, mtf)),
        "angle_deg": angle,
        "contrast": contrast,
        "freqs": [float(f) for f in freqs if f <= 1.0],
        "mtf": [float(m) for f, m in zip(freqs, mtf) if f <= 1.0],
    }


def image_mtf(arr, max_rois=12):
    """
    MTF50 over the best edges of a frame: {n, mtf50 (median, cycles / px),
    mtf50_min, mtf50_max, rois: [...]}; n 0 if no usable edge
    """
    rois = find_edge_rois(arr, max_rois=max_rois)
    results = []
    for r in rois:
        m = slanted_edge_mtf(crop(arr, r["roi"]))
        if m.get("ok") and m.get("mtf50"):
            results.append({
                "roi": list(r["roi"]),
                "angle_deg": m["angle_deg"],
                "mtf50": m["mtf50"],
                "mtf_nyquist": m["mtf_nyquist"],
            })
    if not results:
        return {"n": 0, "mtf50": None, "rois": []}
    vals = [r["mtf50"] for r in results]
    return {
        "n": len(results),
        "mtf50": float(np.median(vals)),
        "mtf50_min": float(min(vals)),
        "mtf50_max": float(max(vals)),
        "rois": results,
    }


"""
Distortion
"""


def distortion_poly3(samples):
    """
    lensfun poly3 r_d = r_u (1 - k1 + k1 r_u^2) plus a free scale from
    [(r_undistorted, r_distorted)] in half diagonal units
    Returns {"k1", "scale", "rms"}; k1 0 with too few points
    """
    pts = [(float(u), float(d)) for u, d in samples if u > 0]
    if len(pts) < 2:
        return {"k1": 0.0, "scale": 1.0, "rms": None}
    ru = np.array([p[0] for p in pts])
    rd = np.array([p[1] for p in pts])
    a = np.stack([ru, ru**3], axis=1)
    (ca, cb), _res, _rank, _sv = np.linalg.lstsq(a, rd, rcond=None)
    scale = ca + cb
    k1 = cb / scale if scale else 0.0
    fit = ca * ru + cb * ru**3
    return {
        "k1": float(k1),
        "scale": float(scale),
        "rms": float(np.sqrt(np.mean((fit - rd)**2))),
    }


def tick_positions(profile, min_separation=3):
    """
    Sub pixel positions of ruler ticks along a 1D profile: peaks of the
    deviation from the local median level
    """
    p = np.asarray(profile, dtype=np.float32)
    if len(p) < 8:
        return []
    k = max(5, 2 * (len(p) // 20) + 1)
    base = np.convolve(p, np.ones(k) / k, mode="same")
    dev = np.abs(p - base)
    thr = dev.max() * 0.4
    out = []
    i = 1
    while i < len(dev) - 1:
        if dev[i] >= thr and dev[i] >= dev[i - 1] and dev[i] >= dev[i + 1]:
            # Parabolic refinement
            y0, y1, y2 = dev[i - 1], dev[i], dev[i + 1]
            den = y0 - 2 * y1 + y2
            off = 0.5 * (y0 - y2) / den if den != 0 else 0.0
            x = i + float(np.clip(off, -0.5, 0.5))
            if out and x - out[-1] < min_separation:
                i += 1
                continue
            out.append(x)
            i += min_separation
            continue
        i += 1
    return out


def ruler_pitch(arr, roi=None):
    """
    Tick pitch of a ruler frame along the axis with the stronger
    periodicity: {axis, n, pitch_px, pitch_slope (relative change per
    pixel), positions}; n 0 if no ruler
    """
    g = to_gray(crop(arr, roi))
    best = {"axis": None, "n": 0, "pitch_px": None, "pitch_slope": None}
    for axis, name in ((0, "x"), (1, "y")):
        prof = g.mean(axis=axis)
        ticks = tick_positions(prof)
        if len(ticks) < 4:
            continue
        ticks = np.array(ticks)
        pitches = np.diff(ticks)
        med = float(np.median(pitches))
        # Drop numbers / gaps: pitches far from the median
        keep = np.abs(pitches - med) < 0.3 * med
        if keep.sum() < 3:
            continue
        mids = (ticks[:-1] + ticks[1:])[keep] / 2.0
        slope, _b = np.polyfit(mids, pitches[keep], 1)
        if best["n"] < int(keep.sum()):
            best = {
                "axis": name,
                "n": int(keep.sum()),
                "pitch_px": med,
                "pitch_slope": float(slope / med),
                "positions": [float(t) for t in ticks],
            }
    return best
