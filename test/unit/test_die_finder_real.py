#!/usr/bin/env -S uv run
"""
Die finding (uscope/imagep/die_finder.py) on a real die
fixtures/die_wlcsp_s0.25.jpg: WLCSP panorama (solder bumps, bond metal,
circuit grid) on a textured substrate, scaled to 1/4
Camera views are rendered from it at stage positions
"""

import math
import os
import unittest

import cv2
import numpy as np
from PIL import Image

from uscope.imagep import die_finder
from uscope.imagep.die_finder import (
    DieFindError,
    Observation,
    clean_mask,
    find_corner,
    find_die,
    trimmed_fit,
    verify_corner,
)

FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures",
                       "die_wlcsp_s0.25.jpg")


class RealDie:
    """
    Renders camera views of the fixture die, optionally rotated about its ll corner
    Area outside the fixture is tiled with substrate patches from its margins
    """
    MM_PER_PX = 1.185095 / 1264 * 4
    # Die extent in the fixture: x0, y0, x1, y1 pixels
    DIE_PX = (30.75, 23.75, 812.0, 725.75)
    # Substrate margins: (x0, y0, x1, y1), inside the dark stitching frame
    MARGINS = ((4, 4, 27, -4), (815, 4, -4, -4), (4, 4, -4, 21), (4, 728, -4,
                                                                  -4))
    # Dark stitching frame width to leave out
    FRAME = 4
    PATCH = 12
    PAD = 600

    def __init__(self,
                 ll=(10.0, 20.0),
                 rotation=0.0,
                 wh=(316, 236),
                 mm_per_px=None,
                 seed=1):
        """
        wh / mm_per_px: rendered view, default the fixture resolution
        """
        self.ll = np.array(ll, dtype=np.float64)
        self.rotation = rotation
        self.wh = wh
        self.mm_per_px = mm_per_px or self.MM_PER_PX
        im = np.asarray(Image.open(FIXTURE).convert("RGB")).astype(np.float32)
        self.canvas = self.substrate_canvas(im, np.random.default_rng(seed))
        self.bg_mean = tuple(float(v) for v in im[728:, :].reshape(
            -1, 3).mean(axis=0))
        x0, y0, x1, y1 = self.DIE_PX
        self.die_wh = ((x1 - x0) * self.MM_PER_PX, (y1 - y0) * self.MM_PER_PX)
        # Die ll corner in canvas pixels
        self.ll_px = np.array((x0 + self.PAD, y1 + self.PAD))

    def substrate_canvas(self, im, rng):
        h, w = im.shape[:2]
        n = self.PATCH
        patches = []
        for x0, y0, x1, y1 in self.MARGINS:
            m = im[y0:y1, x0:x1]
            mh, mw = m.shape[:2]
            floor = 0.5 * np.median(m)
            want = len(patches) + 400
            while len(patches) < want:
                y = rng.integers(0, mh - n + 1)
                x = rng.integers(0, mw - n + 1)
                p = m[y:y + n, x:x + n]
                # Stitching holes
                if p.mean(axis=2).min() < floor:
                    continue
                if rng.random() < 0.5:
                    p = p[::-1]
                if rng.random() < 0.5:
                    p = p[:, ::-1]
                patches.append(p)
        ch, cw = h + 2 * self.PAD, w + 2 * self.PAD
        canvas = np.zeros((ch + n, cw + n, 3), dtype=np.float32)
        for y in range(0, ch, n):
            for x in range(0, cw, n):
                canvas[y:y + n, x:x + n] = patches[rng.integers(len(patches))]
        canvas = cv2.GaussianBlur(canvas[:ch, :cw], (0, 0), 0.5)
        f = self.FRAME
        canvas[self.PAD + f:self.PAD + h - f,
               self.PAD + f:self.PAD + w - f] = im[f:-f, f:-f]
        return canvas

    def corners(self):
        a = math.radians(self.rotation)
        u = np.array((math.cos(a), math.sin(a))) * self.die_wh[0]
        v = np.array((-math.sin(a), math.cos(a))) * self.die_wh[1]
        return {
            "ll": self.ll,
            "lr": self.ll + u,
            "ul": self.ll + v,
            "ur": self.ll + u + v,
        }

    def view_wh(self):
        return self.wh[0] * self.mm_per_px, self.wh[1] * self.mm_per_px

    def stage_to_canvas(self, p):
        a = math.radians(-self.rotation)
        c, s = math.cos(a), math.sin(a)
        d = np.asarray(p, dtype=np.float64) - self.ll
        q = np.array((c * d[0] - s * d[1], s * d[0] + c * d[1]))
        return self.ll_px + np.array((q[0], -q[1])) / self.MM_PER_PX

    def render(self, center):
        w, h = self.wh
        m = self.mm_per_px

        def out_to_stage(u, v):
            return (center[0] + (u + 0.5 - w / 2) * m,
                    center[1] - (v + 0.5 - h / 2) * m)

        dst = np.float32(((0, 0), (w, 0), (0, h)))
        src = np.float32(
            [self.stage_to_canvas(out_to_stage(*p)) for p in dst])
        # Maps output pixels => canvas pixels
        M = cv2.getAffineTransform(dst, src)
        out = cv2.warpAffine(self.canvas,
                             M, (w, h),
                             flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
                             borderMode=cv2.BORDER_CONSTANT,
                             borderValue=self.bg_mean)
        return np.clip(out, 0, 255).astype(np.uint8)

    def observer(self, classifier):
        def observe(center):
            return Observation(self.render(center),
                               center,
                               self.mm_per_px,
                               classifier=classifier)

        return observe

    def start(self, fx, fy):
        """
        View center with the die ll corner at image fraction (fx from left, fy from top)
        """
        vw, vh = self.view_wh()
        return self.ll + ((0.5 - fx) * vw, (fy - 0.5) * vh)


