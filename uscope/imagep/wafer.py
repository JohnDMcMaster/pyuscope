"""Fit a circular wafer to calibrated views of its rim, in stage mm."""

import math

import cv2
import numpy as np
from scipy.optimize import least_squares

from uscope.imagep.die_finder import (BlockImage, Observation,
                                      SubstrateClassifier)

DIAMETERS = {
    "Auto (curvature)": None,
    "1 inch (25.4 mm)": 25.4,
    "2 inch (50.8 mm)": 50.8,
    "3 inch (76.2 mm)": 76.2,
    "100 mm": 100,
    "125 mm": 125,
    "150 mm": 150,
    "200 mm": 200,
    "300 mm": 300,
}
# Outward normals. Y increases toward image top.
SIDES = {"Left": (-1, 0), "Right": (1, 0), "Top": (0, 1), "Bottom": (0, -1)}


class WaferError(ValueError):
    pass


def fit_circle(points, radius=None):
    """Algebraic seed followed by a radial fit, optionally at fixed radius."""
    pts = np.asarray(points, dtype=float)
    origin = pts.mean(axis=0)
    p = pts - origin
    a = np.column_stack((2 * p, np.ones(len(p))))
    coeff, _, rank, _ = np.linalg.lstsq(a, (p * p).sum(axis=1), rcond=None)
    if rank < 3:
        raise WaferError("No curvature. Start on a curved edge, away from the flat.")
    center = coeff[:2] + origin
    r = np.linalg.norm(pts - center, axis=1).mean()
    initial = np.r_[center, r] if radius is None else center

    def residual(x):
        return np.linalg.norm(pts - x[:2], axis=1) - (
            x[2] if radius is None else radius)

    result = least_squares(residual, initial)
    return result.x[:2], float(result.x[2] if radius is None else radius)


def side_for(normal):
    return max(SIDES, key=lambda key: np.dot(SIDES[key], normal))


