#!/usr/bin/env -S uv run
"""
Autofocus (uscope/imager/autofocus.py) against a simulated focus curve
"""

import io
import types
import unittest
from unittest import mock

import cv2
import numpy as np
from PIL import Image

from uscope.imager import autofocus
from uscope.imager.autofocus import Autofocus, AutofocusError, best_run, choose_best_image
from uscope.microscope import MicroscopeStop


class FakeMicroscope:
    def __init__(self, zmin=None, zmax=None):
        self.events = []
        if zmin is not None or zmax is not None:
            mins = {} if zmin is None else {"z": zmin}
            maxs = {} if zmax is None else {"z": zmax}
            self.motion = types.SimpleNamespace(
                get_soft_limits=lambda: {
                    "mins": mins,
                    "maxs": maxs
                })

    def stop_register_event(self, event):
        self.events.append(event)

    def stop_unregister(self, event):
        self.events.remove(event)

    def stop(self):
        for event in self.events:
            event.set()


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
        self.history = []

    def move_absolute(self, pos, block=True):
        self.z = pos["z"]
        self.moves += 1
        self.history.append(self.z)

    def pos(self):
        return {"z": self.z}

    def get(self):
        sigma = abs(self.z - self.focus_z) / self.mm_per_sigma
        im = self.sharp
        if sigma > 0.1:
            im = cv2.GaussianBlur(im, (0, 0), sigma)
        return types.SimpleNamespace(image=Image.fromarray(im))


