#!/usr/bin/env -S uv run
"""
Autofocus (uscope/imager/autofocus.py) against a simulated focus curve
"""

import io
import time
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

    def score_images(images_iter, log=None, verbose=False, blur=None):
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


# lip-vm2 3840x2160 (cropped 2880x2160): 5x field of view
X_VIEW_5X = 1.166
CROPPED = (2880, 2160)
BINNED = [(3840, 2160), (1920, 1080), (1280, 720), (640, 360)]


class TestResolutions(unittest.TestCase):
    def test_lip_vm2_5x(self):
        """
        NA 0.14: 1.74 um resolution => 0.87 um pixels. 1920 wide is 0.81 um
        640x360 scores 160 x 120 pixels
        """
        self.assertEqual(
            autofocus.autofocus_resolutions(BINNED, (3840, 2160), CROPPED,
                                            X_VIEW_5X, 0.14),
            ((640, 360), (1920, 1080)))

    def test_magnification(self):
        def pick(mag, na):
            return autofocus.autofocus_resolutions(BINNED, (3840, 2160),
                                                   CROPPED, X_VIEW_5X * 5 / mag,
                                                   na)

        # 0.58 um resolution, 0.20 um pixels at 1920
        self.assertEqual(pick(20, 0.42), ((640, 360), (1920, 1080)))
        # Low NA: 9.8 um resolution, 4.0 um pixels at 1920 (6.1 at 1280)
        self.assertEqual(pick(1, 0.025), ((640, 360), (1920, 1080)))
        # 100x oversamples: 0.12 um pixels even at 640
        self.assertEqual(pick(100, 0.7), ((640, 360), (640, 360)))
        # Needs every pixel
        self.assertEqual(pick(10, 0.9), ((640, 360), (3840, 2160)))
        # Nothing fine enough: full resolution
        self.assertEqual(pick(5, 0.9), ((640, 360), (3840, 2160)))

    def test_user_resolution(self):
        """Never above the user's choice, even if fine wants more"""
        self.assertEqual(
            autofocus.autofocus_resolutions(BINNED[1:], (1920, 1080),
                                            (1440, 1080), X_VIEW_5X, 0.9),
            ((640, 360), (1920, 1080)))

    def test_coarse_min_pixels(self):
        # 320x180 would score 80 x 60 pixels
        modes = [(1280, 720), (640, 360), (320, 180)]
        self.assertEqual(
            autofocus.autofocus_resolutions(modes, (1280, 720), (1280, 720),
                                            1.0, 0.01)[0], (640, 360))
        # Cropped narrower: 640 wide is too few
        self.assertEqual(
            autofocus.autofocus_resolutions(modes, (1280, 720), (500, 720),
                                            1.0, 0.01)[0], (1280, 720))
        # Fine needs the scored pixels too
        self.assertEqual(
            autofocus.autofocus_resolutions(modes, (1280, 720), (500, 720),
                                            1.0, 0.0001),
            ((1280, 720), (1280, 720)))


def frame_time_px(per_mpix, floor=0.0):
    return lambda wh: max(floor, per_mpix * wh[0] * wh[1] / 1e6)