def edge(obs, side):
    """Point and consistently oriented tangent, even on a diagonal rim."""
    points = obs.edge_points(side.lower())
    scale = obs.bim.px_per_block * obs.view.mm_per_px
    if len(points) < 8:
        return None
    vx, vy, x, y = cv2.fitLine(points, cv2.DIST_L1, 0, .001, .001).ravel()
    p, tangent = np.array([x, y]), np.array([vx, vy])
    good = points[abs((points - p) @ [-vy, vx]) <= 2 * scale]
    if len(good) < 8:
        return None
    if np.ptp(good @ tangent) < 0.3 * min(obs.view.view_wh()):
        return None
    nx, ny = SIDES[side]
    if np.dot(tangent, [-ny, nx]) < 0:
        tangent = -tangent
    # At the middle of the arc rather than the mean of a curved segment.
    near = good[np.argsort(abs((good - p) @ tangent))[:max(3, len(good)//4)]]
    return near.mean(axis=0), tangent


def find_wafer(capture, start, x_view, side="Left", diameter=None, flat="None",
               log=lambda msg: None):
    """capture((x,y)) moves to a view center and returns a settled PIL image."""
    start = np.asarray(start, dtype=float)
    im = capture(start)
    mm_px = x_view / im.width
    step = min(x_view, im.height * mm_px)
    if side == flat:
        raise WaferError("Choose a curved starting edge, away from the flat.")
    # Train on the bare stage and wafer in the first view. Keep this model
    # fixed so a feature in the wafer cannot become the new background.
    bim = BlockImage(im)
    patches = {
        "Left": (0, .35, .16, .65), "Right": (.84, .35, 1, .65),
        "Top": (.35, 0, .65, .16), "Bottom": (.35, .84, .65, 1),
    }
    normal = np.array(SIDES[side])
    model = SubstrateClassifier(min_rel_scale=.03)
    separation = model.fit(bim.region(*patches[side]),
                           bim.region(*patches[side_for(-normal)]))
    first = edge(Observation(im, start, mm_px, classifier=model), side)
    if separation <= 1 or first is None:
        raise WaferError("Center a clear curved wafer edge with bare stage outside.")

    def observe(pos):
        return Observation(capture(pos), pos, mm_px, classifier=model)

    # Walk both ways around the starting point. End the walk when the sag
    # exceeds block quantization by a wide margin. Never infer a disk from
    # a straight line (even with a size hint).
    p0, tangent = first
    outward = np.array([tangent[1], -tangent[0]])
    if outward @ normal < .6:
        raise WaferError("Check the starting side and center the rim.")
    ends = [first, first]
    points = [p0]
    for i in range(1, 25):
        for j, sign in enumerate((-1, 1)):
            point, direction = ends[j]
            obs = observe(point + sign * .85 * step * direction)
            found = edge(obs, side_for([direction[1], -direction[0]]))
            if found is None or found[1] @ direction < .75:
                raise WaferError("Lost the curved edge. Start nearer the middle of the left side.")
            ends[j] = found
            points.append(found[0])
        sag = (p0 - (ends[0][0] + ends[1][0]) / 2) @ outward
        if i >= 2 and sag >= (.12 if diameter else .5) * step:
            break
    else:
        raise WaferError("Insufficient curvature. Choose a size or a lower magnification.")

    center, radius = fit_circle(points, diameter / 2 if diameter else None)
    if not (step < radius <= 160 and (p0 - center) @ outward > .8 * radius):
        raise WaferError("Implausible wafer fit. Check size, objective and starting edge.")
    log("Initial diameter %.3f mm. Checking the opposite rim." % (2 * radius))

    def probe(direction, reach):
        # Walk in or out according to which side of the rim fills the view.
        # Limit travel and fail closed if the predicted edge isn't nearby.
        direction = np.array(direction)
        offset = 0
        for _ in range(reach):
            pos = center + direction * (radius + offset)
            obs = observe(pos)
            found = edge(obs, side_for(direction))
            if found is not None:
                return found[0]
            offset += step * (.6 if obs.die_fraction() > .5 else -.6)
        raise WaferError("Could not verify the wafer rim. Check diameter and edge contrast.")

    # Long baselines make the fit insensitive to small errors in local
    # curvature. Stay away from both poles where a horizontal flat may be.
    directions = [(-1, 0), (-.8, .6), (.8, .6), (1, 0), (.8, -.6), (-.8, -.6)]
    # Follow the perimeter from the last view to avoid repeated crossings.
    last = ends[1][0] - center
    index = np.argmax(np.asarray(directions) @ last)
    samples = [probe(d, 9) for d in directions[index:] + directions[:index]]
    center, radius = fit_circle(samples, diameter / 2 if diameter else None)
    errors = np.abs(np.linalg.norm(np.vstack((points, samples)) - center,
                                   axis=1) - radius)
    if max(errors) > .12 * step:
        raise WaferError("Rim does not match the circle. Check size or try Auto.")
    wafer = dict(x=float(center[0]), y=float(center[1]), radius=radius)
    if flat != "None":
        p = probe(SIDES[flat], 3 + math.ceil(.15 * radius / (.6 * step)))
        if abs(p[1] - center[1]) < .85 * radius:
            raise WaferError("Flat is too far from the fitted rim.")
        wafer[flat.lower()] = float(p[1])
    return wafer


def bounds(wafer, view_wh, z=None):
    """XY3P view centers enclosing the disk with margin, trimmed at a flat."""
    x, y, r = wafer["x"], wafer["y"], wafer["radius"]
    margin = wafer["margin"]
    dx = r + margin - view_wh[0] / 2
    bottom = wafer.get("bottom", y - r) - margin + view_wh[1] / 2
    top = wafer.get("top", y + r) + margin - view_wh[1] / 2
    if dx <= 0 or top <= bottom:
        raise WaferError("Wafer is too small for this field of view.")
    corners = {"ll": dict(x=x-dx, y=bottom), "lr": dict(x=x+dx, y=bottom),
               "ul": dict(x=x-dx, y=top)}
    if z is not None:
        for pos in corners.values():
            pos["z"] = z
    return corners


def intersects(wafer, pos, width, height):
    """Keep a tile if any part of its footprint intersects the padded disk."""
    dx = max(0, abs(pos["x"] - wafer["x"]) - width / 2)
    dy = max(0, abs(pos["y"] - wafer["y"]) - height / 2)
    return dx * dx + dy * dy <= (wafer["radius"] + wafer["margin"])**2