def make_af(sim, microscope=None):
    kinematics = types.SimpleNamespace(wait_autofocus=lambda: None)
    af = Autofocus(microscope or FakeMicroscope(),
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


def scored(passes):
    """
    Replace image scoring: pass i scores its samples with passes[i]
    passes[i] is a list of scores or a function of z
    Images are still captured so moves happen as usual
    """
    calls = iter(passes)

    def score_images(images_iter, log=None, verbose=False):
        samples = list(images_iter)
        this = next(calls)
        if callable(this):
            return [(z, this(z)) for z, _im in samples]
        return [(z, s) for (z, _im), s in zip(samples, this)]

    return mock.patch.object(autofocus, "score_images", score_images)


# Coarse step: 3 * 0.006
COARSE = 0.018


class TestAutofocusFailures(unittest.TestCase):
    def test_best_run(self):
        self.assertEqual(best_run([1, 3, 3, 2]), (1, 2))
        self.assertEqual(best_run([3, 3, 1]), (0, 1))
        with self.assertRaises(AutofocusError):
            best_run([2, 2, 2])
        with self.assertRaises(AutofocusError):
            best_run([3, 1, 3])

    def test_choose_best_image_ties(self):
        """
        Non strict (StackerDrift): ties no longer overwrite earlier samples
        """
        im = Image.new("RGB", (30, 30))
        with scored([[1, 4, 4, 4, 2]]):
            self.assertEqual(
                choose_best_image([(z, im) for z in range(5)]), (2, 2))
        with scored([[5, 5, 5]]):
            self.assertEqual(
                choose_best_image([(z, im) for z in range(3)]), (1, 1))
        with scored([[5, 5, 5]]), self.assertRaises(AutofocusError):
            choose_best_image([(z, im) for z in range(3)], strict=True)

    def test_saturated_fails_and_returns(self):
        """
        Real scoring: saturated frames have no texture => flat
        No extension, back to the start
        """
        sim = FocusSim(z=-27.40, focus_z=-27.38)
        sim.sharp[:] = 255
        with self.assertRaises(AutofocusError):
            make_af(sim).coarse({})
        self.assertEqual(sim.moves, 7 + 1)
        self.assertEqual(sim.z, -27.40)

    def test_separated_peaks_fail(self):
        sim = FocusSim(z=-27.40, focus_z=-27.38)
        with scored([[5, 1, 1, 1, 1, 1, 5]]), \
                self.assertRaises(AutofocusError):
            make_af(sim).coarse({})
        self.assertEqual(sim.moves, 7 + 1)
        self.assertEqual(sim.z, -27.40)

    def test_tied_peak(self):
        """
        Adjacent tied maxima: no extension, lower index of the pair
        """
        sim = FocusSim(z=-27.40, focus_z=-27.38)
        with scored([[1, 2, 4, 4, 2, 1, 0], [0, 1, 2, 3, 2, 1, 0]]):
            make_af(sim).coarse({})
        self.assertEqual(sim.moves, 7 + 7 + 1)
        # Index 2 is start + 1 coarse step
        self.assertAlmostEqual(sim.z, -27.40 + COARSE)

    def test_tied_edge_extends(self):
        sim = FocusSim(z=-27.40, focus_z=-27.38)
        peak = [0, 1, 2, 3, 2, 1, 0]
        with scored([[5, 5, 4, 3, 2, 1, 0], peak, peak]):
            make_af(sim).coarse({})
        # Coarse + extension + fine + final move
        self.assertEqual(sim.moves, 7 + 7 + 7 + 1)

    def test_no_reverse_extension(self):
        """
        An extension peaking back toward the first sweep is not extended
        """
        sim = FocusSim(z=-27.40, focus_z=-27.38)
        with scored([[3, 2, 1, 0, 0, 0, 0], [0, 0, 0, 0, 1, 2, 3],
                     [0, 1, 2, 3, 2, 1, 0]]):
            make_af(sim).coarse({}, max_extend=2)
        self.assertEqual(sim.moves, 7 + 7 + 7 + 1)

    def test_flat_after_stop_no_travel(self):
        """
        STOP during a flat sweep: MicroscopeStop, no return move
        """
        sim = FocusSim(z=-27.40, focus_z=-27.38)
        microscope = FakeMicroscope()

        def flat(z):
            microscope.stop()
            return 1

        # Scoring runs after the last capture: STOP lands after the sweep
        with scored([flat]), self.assertRaises(MicroscopeStop):
            make_af(sim, microscope).coarse({})
        self.assertEqual(sim.moves, 7)
        self.assertNotEqual(sim.z, -27.40)

    def test_stop_mid_sweep(self):
        sim = FocusSim(z=-27.40, focus_z=-27.38)
        microscope = FakeMicroscope()
        move = sim.move_absolute

        def move_absolute(pos, block=True):
            move(pos, block=block)
            if sim.moves == 3:
                microscope.stop()

        sim.move_absolute = move_absolute
        with self.assertRaises(MicroscopeStop):
            make_af(sim, microscope).coarse({})
        self.assertEqual(sim.moves, 3)

    def test_z_limit_precheck(self):
        """
        Sweep would exceed the limit: fail before any move
        """
        sim = FocusSim(z=-27.40, focus_z=-27.38)
        microscope = FakeMicroscope(zmax=-27.40 + 2 * COARSE)
        with self.assertRaises(AutofocusError):
            make_af(sim, microscope).coarse({})
        self.assertEqual(sim.moves, 0)

    def test_z_limit_extension(self):
        """
        Extension would exceed the limit: fail, return to start
        """
        sim = FocusSim(z=-27.40, focus_z=-27.30)
        microscope = FakeMicroscope(zmin=-28, zmax=-27.40 + 4 * COARSE)
        with self.assertRaises(AutofocusError):
            make_af(sim, microscope).coarse({})
        self.assertEqual(sim.moves, 7 + 1)
        self.assertEqual(sim.z, -27.40)
        self.assertTrue(max(sim.history) <= -27.40 + 4 * COARSE)


class TestImageProcessingThread(unittest.TestCase):
    """
    AutofocusError through the image processing thread
    (uscope/imagep/thread.py): an expected outcome, not a thread crash
    """
    def make_thread(self):
        from uscope.imagep import thread as imagep_thread
        microscope = types.SimpleNamespace(
            bc=types.SimpleNamespace(stress_test=lambda: False),
            motion_thread=types.SimpleNamespace(move_absolute=None, pos=None),
            imager=None,
            kinematics=None)
        with mock.patch.object(imagep_thread, "CSImageProcessor"):
            thread = imagep_thread.SimpleImageProcessingThreadBase(microscope)
        self.logs = []
        thread.log = self.logs.append
        thread.start()
        self.addCleanup(thread.shutdown, timeout=5.0)
        return imagep_thread, thread

    def test_autofocus_error_raised(self):
        imagep_thread, thread = self.make_thread()
        with mock.patch.object(imagep_thread, "Autofocus") as af, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            af.return_value.coarse.side_effect = AutofocusError("no peak")
            with self.assertRaises(AutofocusError):
                thread.auto_focus({"na": 0.42}, block=True)
        af.return_value.coarse.assert_called_once_with({"na": 0.42})
        self.assertFalse(thread.autofocus_running)
        self.assertTrue(any("no peak" in l for l in self.logs), self.logs)
        for text in self.logs + [out.getvalue()]:
            self.assertNotIn("crashed", text)
        # Thread still serves requests
        with mock.patch.object(imagep_thread, "Autofocus"):
            thread.auto_focus({}, block=True)

    def test_autofocus_stop_raised(self):
        imagep_thread, thread = self.make_thread()
        with mock.patch.object(imagep_thread, "Autofocus") as af:
            af.return_value.coarse.side_effect = MicroscopeStop()
            with self.assertRaises(MicroscopeStop):
                thread.auto_focus({}, block=True)
        self.assertFalse(thread.autofocus_running)


if __name__ == "__main__":
    unittest.main()
