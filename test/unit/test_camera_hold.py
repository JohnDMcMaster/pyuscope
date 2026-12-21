#!/usr/bin/env -S uv run
"""
Temporary camera resolution (uscope/imager/camera_hold.py)
"""

import threading
import time
import types
import unittest
from unittest import mock

import numpy as np
from PIL import Image

from uscope.imager import camera_hold as camera_hold_mod
from uscope.imager.camera_hold import CameraHold, binned_resolutions, camera_hold

# lip-vm2 HY-800B: 16:9 modes are binned, 4:3 modes and 2560x1440 are sensor crops
LIP_VM2 = [(3840, 2160), (2592, 1944), (2560, 1440), (1920, 1080),
           (1280, 960), (1280, 720), (640, 480), (640, 360), (320, 240)]


class FakeSelector:
    def __init__(self, session, resolutions, wh):
        self.session = session
        self.resolutions = [{
            "width": w,
            "height": h,
            "esize": None
        } for w, h in resolutions]
        self.default = wh
        # None: the default
        self.override = None

    def can_select(self):
        return True

    def selected_wh(self):
        return self.override or self.default


class FakeCameraSession:
    """
    Session with a selectable resolution and timestamped frames
    period(wh): seconds between frames at wh
    luma(i): brightness of the i-th frame since the last switch
    luma_before: brightness before the first switch
    """
    def __init__(self,
                 resolutions=LIP_VM2,
                 wh=(3840, 2160),
                 cropped=(2880, 2160),
                 period=lambda wh: 1 / 60,
                 luma=lambda i: 100,
                 luma_before=100):
        self.selector = FakeSelector(self, resolutions, wh)
        self.full_cropped = cropped
        self.period = period
        self.luma = luma
        self.luma_before = luma_before
        # (wh, persist, allow_busy) per set_camera_resolution()
        self.sets = []
        # Seconds set_camera_resolution() takes
        self.switch_time = 0.0
        self.fail = None
        self.frames_since_switch = 0
        self.t_last = 0.0
        self.usc = types.SimpleNamespace(imager=types.SimpleNamespace(
            cropped_wh=self.cropped_wh))
        self.imager = self

    def resolution_selector(self):
        return self.selector

    def cropped_wh(self):
        w = self.selector.selected_wh()[0]
        return tuple(int(v * w / self.selector.default[0])
                     for v in self.full_cropped)

    def set_camera_resolution(self, wh, persist=True, allow_busy=()):
        self.sets.append((wh, persist, tuple(allow_busy)))
        time.sleep(self.switch_time)
        if self.fail:
            raise self.fail
        self.selector.override = wh
        self.frames_since_switch = 0

    def frame(self):
        """Frames come every period(wh) (timestamps run ahead of the wall clock)"""
        self.t_last = max(time.time(),
                          self.t_last + self.period(self.selector.selected_wh()))
        self.frames_since_switch += 1
        return self.t_last

    def get(self, **_kwargs):
        t = self.frame()
        v = self.luma(self.frames_since_switch -
                      1) if self.sets else self.luma_before
        im = Image.fromarray(np.full((36, 64, 3), v, dtype=np.uint8))
        return types.SimpleNamespace(image=im, t_arrival=t)


def noop_log(_s):
    pass


class TestBinnedResolutions(unittest.TestCase):
    def test_lip_vm2(self):
        self.assertEqual(binned_resolutions(LIP_VM2, (3840, 2160)),
                         [(3840, 2160), (1920, 1080), (1280, 720),
                          (640, 360)])
        self.assertEqual(binned_resolutions(LIP_VM2, (1920, 1080)),
                         [(1920, 1080), (1280, 720), (640, 360)])
        # Sensor crop mode
        self.assertEqual(binned_resolutions(LIP_VM2, (2560, 1440)), [])
        self.assertEqual(binned_resolutions([], (640, 360)), [])