# Die ll corner position in the start view (x from left, y from top)
STARTS = (
    # As the hardware run that motivated this test
    (0.26, 0.86),
    (0.1, 0.9),
    (0.25, 0.75),
    (0.5, 0.5),
    (0.1, 0.5),
    (0.5, 0.9),
    (0.35, 0.65),
    (0.2, 0.85),
)


class TestRealDie(unittest.TestCase):
    # Corner error (mm). Border around the die is 20% of a view = 0.24 mm
    TOL = 0.1

    @classmethod
    def setUpClass(cls):
        cls.die = RealDie()

    def find(self, die, start, **kwargs):
        clf = Observation(die.render(start), start, die.mm_per_px).classifier
        return find_die(die.observer(clf),
                        start,
                        die.view_wh(),
                        max_size=10.0,
                        **kwargs)

    def check(self, die, found):
        expected = die.corners()
        for k in ("ll", "lr", "ul"):
            err = np.linalg.norm(found[k] - expected[k])
            self.assertLess(err, self.TOL,
                            "%s: %s vs %s" % (k, found[k], expected[k]))

    def test_starts(self):
        for fx, fy in STARTS:
            with self.subTest(start=(fx, fy)):
                self.check(self.die, self.find(self.die,
                                               self.die.start(fx, fy)))

    def test_rotated(self):
        die = RealDie(rotation=3.0)
        for fx, fy in ((0.26, 0.86), (0.5, 0.5)):
            with self.subTest(start=(fx, fy)):
                found = self.find(die, die.start(fx, fy))
                self.check(die, found)
                self.assertAlmostEqual(die_finder.die_summary(found)["rotation"],
                                       3.0,
                                       delta=0.5)

    def test_steps(self):
        for step in (0.4, 0.75):
            with self.subTest(step=step):
                self.check(
                    self.die,
                    self.find(self.die,
                              self.die.start(0.26, 0.86),
                              step_frac=step))

    def test_never_wrong(self):
        """
        Other substrate tilings: failing is acceptable, a wrong die is not
        """
        for seed in (2, 3):
            die = RealDie(seed=seed, rotation=3.0 * (seed - 2))
            for fx, fy in STARTS:
                with self.subTest(seed=seed, start=(fx, fy)):
                    try:
                        found = self.find(die, die.start(fx, fy))
                    except DieFindError:
                        continue
                    self.check(die, found)

    def test_corner_at_frame_corner(self):
        """
        Corner jammed into the frame corner: the training patch is die
        Must fail rather than return a wrong die
        """
        try:
            found = self.find(self.die, self.die.start(0.03, 0.97))
        except DieFindError:
            return
        self.check(self.die, found)

    def test_start_mask_solid(self):
        """
        Bumps and circuit grid are die: no holes for edges / corners to latch onto
        """
        die = self.die
        start = die.start(0.26, 0.86)
        obs = Observation(die.render(start), start, die.mm_per_px)
        ll = obs.view.stage_to_px(die.ll) / obs.bim.px_per_block
        c0, r0 = int(math.ceil(ll[0])) + 1, int(ll[1]) - 1
        self.assertGreater(obs.mask[:r0, c0:].mean(), 0.97)
        self.assertLess(obs.mask[r0 + 3:, :].mean(), 0.03)