class TestPlan(unittest.TestCase):
    FULL = (3840, 2160)
    HALF = (1920, 1080)
    LOW = (640, 360)

    def plan(self, current, coarse, fine, frame_time, restore=True,
             tswitch=1.0):
        return autofocus.autofocus_plan(current, coarse, fine, self.FULL,
                                        frame_time, tswitch, restore)

    def test_unknown_frame_time(self):
        self.assertEqual(self.plan(self.FULL, self.LOW, self.HALF, None),
                         (self.FULL, self.FULL))

    def test_fast_frames_stay(self):
        """Switching costs more than the frames save"""
        self.assertEqual(
            self.plan(self.FULL, self.LOW, self.HALF,
                      frame_time_px(0.005)), (self.FULL, self.FULL))

    def test_slow_frames_switch(self):
        # 0.2 s / frame at 3840x2160: one mode for both passes (2 switches)
        self.assertEqual(
            self.plan(self.FULL, self.LOW, self.HALF, frame_time_px(0.025)),
            (self.HALF, self.HALF))
        # Very slow: worth a third switch
        self.assertEqual(
            self.plan(self.FULL, self.LOW, self.HALF, frame_time_px(0.1)),
            (self.LOW, self.HALF))

    def test_fine_needs_full(self):
        """Coarse low then back up for fine: the switch back is needed anyway"""
        self.assertEqual(
            self.plan(self.FULL, self.LOW, self.FULL, frame_time_px(0.05)),
            (self.LOW, self.FULL))
        # Saves 7 x 0.2 s: less than 2 switches
        self.assertEqual(
            self.plan(self.FULL, self.LOW, self.FULL, frame_time_px(0.025)),
            (self.FULL, self.FULL))

    def test_nested(self):
        """An outer hold switches back: already low costs nothing"""
        self.assertEqual(
            self.plan(self.HALF,
                      self.LOW,
                      self.HALF,
                      frame_time_px(0.002),
                      restore=False), (self.HALF, self.HALF))
        # First corner: the switch back is paid once for all corners
        self.assertEqual(
            self.plan(self.FULL,
                      self.LOW,
                      self.HALF,
                      frame_time_px(0.012),
                      restore=False), (self.HALF, self.HALF))
        self.assertEqual(
            self.plan(self.FULL,
                      self.LOW,
                      self.HALF,
                      frame_time_px(0.012),
                      restore=True), (self.FULL, self.FULL))