class TestCameraHold(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(camera_hold_mod, "SETTLE_HOLD", 0.05)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_same_hold_per_session(self):
        session = FakeCameraSession()
        self.assertIs(camera_hold(session), camera_hold(session))
        self.assertIsNot(camera_hold(session),
                         camera_hold(FakeCameraSession()))

    def test_no_selector(self):
        session = types.SimpleNamespace(resolution_selector=lambda: None)
        with camera_hold(session) as hold:
            self.assertFalse(hold.switch((640, 360), noop_log))
            self.assertEqual(hold.resolutions(), [])

    def test_cant_select(self):
        session = FakeCameraSession()
        session.selector.can_select = lambda: False
        with camera_hold(session) as hold:
            self.assertFalse(hold.switch((640, 360), noop_log))
        self.assertEqual(session.sets, [])

    def test_switch_restore(self):
        session = FakeCameraSession()
        with camera_hold(session) as hold:
            self.assertTrue(hold.switch((640, 360), noop_log))
            self.assertEqual(hold.current_wh(), (640, 360))
            # The user's resolution
            self.assertEqual(hold.base_wh(), (3840, 2160))
            self.assertEqual(hold.cropped_wh((1920, 1080)), (1440, 1080))
            self.assertEqual(hold.resolutions()[0], (3840, 2160))
            # Already there
            self.assertFalse(hold.switch((640, 360), noop_log))
            self.assertFalse(hold.switch(None, noop_log))
        # Back to the default (no override), not persisted
        self.assertEqual(session.sets, [
            ((640, 360), False, ("autofocus", )),
            (None, False, ("autofocus", )),
        ])
        self.assertEqual(session.selector.selected_wh(), (3840, 2160))

    def test_nested(self):
        """Inner holds leave the camera switched: one switch back at the end"""
        session = FakeCameraSession()
        session.selector.override = (1920, 1080)
        with camera_hold(session) as outer:
            for _corner in range(3):
                with camera_hold(session) as inner:
                    self.assertIs(inner, outer)
                    inner.switch((640, 360), noop_log)
                self.assertEqual(outer.current_wh(), (640, 360))
            self.assertEqual(outer.base_wh(), (1920, 1080))
        self.assertEqual([wh for wh, _p, _a in session.sets],
                         [(640, 360), (1920, 1080)])

    def test_nested_different(self):
        session = FakeCameraSession()
        with camera_hold(session) as outer:
            outer.switch((640, 360), noop_log)
            with camera_hold(session) as inner:
                inner.switch((1920, 1080), noop_log)
            self.assertEqual(outer.current_wh(), (1920, 1080))
        # The user's, not the outer switch's
        self.assertEqual(session.selector.selected_wh(), (3840, 2160))
        self.assertEqual(len(session.sets), 3)

    def test_restore_on_error(self):
        session = FakeCameraSession()
        with self.assertRaises(ZeroDivisionError):
            with camera_hold(session) as hold:
                hold.switch((640, 360), noop_log)
                1 / 0
        self.assertEqual(session.selector.selected_wh(), (3840, 2160))
        self.assertEqual(camera_hold(session).depth, 0)
        self.assertIsNone(camera_hold(session).restore)

    def test_switch_refused(self):
        """Ex: video recording: keep going at the current resolution"""
        session = FakeCameraSession()
        session.fail = RuntimeError("busy")
        logs = []
        with camera_hold(session) as hold:
            self.assertFalse(hold.switch((640, 360), logs.append))
        self.assertTrue(any("keeping camera at 3840x2160" in l for l in logs),
                        logs)
        # Nothing to put back
        self.assertEqual(len(session.sets), 1)

    def test_restore_fails(self):
        session = FakeCameraSession()
        logs = []
        with camera_hold(session) as hold:
            hold.switch((640, 360), logs.append)
            session.fail = RuntimeError("camera gone")
        self.assertTrue(any("failed to restore" in l for l in logs), logs)
        # Next hold starts clean
        session.fail = None
        with camera_hold(session) as hold:
            self.assertEqual(hold.base_wh(), (640, 360))

    def test_user_changed_back(self):
        """Already back at the user's resolution: no switch at the end"""
        session = FakeCameraSession()
        with camera_hold(session) as hold:
            hold.switch((640, 360), noop_log)
            session.selector.override = (3840, 2160)
        self.assertEqual(len(session.sets), 1)

    def test_settle(self):
        """
        Brightness ramps after a switch (auto exposure): wait until it is
        back where it was. Steady steps must be shorter than SETTLE_HOLD
        (HY-800B: 0.2 s)
        """
        ramp = [60, 60, 60, 63, 63, 63, 66, 66, 66, 70]
        session = FakeCameraSession(period=lambda wh: 0.01,
                                    luma=lambda i: ramp[min(i,
                                                            len(ramp) - 1)],
                                    luma_before=70)
        with camera_hold(session) as hold:
            hold.switch((640, 360), noop_log)
            self.assertEqual(session.frames_since_switch, len(ramp) + 1)

    def test_settle_brighter(self):
        """Binned mode brighter for good: settled once steady"""
        ramp = [60, 70, 80, 90]
        session = FakeCameraSession(period=lambda wh: 0.01,
                                    luma=lambda i: ramp[min(i,
                                                            len(ramp) - 1)],
                                    luma_before=60)
        with camera_hold(session) as hold:
            hold.switch((640, 360), noop_log)
            # 0.05 s steady after the ramp
            self.assertGreaterEqual(session.frames_since_switch,
                                    len(ramp) + 4)
            self.assertLess(session.frames_since_switch, len(ramp) + 9)

    def test_settle_timeout(self):
        session = FakeCameraSession(period=lambda wh: 0.01,
                                    luma=lambda i: 50 + 5 * (i % 2),
                                    luma_before=55)
        logs = []
        with mock.patch.object(camera_hold_mod, "SETTLE_MAX", 0.2):
            with camera_hold(session) as hold:
                tstart = time.time()
                hold.switch((640, 360), logs.append)
                self.assertLess(time.time() - tstart, 1.0)
        self.assertTrue(any("still changing" in l for l in logs), logs)

    def test_threads(self):
        """Holds entered from other threads nest too (ex: XY3P + autofocus)"""
        session = FakeCameraSession()
        with camera_hold(session):
            t = threading.Thread(target=lambda: self.inner(session))
            t.start()
            t.join()
            self.assertEqual(camera_hold(session).current_wh(), (640, 360))
        self.assertEqual(session.selector.selected_wh(), (3840, 2160))

    def inner(self, session):
        with camera_hold(session) as hold:
            hold.switch((640, 360), noop_log)


if __name__ == "__main__":
    unittest.main()
