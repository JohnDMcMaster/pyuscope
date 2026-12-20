#!/usr/bin/env -S uv run
"""
Autofocus (uscope/imager/autofocus.py) against a simulated focus curve
"""

import types
import unittest

import cv2
import numpy as np
from PIL import Image

from uscope.imager.autofocus import Autofocus


class FakeMicroscope:
    def stop_register_event(self, event):
        pass

    def stop_unregister(self, event):
        pass


class FocusSim:
    """
    Image blurred in proportion to the distance from focus_z
    """
    def __init__(self, z, focus_z, mm_per_sigma=0.005):
        self.z = z
        self.focus_z = focus_z
        self.mm_per_sigma = mm_per_sigma
        rng = np.random.default_rng(0)
        self.sharp = (rng.random((120, 160, 3)) * 255).astype(np.uint8)
        self.moves = 0

    def move_absolute(self, pos, block=True):
        self.z = pos["z"]
        self.moves += 1

    def pos(self):
        return {"z": self.z}

    def get(self):
        sigma = abs(self.z - self.focus_z) / self.mm_per_sigma
        im = self.sharp
        if sigma > 0.1:
            im = cv2.GaussianBlur(im, (0, 0), sigma)
        return types.SimpleNamespace(image=Image.fromarray(im))


def make_af(sim):
    kinematics = types.SimpleNamespace(wait_autofocus=lambda: None)
    af = Autofocus(FakeMicroscope(),
                   sim.move_absolute,
                   sim.pos,
                   sim,
                   kinematics,
                   log=lambda s: None)
    af.calc_die_normal_step = lambda objective_config: 0.006
    return af


class TestAutofocus(unittest.TestCase):
    def test_in_range(self):
        sim = FocusSim(z=-27.40, focus_z=-27.38)
        make_af(sim).coarse({})
        self.assertAlmostEqual(sim.z, -27.38, delta=0.006)

    def test_extends_past_range(self):
        """
        Coarse + fine passes reach +/- 72 um: focus 100 um away
        """
        sim = FocusSim(z=-27.50, focus_z=-27.40)
        make_af(sim).coarse({})
        self.assertAlmostEqual(sim.z, -27.40, delta=0.006)

    def test_extend_limit(self):
        sim = FocusSim(z=-27.50, focus_z=-27.25, mm_per_sigma=0.02)
        make_af(sim).coarse({}, max_extend=1)
        # One coarse pass + one extension + fine
        self.assertEqual(sim.moves, 7 + 7 + 7 + 1)


if __name__ == "__main__":
    unittest.main()