def textured(h=360, w=480, seed=0):
    rng = np.random.default_rng(seed)
    noise = rng.random((h // 6, w // 6, 3)) * 255
    return cv2.resize(noise, (w, h),
                      interpolation=cv2.INTER_NEAREST).astype(np.uint8)


class TestScore(unittest.TestCase):
    def test_scaled_blur(self):
        self.assertEqual([autofocus.scaled_blur(b) for b in (1, 2, 3, 6)],
                         [9, 5, 3, 1])

    def test_brightness(self):
        """Auto exposure changing mid sweep doesn't change the score"""
        im = textured().astype(np.float32)
        a = autofocus.focus_score(Image.fromarray(im.astype(np.uint8)))
        b = autofocus.focus_score(
            Image.fromarray((im * 0.6).astype(np.uint8)))
        self.assertAlmostEqual(a / b, 1.0, delta=0.03)

    def test_binned_peak(self):
        """
        A sweep scored at 1/3 resolution peaks where the full resolution one
        does, with the blur scaled
        """
        sharp = textured(seed=1)

        def sweep(binning, blur):
            images = []
            for z in range(-4, 5):
                sigma = abs(z - 1) * 1.5
                im = cv2.GaussianBlur(sharp, (0, 0), sigma) if sigma else sharp
                if binning > 1:
                    h, w = im.shape[:2]
                    im = cv2.resize(im, (w // binning, h // binning),
                                    interpolation=cv2.INTER_AREA)
                images.append((z, Image.fromarray(im)))
            return choose_best_image(images, blur=blur)[0]

        self.assertEqual(sweep(1, autofocus.BLUR), 1)
        self.assertEqual(sweep(3, autofocus.scaled_blur(3)), 1)


class FakeFrames:
    """Frames with arrival times: stale ones first"""
    def __init__(self, arrivals):
        self.arrivals = list(arrivals)
        self.got = 0

    def get(self):
        t = self.arrivals.pop(0)
        self.got += 1
        return types.SimpleNamespace(image=self.got, t_arrival=time.time() + t)


class TestFrameTiming(unittest.TestCase):
    def test_skips_stale(self):
        frames = FakeFrames([-0.2, -0.1, 0.0, 0.2, 0.3])
        af = make_af(FocusSim(0, 0))
        af.imager = frames
        af.frame_period = 0.05
        # Lag 0.1 s: the frame arriving 0.2 s after settling
        self.assertEqual(af.settled_image(), 4)

    def test_measure(self):
        frames = FakeFrames([0.0, 0.05, 0.1])
        af = make_af(FocusSim(0, 0))
        af.imager = frames
        frames.get_image = None
        with mock.patch.object(autofocus, "focus_score"):
            af.measure_frames()
        self.assertAlmostEqual(af.frame_period, 0.05, delta=0.01)

    def test_untimed(self):
        """Imagers without timestamps: next frame, as before"""
        sim = FocusSim(0, 0)
        af = make_af(sim)
        af.measure_frames()
        self.assertIsNone(af.frame_period)
        self.assertIsNotNone(af.settled_image())


class TimedFocusSim(FocusSim):
    """FocusSim with timestamped frames, slow at high resolution"""
    def __init__(self, session, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.session = session

    def get(self, **_kwargs):
        ret = super().get()
        ret.t_arrival = self.session.frame()
        return ret


class TestAutofocusCamera(unittest.TestCase):
    """Autofocus lowering the camera resolution through a session"""
    OBJECTIVE = {"na": 0.14, "x_view": X_VIEW_5X}

    def setUp(self):
        from test_camera_hold import FakeCameraSession
        from uscope.imager import camera_hold as camera_hold_mod
        patcher = mock.patch.object(camera_hold_mod, "SETTLE_HOLD", 0.02)
        patcher.start()
        self.addCleanup(patcher.stop)
        # 4K at 5 fps, others 60 fps
        self.session = FakeCameraSession(
            period=lambda wh: 0.2 if wh[0] > 1920 else 1 / 60)
        self.sim = TimedFocusSim(self.session, z=-27.40, focus_z=-27.38)
        self.session.imager = self.sim
        self.logs = []

    def make_af(self, session):
        af = make_af(self.sim)
        af.session = session
        af.log = self.logs.append
        return af

    def test_switches_and_restores(self):
        af = self.make_af(self.session)
        blurs = []
        real_score = autofocus.score_images

        def score_images(images, blur=None, **kwargs):
            blurs.append(blur)
            return real_score(images, blur=blur, **kwargs)

        with mock.patch.object(autofocus, "score_images", score_images):
            af.coarse(self.OBJECTIVE)
        self.assertAlmostEqual(self.sim.z, -27.38, delta=0.006)
        self.assertEqual([wh for wh, _p, _a in self.session.sets],
                         [(1920, 1080), None])
        # Half resolution: blur scaled to match
        self.assertEqual(set(blurs), {5})
        self.assertEqual(self.session.selector.selected_wh(), (3840, 2160))

    def test_fast_camera_stays(self):
        self.session.period = lambda wh: 1 / 60
        self.make_af(self.session).coarse(self.OBJECTIVE)
        self.assertEqual(self.session.sets, [])

    def test_no_session(self):
        """Ex: scan refocus: the scan owns the camera"""
        self.make_af(None).coarse(self.OBJECTIVE)
        self.assertEqual(self.session.sets, [])
        self.assertAlmostEqual(self.sim.z, -27.38, delta=0.006)

    def test_no_na(self):
        af = self.make_af(self.session)
        af.coarse({})
        self.assertEqual(self.session.sets, [])

    def test_corners_switch_once(self):
        from uscope.imager.camera_hold import camera_hold
        # Measured by the first switch: later corners don't go lower for coarse
        self.session.switch_time = 0.15
        af = self.make_af(self.session)
        with camera_hold(self.session):
            for z in (-27.40, -27.36, -27.39):
                self.sim.z = z
                af.coarse(self.OBJECTIVE)
                self.assertAlmostEqual(self.sim.z, -27.38, delta=0.006)
            self.assertEqual(self.session.selector.selected_wh(),
                             (1920, 1080))
        self.assertEqual([wh for wh, _p, _a in self.session.sets],
                         [(1920, 1080), None])

    def test_failure_restores(self):
        af = self.make_af(self.session)
        self.sim.get = lambda **_kwargs: types.SimpleNamespace(
            image=Image.new("RGB", (160, 120)),
            t_arrival=self.session.frame())
        with self.assertRaises(AutofocusError):
            af.coarse(self.OBJECTIVE)
        self.assertEqual(self.session.selector.selected_wh(), (3840, 2160))

    def test_score_brightness_switch(self):
        """Binned frames brighter: scores still pick the same peak"""
        af = self.make_af(self.session)
        sim = self.sim
        get = sim.get

        def brighter(**kwargs):
            ret = get(**kwargs)
            if self.session.selector.selected_wh()[0] < 3840:
                a = np.asarray(ret.image).astype(np.float32) * 1.3
                ret.image = Image.fromarray(np.clip(a, 0, 255).astype(np.uint8))
            return ret

        sim.get = brighter
        af.coarse(self.OBJECTIVE)
        self.assertAlmostEqual(sim.z, -27.38, delta=0.006)


if __name__ == "__main__":
    unittest.main()