class TestCornerVerification(unittest.TestCase):
    """
    Masks reproducing the false corners the die vs background classifier found
    """
    def test_clean_corner(self):
        mask = np.zeros((40, 60), dtype=bool)
        mask[:25, 15:] = True
        np.testing.assert_allclose(find_corner(mask, "ll"), (15, 25))

    def test_bump_hole_at_border(self):
        """
        Die along the bottom edge view, bump cut by the top of the frame:
        its left side is a straight "right edge" with die beyond it
        """
        mask = np.zeros((40, 60), dtype=bool)
        mask[:25, :] = True
        mask[:12, 30:42] = False
        self.assertIsNone(find_corner(mask, "lr"))

    def test_grid_region(self):
        """
        Walking up the left edge, circuit grid classified background:
        its bottom boundary looks like a "top edge"
        """
        mask = np.zeros((40, 60), dtype=bool)
        mask[:, 20:] = True
        mask[:22, 34:] = False
        self.assertIsNone(find_corner(mask, "ul"))

    def test_edge_debris_notch(self):
        """
        Walking up the left edge, debris on the edge classified substrate:
        a notch into the die whose bottom looks like a short "top edge"
        """
        mask = np.zeros((48, 64), dtype=bool)
        mask[:, 32:] = True
        mask[2:24, 32:43] = False
        self.assertIsNone(find_corner(mask, "ul"))

    def test_corner_at_frame_edge(self):
        """
        Outer regions not in the frame: unverifiable
        """
        mask = np.zeros((40, 60), dtype=bool)
        mask[:39, 1:] = True
        p = np.array((1.0, 39.0))
        lines = ((p, np.array((1.0, 0.0))), (p, np.array((0.0, -1.0))))
        self.assertIsNone(verify_corner(mask, "ll", p, lines))

    def test_clean_mask_border_notch(self):
        """
        Bump cut by the frame is filled, substrate along an edge is not
        """
        mask = np.zeros((40, 60), dtype=bool)
        mask[:25, :] = True
        mask[:6, 20:30] = False
        out = clean_mask(mask)
        self.assertTrue(out[:25, :].all())
        self.assertFalse(out[25:, :].any())

    def test_trimmed_fit(self):
        """
        Substrate model trained on a patch half covered by die
        """
        rng = np.random.default_rng(0)
        substrate = rng.normal(0.0, 1.0, (200, 6))
        die = rng.normal(8.0, 1.0, (200, 6))
        clf = trimmed_fit(np.concatenate((substrate[:100], die[:60])), die)
        self.assertLess((clf.d2(substrate[100:]) > clf.threshold).mean(), 0.1)
        self.assertGreater((clf.d2(die[60:]) > clf.threshold).mean(), 0.9)


if __name__ == "__main__":
    unittest.main()
