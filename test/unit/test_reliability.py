#!/usr/bin/env -S uv run
"""
Regression tests for motion / planner reliability fixes

No hardware is required or touched: uses the "mock" and "mock-grbl"
configurations which emulate the motion controller in software
"""

import os
import shutil
import tempfile

# Keep test data out of the working tree / real data dir
# Must be set before uscope.config is imported
_TMP_ROOT = tempfile.mkdtemp(prefix="pyuscope-test-")
os.environ["PYUSCOPE_DATA_DIR"] = os.path.join(_TMP_ROOT, "data")
# Never pick up a real controller / microscope
os.environ["PYUSCOPE_MICROSCOPE"] = "mock-grbl"

import glob
import json
import threading
import time
import types
import unittest
from unittest import mock

import serial

from uscope.config import USCMotion
from uscope.imager.autofocus import Autofocus, AutofocusError
from uscope.imager.image_sequence import CapturedImage
from uscope.imager.imager import MockImager
from uscope.joystick import Joystick
from uscope.microscope import Microscope, MicroscopeStop
from uscope.motion.grbl import (GRBL, GRBLSer, GrblAlarm, GrblError, GrblStats,
                                Timeout, LimitSwitchActive, settings_rates,
                                settings_commands, check_rc_commands)
from uscope.motion.hal import (AxisExceeded, MotionAlarm, MotionCritical,
                               MotionHeld, trapezoid_time)
from uscope.motion.thread import SimpleMotionThread
from uscope.threads import CommandThreadDead
from uscope.planner.planner_util import microscope_to_planner_config, get_objective, get_planner
from uscope.planner.plugins import PlannerStacker, PointGenerator3P


def quiet_log(msg="", *args, **kwargs):
    pass


class TestCommon(unittest.TestCase):

    def setUp(self):
        self.verbose = int(os.getenv("TEST_VERBOSE", "0"))
        self.log = print if self.verbose else quiet_log
        self.out_dir = tempfile.mkdtemp(prefix="pyuscope-out-", dir=_TMP_ROOT)

    def tearDown(self):
        shutil.rmtree(self.out_dir, ignore_errors=True)

    def make_microscope(self, name="mock", **kwargs):
        microscope = Microscope(name=name, log=self.log, **kwargs)
        self.addCleanup(self.close_microscope, microscope)
        return microscope

    def close_microscope(self, microscope):
        if microscope.motion:
            microscope.motion.close()

    def configure_mock(self, microscope, **options):
        """Reconfigure a mock HAL with explicit modifier options"""
        microscope.motion.configure(options)
        return microscope.motion


class MotionHALTestCase(TestCommon):

    def test_backlash_recursing_reset(self):
        """A failed compensation move must not disable compensation"""
        microscope = self.make_microscope()
        motion = self.configure_mock(microscope,
                                     backlash={
                                         "x": 0.1,
                                         "y": 0.1,
                                         "z": 0.1
                                     },
                                     backlash_compensation={"x": +1},
                                     soft_limits={"x": (0.0, 10.0)})
        backlash = motion.modifiers["backlash"]
        motion.move_absolute({"x": 5.0})
        # Coming from above: compensation move to -0.05 violates the limit
        with self.assertRaises(AxisExceeded):
            motion.move_absolute({"x": 0.05})
        self.assertFalse(backlash.recursing)
        # Still compensating: next move from above overshoots then returns
        moves = []
        orig = motion._move_absolute
        motion._move_absolute = lambda pos: (moves.append(dict(pos)), orig(pos)
                                             )
        motion.move_absolute({"x": 2.0})
        self.assertEqual(len(moves), 2, moves)
        self.assertAlmostEqual(moves[0]["x"], 1.9)
        self.assertAlmostEqual(motion.pos()["x"], 2.0)

    def test_estimate_move_time(self):
        microscope = self.make_microscope()
        # Mock: 100 mm/min = 5 / 3 mm/s, 100 mm/s^2
        motion = self.configure_mock(microscope,
                                     backlash={
                                         "x": 0.1,
                                         "y": 0.1,
                                         "z": 0.1
                                     },
                                     backlash_compensation={
                                         "x": -1,
                                         "y": 0,
                                         "z": 0
                                     })
        v = 100.0 / 60
        a = 100.0
        src = {"x": 5.0, "y": 0.0}
        # With the compensation direction: one leg, slowest axis wins
        self.assertAlmostEqual(
            motion.estimate_move_time(src, {
                "x": 1.0,
                "y": 1.0
            }), trapezoid_time(4.0, v, a))
        # Requested velocity
        self.assertAlmostEqual(
            motion.estimate_move_time(src, {"x": 1.0}, velocity=0.5),
            trapezoid_time(4.0, 0.5, a))
        # Against it: overshoot then come back, both at the requested velocity
        self.assertAlmostEqual(
            motion.estimate_move_time(src, {"x": 9.0}, velocity=0.5),
            trapezoid_time(4.1, 0.5, a) + trapezoid_time(0.1, 0.5, a))
        # Backlash disabled: single leg
        motion = self.configure_mock(microscope)
        self.assertAlmostEqual(motion.estimate_move_time(src, {"x": 9.0}),
                               trapezoid_time(4.0, v, a))
        # Axes are compensated by default: Y overshoots too
        motion = self.configure_mock(microscope,
                                     backlash={
                                         "x": 0.1,
                                         "y": 0.1,
                                         "z": 0.1
                                     },
                                     backlash_compensation={"x": -1})
        self.assertAlmostEqual(
            motion.estimate_move_time(src, {
                "x": 1.0,
                "y": 1.0
            }),
            trapezoid_time(4.0, v, a) + trapezoid_time(0.1, v, a))

    def test_soft_limit_one_sided(self):
        microscope = self.make_microscope()
        motion = self.configure_mock(microscope,
                                     soft_limits={"x": (None, 10.0)})
        limits = motion.get_soft_limits()
        self.assertNotIn("x", limits["mins"])
        self.assertEqual(limits["maxs"]["x"], 10.0)
        motion.move_absolute({"x": -5.0})
        with self.assertRaises(AxisExceeded):
            motion.move_absolute({"x": 20.0})
        self.assertAlmostEqual(motion.pos()["x"], -5.0)

        motion = self.configure_mock(microscope,
                                     soft_limits={"x": (-1.0, None)})
        motion.move_absolute({"x": 100.0})
        # No upper bound; lower bound still enforced
        motion.move_absolute({"x": 0.0})
        with self.assertRaises(AxisExceeded):
            motion.move_absolute({"x": -2.0})

    def test_soft_limit_relative(self):
        """
        Relative moves: checked against the limits at the absolute target
        computed when the move runs. Recovery from out of range is allowed
        """
        microscope = self.make_microscope()
        motion = self.configure_mock(microscope,
                                     soft_limits={"x": (0.0, 10.0)})
        motion.move_absolute({"x": 9.0})
        with self.assertRaises(AxisExceeded):
            motion.move_relative({"x": 2.0})
        self.assertAlmostEqual(motion.pos()["x"], 9.0)
        motion.move_relative({"x": 1.0})
        self.assertAlmostEqual(motion.pos()["x"], 10.0)
        motion.move_relative({"x": -10.0})
        self.assertAlmostEqual(motion.pos()["x"], 0.0)
        with self.assertRaises(AxisExceeded):
            motion.move_relative({"x": -0.5})

        # Out of range (ex: limits changed): toward the range is allowed,
        # further away isn't
        motion = self.configure_mock(microscope,
                                     soft_limits={"x": (2.0, 10.0)})
        self.assertAlmostEqual(motion.pos()["x"], 0.0)
        with self.assertRaises(AxisExceeded):
            motion.move_relative({"x": -0.5})
        with self.assertRaises(AxisExceeded):
            motion.move_absolute({"x": -0.5})
        motion.move_relative({"x": 0.5})
        self.assertAlmostEqual(motion.pos()["x"], 0.5)
        motion.move_absolute({"x": 1.0})
        self.assertAlmostEqual(motion.pos()["x"], 1.0)
        self.assertRaises(ValueError, motion.check_valid_position, {"x": 1.5})

    def test_scalar_abs_munge(self):
        microscope = self.make_microscope()
        motion = self.configure_mock(microscope, scalars={"x": 2.0})
        axes = {"x": 1.0, "y": 1.0}
        motion.munge_axes_user2machine_abs(axes)
        self.assertEqual(axes, {"x": 2.0, "y": 1.0})
        # Absolute jogs go through the same path
        motion.jog_abs({"x": 1.0}, 100)
        motion.jog_cancel()

    def test_mock_status_does_not_drift(self):
        """Status callbacks must not munge the mock's live position"""
        microscope = self.make_microscope()
        motion = self.configure_mock(microscope, scalars={"x": 2.0})
        motion.register_status_cb(lambda status: None)
        for _ in range(3):
            motion.move_absolute({"x": 4.0})
        self.assertAlmostEqual(motion.pos()["x"], 4.0)

    def test_idle(self):
        microscope = self.make_microscope()
        motion = microscope.motion
        self.assertTrue(motion.idle())
        motion.jog_fractioned({"x": 0.5}, period=0.1)
        self.assertFalse(motion.idle())
        motion.jog_cancel()
        self.assertTrue(motion.idle())


class SoftLimitConfigTestCase(unittest.TestCase):

    def soft_limits(self, raw):
        return USCMotion(j={"soft_limits": raw}).soft_limits()

    def test_missing_bound_is_none(self):
        self.assertEqual(self.soft_limits({"xmax": 10.0}), {"x": (None, 10.0)})
        self.assertEqual(self.soft_limits({"xmin": 5.0}), {"x": (5.0, None)})

    def test_zero_is_a_bound(self):
        self.assertEqual(self.soft_limits({
            "xmin": 0.0,
            "xmax": 0,
        }), {"x": (0.0, 0)})
        self.assertEqual(self.soft_limits({"ymin": -3.0}), {"y": (-3.0, None)})

    def test_unconfigured(self):
        self.assertIsNone(USCMotion(j={}).soft_limits())
        self.assertEqual(self.soft_limits({}), {})


class MotionThreadTestCase(TestCommon):

    def make_thread(self, name="mock", start=True):
        microscope = self.make_microscope(name, make_motion=False)
        mt = SimpleMotionThread(microscope)
        microscope.set_motion(mt.motion)
        microscope.configure()
        if start:
            mt.start()
            self.addCleanup(mt.shutdown)
            tstart = time.time()
            while not mt.running.is_set():
                self.assertTrue(time.time() - tstart < 5.0)
                time.sleep(0.01)
        return microscope, mt

    def blocking_move(self, mt, pos):
        """Start a block=True move in another thread, return its result"""
        result = {}

        def run():
            try:
                result["ret"] = mt.move_absolute(pos, block=True)
            except BaseException as e:
                result["exception"] = e

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread, result

    def test_queued_relative_moves(self):
        """
        A queued relative move is relative to where the stage is when it
        runs (after the moves queued before it), not when it was requested.
        Its soft limit error goes to its own caller only
        """
        microscope, mt = self.make_thread()
        microscope.motion.configure({"soft_limits": {"x": (0.0, 10.0)}})
        mt.move_absolute({"x": 1.0}, block=True)
        errors = []
        mt.move_absolute({"x": 5.0})
        mt.move_relative({"x": 1.0})
        mt.move_relative({"x": 10.0},
                         callback=lambda c, a, ret: errors.append(ret))
        mt.move_relative({"x": 1.0}, block=True)
        self.assertAlmostEqual(mt.pos()["x"], 7.0)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], AxisExceeded)
        with self.assertRaises(AxisExceeded):
            mt.move_relative({"x": 5.0}, block=True)
        self.assertAlmostEqual(mt.pos()["x"], 7.0)

    def test_queue_clear_wakes_callers(self):
        _microscope, mt = self.make_thread(start=False)
        got = []
        mt.command("pos", callback=lambda c, a, ret: got.append(ret))
        thread, result = self.blocking_move(mt, {"x": 1.0})
        tstart = time.time()
        while mt.qsize() < 2:
            self.assertTrue(time.time() - tstart < 5.0)
            time.sleep(0.01)
        mt.queue_clear()
        thread.join(5.0)
        self.assertFalse(thread.is_alive(), "blocked caller never woke")
        self.assertIsInstance(result.get("exception"), MicroscopeStop)
        self.assertEqual(len(got), 1)
        self.assertIsInstance(got[0], MicroscopeStop)

    def test_stop_wakes_queued_move(self):
        microscope, mt = self.make_thread()
        # Keep the thread busy (ex: long move) so the next move stays queued
        busy = threading.Event()
        release = threading.Event()

        def slow_home():
            busy.set()
            release.wait(5.0)

        mt.motion.home = slow_home
        mt.home()
        self.assertTrue(busy.wait(5.0))
        thread, result = self.blocking_move(mt, {"x": 1.0})
        tstart = time.time()
        while mt.qsize() < 1:
            self.assertTrue(time.time() - tstart < 5.0)
            time.sleep(0.01)
        # Same path as the GUI STOP button
        microscope.stop_register(mt, mt.stop_now)
        microscope.stop()
        release.set()
        thread.join(5.0)
        self.assertFalse(thread.is_alive(), "blocked caller never woke")
        self.assertIsInstance(result.get("exception"), MicroscopeStop)
        # Thread still usable afterwards
        mt.move_absolute({"x": 2.0}, block=True)
        self.assertAlmostEqual(mt.pos()["x"], 2.0)

    def test_stop_now_interrupts(self):
        _microscope, mt = self.make_thread()
        with mock.patch.object(mt.motion, "async_stop") as async_stop:
            mt.stop_now()
        async_stop.assert_called_once_with()
        mt.wait_idle(timeout=5.0)

    def test_stop_fault(self):
        for action in ("stop", "estop"):
            for failure in (Timeout("timeout"),
                            serial.SerialException("gone")):
                with self.subTest(action=action, failure=failure):
                    _, mt = self.make_thread(start=False)
                    stop = mock.patch.object(mt.motion,
                                             "_stop",
                                             side_effect=failure)
                    stop.start()
                    self.addCleanup(stop.stop)
                    got = []
                    mt.command("pos", callback=lambda c, a, r: got.append(r))
                    getattr(mt, action)()
                    mt.start()
                    mt.join(5)
                    self.assertFalse(mt.is_alive())
                    self.assertIsNone(mt.motion)
                    self.assertFalse(mt.running.is_set())
                    self.assertEqual(got, [mt.dead])
                    self.assertIn(action, str(mt.dead))
                    self.assertIn(str(failure), mt.diagnostics()["dead"])
                    with self.assertRaises(CommandThreadDead):
                        mt.move_absolute({"x": 1}, block=True)

    def stop_fault(self, mt, failure):
        """Make the motion thread's next stop fail with failure"""
        p = mock.patch.object(mt.motion, "_stop", side_effect=failure)
        p.start()
        self.addCleanup(p.stop)

    def test_stop_now_fault(self):
        """STOP button path: async interrupt, then the stop itself fails"""
        for failure in (Timeout("timeout"), serial.SerialException("gone")):
            with self.subTest(failure=failure):
                _, mt = self.make_thread(start=False)
                self.stop_fault(mt, failure)
                got = []
                mt.command("pos", callback=lambda c, a, r: got.append(r))
                with mock.patch.object(mt.motion, "async_stop") as async_stop:
                    mt.stop_now()
                async_stop.assert_called_once_with()
                mt.start()
                mt.join(5)
                self.assertFalse(mt.is_alive())
                self.assertIsNone(mt.motion)
                self.assertFalse(mt.running.is_set())
                self.assertEqual(got, [mt.dead])
                self.assertIn("stop failed", str(mt.dead))
                self.assertIn(str(failure), mt.diagnostics()["dead"])
                with self.assertRaises(CommandThreadDead):
                    mt.move_absolute({"x": 1}, block=True)

    def test_stop_now_fault_during_move(self):
        """
        STOP interrupts a running move, then the stop fails
        Interrupted move: MicroscopeStop. Queued commands: the fault
        """
        for failure in (Timeout("timeout"), serial.SerialException("gone")):
            with self.subTest(failure=failure):
                _, mt = self.make_thread(start=False)
                hal = mt.motion
                self.stop_fault(mt, failure)
                moving = threading.Event()
                halted = threading.Event()

                def slow_move(pos):
                    moving.set()
                    halted.wait(5)

                hal._move_absolute = slow_move
                hal.async_stop = halted.set
                mt.start()
                self.addCleanup(mt.shutdown)
                thread, result = self.blocking_move(mt, {"x": 1.0})
                self.assertTrue(moving.wait(5))
                queued = []
                mt.command("pos", callback=lambda c, a, r: queued.append(r))
                mt.stop_now()
                thread.join(5)
                self.assertFalse(thread.is_alive(),
                                 "blocked caller never woke")
                self.assertIsInstance(result.get("exception"), MicroscopeStop)
                mt.join(5)
                self.assertFalse(mt.is_alive())
                self.assertIsNotNone(mt.dead)
                self.assertEqual(queued, [mt.dead])

    def test_jog_after_stop_fault(self):
        """Jogging after the controller died: dropped, nothing hangs"""
        _, mt = self.make_thread()
        controller = mt.get_jog_controller(0.1)
        controller.update({"x": 0.5})
        # Blocking command: FIFO => everything before it has run
        mt.pos()
        self.assertIsNotNone(mt.motion.jog_estimated_end)
        self.stop_fault(mt, serial.SerialException("gone"))
        mt.stop()
        mt.join(5)
        self.assertIsNotNone(mt.dead)
        self.assertIsNone(mt.motion)
        self.assertFalse(mt.wait_idle(timeout=1.0))
        mt.jog_fractioned({"x": 0.5})
        mt.jog_cancel()
        # Released key: cancel only
        controller.update({})
        self.assertFalse(controller.jogging)
        self.assertEqual(mt.qsize(), 0)

    def test_jog_held_after_stop_fault(self):
        _, mt = self.make_thread()
        controller = mt.get_jog_controller(0.1)
        self.stop_fault(mt, serial.SerialException("gone"))
        mt.stop()
        mt.join(5)
        self.assertIsNone(mt.motion)
        controller.update({"x": 0.5})
        self.assertEqual(mt.qsize(), 0)

    def test_stop_fault_cause_visible(self):
        """
        Argus polls motion_thread.motion: dead must already hold the cause
        when it reads None (see ArgusCommon.poll_misc())
        """
        seen = []

        class Recording(SimpleMotionThread):

            def __setattr__(self, name, value):
                if name == "motion" and value is None and self.__dict__.get(
                        "recording"):
                    seen.append(self.dead)
                super().__setattr__(name, value)

        microscope = self.make_microscope(make_motion=False)
        mt = Recording(microscope)
        mt.recording = True
        microscope.set_motion(mt.motion)
        microscope.configure()
        self.stop_fault(mt, serial.SerialException("gone"))
        mt.stop()
        mt.start()
        mt.join(5)
        self.assertTrue(seen)
        for dead in seen:
            self.assertIs(dead, mt.dead)
        self.assertIn("gone", str(mt.dead))

        from uscope.gui.common import ArgusCommon, ArgusShutdown
        ac = types.SimpleNamespace(motion_thread=mt, vidpip=None)
        with self.assertRaises(ArgusShutdown) as cm:
            ArgusCommon.poll_misc(ac)
        self.assertIn("stop failed: gone", str(cm.exception))

    def test_stop_at_completion(self):
        """
        STOP lands as a move completes: the caller gets the target position
        or MicroscopeStop, never a short position as a normal result
        """
        _, mt = self.make_thread(start=False)
        hal = mt.motion
        move = hal._move_absolute
        pos = hal._pos

        def halted(target):
            # Controller stopped short of the target
            move({"x": 0.4})
            mt.stop_now()

        def arrived(target):
            move(target)
            mt.stop_now()

        def read_then_stop():
            ret = pos()
            mt.stop_now()
            return ret

        mt.start()
        self.addCleanup(mt.shutdown)
        for name, patches in (
            ("halted", {
                "_move_absolute": halted
            }),
            ("arrived", {
                "_move_absolute": arrived
            }),
            ("final pos", {
                "_pos": read_then_stop
            }),
        ):
            with self.subTest(name):
                mt.move_absolute({"x": 0.0}, block=True)
                with mock.patch.multiple(hal, **patches):
                    try:
                        # The position handed to the caller
                        ret = mt.command("move_absolute", {"x": 1.0},
                                         block=True)
                    except MicroscopeStop:
                        ret = None
                if ret is not None:
                    self.assertAlmostEqual(ret["x"], 1.0)
                if name == "halted":
                    self.assertIsNone(ret)
                # STOP fully handled (queue drained) before the next move
                self.assertTrue(mt.wait_idle(timeout=5.0))
                mt.move_absolute({"x": 2.0}, block=True)
                self.assertAlmostEqual(mt.pos()["x"], 2.0)
                self.assertIsNone(mt.dead)

    def test_move_after_stop_seen(self):
        _, mt = self.make_thread(start=False)
        hal = mt.motion
        move = hal._move_absolute
        mt.start()
        self.addCleanup(mt.shutdown)
        results = []
        done = threading.Event()

        def stopped(command, args, ret):
            results.append(ret)
            # Ex: GUI reacting to the stop with a new move
            mt.move_absolute({"x": 2.0},
                             done=done,
                             callback=lambda c, a, r: results.append(r))

        stops = []

        def arrived(target):
            move(target)
            # Only the first move is stopped
            if not stops:
                stops.append(target)
                mt.stop_now()

        with mock.patch.object(hal, "_move_absolute", arrived):
            mt.move_absolute({"x": 1.0}, callback=stopped)
            self.assertTrue(done.wait(5))
        self.assertIsInstance(results[0], MicroscopeStop)
        self.assertNotIsInstance(results[1], BaseException)
        self.assertAlmostEqual(mt.pos()["x"], 2.0)

    def test_persistent_hold(self):
        """
        Operator feed hold that never clears: refused with MotionHeld,
        never resumed (~) or reissued, thread keeps running
        """
        _, mt = self.make_thread("mock-grbl")
        gs = mt.motion.grbl.gs
        mt.move_absolute({"x": 0.5}, block=True)
        gs.state = "Hold:0"
        # Real GRBL rejects $J= unless Idle / Jog; jog cancel can't end a hold
        with mock.patch.object(gs, "j", side_effect=GrblError("error:8")) as j, \
                mock.patch.object(gs, "tilda") as tilda, \
                mock.patch.object(gs, "jog_cancel") as jog_cancel:
            with self.assertRaises(MotionHeld):
                mt.move_absolute({"x": 1.0}, block=True)
            j.assert_called_once()
            mt.jog_cancel()
            self.assertAlmostEqual(mt.pos()["x"], 0.5)
            jog_cancel.assert_called()
            mt.stop_now()
            # Commands queued before the thread handles the STOP are dropped
            for _i in range(2):
                try:
                    mt.pos()
                    break
                except MicroscopeStop:
                    pass
            else:
                self.fail("STOP never handled")
            tilda.assert_not_called()
            self.assertEqual(j.call_count, 1)
        self.assertTrue(mt.is_alive())
        self.assertIsNone(mt.dead)
        self.assertGreaterEqual(mt.diagnostics()["counters"]["held"], 1)
        # Operator resumed
        gs.state = "Idle"
        mt.move_absolute({"x": 1.0}, block=True)
        self.assertAlmostEqual(mt.pos()["x"], 1.0)

    def test_stop_during_dequeue(self):
        _, mt = self.make_thread(start=False)
        waiting = threading.Event()
        release = threading.Event()
        get = mt.queue.get

        def blocked_get(*args, **kwargs):
            if not waiting.is_set():
                waiting.set()
                release.wait(5)
            return get(*args, **kwargs)

        mt.queue.get = blocked_get
        mt.motion.move_absolute = mock.Mock()
        mt.start()
        self.addCleanup(mt.shutdown)
        self.assertTrue(waiting.wait(5))
        mt.stop_now()
        results = []
        done = threading.Event()
        mt.move_absolute({"x": 1},
                         done=done,
                         callback=lambda c, a, r: results.append(r))
        release.set()
        self.assertTrue(done.wait(5))
        self.assertIsInstance(results[0], MicroscopeStop)
        mt.motion.move_absolute.assert_not_called()
        mt.move_absolute({"x": 2}, block=True)
        mt.motion.move_absolute.assert_called_once_with({"x": 2})

    def test_stop_during_backlash(self):
        microscope, mt = self.make_thread(start=False)
        hal = self.configure_mock(microscope,
                                  backlash={
                                      "x": 0.1,
                                      "y": 0.1,
                                      "z": 0.1
                                  },
                                  backlash_compensation={"x": +1})
        hal.move_absolute({"x": 5.0})
        hal._move_absolute = mock.Mock(side_effect=lambda pos: mt.stop_now())
        mt.start()
        self.addCleanup(mt.shutdown)
        with self.assertRaises(MicroscopeStop):
            mt.move_absolute({"x": 2.0}, block=True)
        self.assertEqual(hal._move_absolute.call_count, 1)
        self.assertFalse(hal.modifiers["backlash"].compensated["x"])

    def test_jog_disable_cancels_jog(self):
        """Scan start while jogging must not fail with 'move while jogging'"""
        _microscope, mt = self.make_thread()
        mt.jog_fractioned({"x": 0.5}, period=0.1)
        # Blocking command: FIFO => everything before it has run
        mt.pos()
        self.assertIsNotNone(mt.motion.jog_estimated_end)
        mt.jog_enable(False)
        mt.pos()
        self.assertIsNone(mt.motion.jog_estimated_end)
        mt.move_absolute({"x": 1.0}, block=True)
        mt.jog_enable(True)

    def test_jog_cancel_honored_while_disabled(self):
        _microscope, mt = self.make_thread()
        mt.jog_fractioned({"x": 0.5}, period=0.1)
        # Blocking command: FIFO => everything before it has run
        mt.pos()
        mt._jog_enabled = False
        mt.jog_cancel()
        mt.pos()
        self.assertIsNone(mt.motion.jog_estimated_end)
        # Jogs themselves are still dropped
        mt.jog_fractioned({"x": 0.5}, period=0.1)
        # Blocking command: FIFO => everything before it has run
        mt.pos()
        self.assertIsNone(mt.motion.jog_estimated_end)

    def test_serial_error_is_critical(self):
        _microscope, mt = self.make_thread()
        with mock.patch.object(mt.motion,
                               "_pos",
                               side_effect=serial.SerialException("gone")):
            with self.assertRaises(MotionCritical):
                mt.pos()
        self.assertIsNotNone(mt.dead)

    def test_os_error_is_critical(self):
        _microscope, mt = self.make_thread()
        with mock.patch.object(mt.motion,
                               "_move_absolute",
                               side_effect=OSError(5, "I/O error")):
            with self.assertRaises(MotionCritical):
                mt.move_absolute({"x": 1.0}, block=True)
        self.assertIsNotNone(mt.dead)

    def test_limit_switch_alarm(self):
        """Hitting a limit switch must not kill the motion thread"""
        _microscope, mt = self.make_thread("mock-grbl")
        gs = mt.motion.grbl.gs
        self.assertIsNone(mt.alarm())
        gs.trip_limit("Y")
        # Status polls keep working so the GUI can show the alarm
        mt.pos()
        alarm = mt.alarm()
        self.assertIsNotNone(alarm)
        self.assertEqual(alarm["limit_pins"], "Y")
        self.assertIn("Hard limit", alarm["message"])
        self.assertEqual(alarm["recover"], "Re-home")
        with self.assertRaises(MotionAlarm):
            mt.move_absolute({"x": 1.0}, block=True)
        mt.jog_fractioned({"x": 0.5}, period=0.1)
        mt.jog_cancel()
        mt.pos()
        self.assertGreaterEqual(
            mt.diagnostics()["counters"]["jogs_dropped_alarm"], 1)
        # Switch still pressed => refuse to home
        with self.assertRaises(LimitSwitchActive):
            mt.alarm_recover(block=True)
        self.assertFalse(mt.alarm()["recovering"])
        self.assertIsNone(mt.dead)

        gs.release_limit()
        mt.alarm_recover(block=True)
        self.assertIsNone(mt.alarm())
        mt.move_absolute({"x": 1.0}, block=True)
        self.assertAlmostEqual(mt.pos()["x"], 1.0)

    def test_limit_switch_unlock_without_homing(self):
        _microscope, mt = self.make_thread("mock-grbl")
        gs = mt.motion.grbl.gs
        mt.motion.can_home = lambda: False
        gs.trip_limit("Z")
        mt.pos()
        self.assertEqual(mt.alarm()["recover"], "Unlock")
        gs.release_limit()
        with mock.patch.object(mt.motion, "home") as home:
            mt.alarm_recover(block=True)
        home.assert_not_called()
        self.assertIsNone(mt.alarm())

    def test_proxy_backlash_compensation(self):
        """Stacker direction must see the real HAL's backlash config"""
        _microscope, mt = self.make_thread(start=False)
        mt.motion.configure({
            "backlash": {
                "x": 0.0,
                "y": 0.0,
                "z": 0.01
            },
            "backlash_compensation": {
                "z": +1
            },
        })
        proxy = mt.get_planner_motion()
        self.assertEqual(proxy.backlash_compensation()["z"], 1)
        stacker = types.SimpleNamespace(motion=proxy, axis="z")
        self.assertEqual(PlannerStacker.get_direction(stacker), 1)

        mt.motion.configure({})
        self.assertEqual(proxy.backlash_compensation(), {})
        self.assertEqual(PlannerStacker.get_direction(stacker), -1)


class MicroscopeStopTestCase(TestCommon):

    def test_unregister_during_stop(self):
        microscope = self.make_microscope(make_motion=False)
        called = []

        def stop_a():
            called.append("a")
            # Ex: a planner thread exiting its StopEvent mid stop()
            microscope.stop_unregister("b")

        def stop_b():
            called.append("b")

        microscope.stop_register("a", stop_a)
        microscope.stop_register("b", stop_b)
        microscope.stop()
        self.assertIn("a", called)
        self.assertNotIn("b", microscope.stops)


class PlannerTestCase(TestCommon):

    def setup_planner_microscope(self, name="mock-grbl"):
        microscope = self.make_microscope(name)
        width, height = microscope.usc.imager.final_wh()
        imager = MockImager(width=width, height=height)
        microscope.imager = imager
        microscope.set_imager_ts(imager)
        microscope.set_motion_ts(microscope.motion)
        return microscope

    def make_planner(self, microscope, pconfig):
        out_dir = os.path.join(self.out_dir, "scan")
        planner = get_planner(microscope=microscope,
                              pconfig=pconfig,
                              out_dir=out_dir,
                              dry=False,
                              log=self.log)
        return planner, out_dir

    def contour(self, x1, y1):
        return {"start": {"x": 0.0, "y": 0.0}, "end": {"x": x1, "y": y1}}

    def read_meta(self, out_dir):
        with open(os.path.join(out_dir, "uscan.json")) as f:
            return json.load(f)

    def test_complete_meta(self):
        microscope = self.setup_planner_microscope()
        pconfig = microscope_to_planner_config(microscope,
                                               objectivei=0,
                                               contour=self.contour(0.5, 0.5))
        meta_base = {"microscope": "base"}
        planner, out_dir = self.make_planner(microscope, pconfig)
        planner.meta_base = meta_base
        meta = planner.run()
        self.assertEqual(meta["status"], "complete")
        self.assertEqual(self.read_meta(out_dir)["status"], "complete")
        # Caller's dict not mutated
        self.assertEqual(meta_base, {"microscope": "base"})
        # No temporary files left behind
        self.assertEqual(glob.glob(os.path.join(out_dir, ".tmp_*")), [])

    def test_aborted_meta(self):
        microscope = self.setup_planner_microscope()
        pconfig = microscope_to_planner_config(microscope,
                                               objectivei=0,
                                               contour=self.contour(5.0, 5.0))
        planner, out_dir = self.make_planner(microscope, pconfig)
        n = []

        def progress(state):
            if state["type"] == "image":
                n.append(1)
                if len(n) == 2:
                    microscope.stop()

        planner.register_progress_callback(progress)
        with self.assertRaises(MicroscopeStop):
            planner.run()
        meta = self.read_meta(out_dir)
        self.assertEqual(meta["status"], "aborted")
        self.assertEqual(meta["microscope"]["name"], microscope.name)
        # Tiles saved before the stop are described
        self.assertEqual(len(meta["files"]), meta["image-save"]["saved"])
        self.assertTrue(len(meta["files"]) >= 1)
        for fn in meta["files"]:
            self.assertTrue(os.path.exists(os.path.join(out_dir, fn)))

    def test_failed_save_leaves_no_tile(self):
        microscope = self.setup_planner_microscope()
        pconfig = microscope_to_planner_config(microscope,
                                               objectivei=0,
                                               contour=self.contour(0.5, 0.5))
        planner, out_dir = self.make_planner(microscope, pconfig)

        def bad_save(capim, fn, **kwargs):
            with open(fn, "w") as f:
                f.write("truncated")
            raise IOError("disk full")

        with mock.patch.object(CapturedImage, "save", bad_save):
            with self.assertRaises(IOError):
                planner.run()
        names = os.listdir(out_dir)
        self.assertEqual([n for n in names if n != "uscan.json"], [])
        meta = self.read_meta(out_dir)
        self.assertEqual(meta["status"], "aborted")
        self.assertEqual(meta["image-save"]["saved"], 0)

    def test_xy3p_without_z(self):
        """Corners without z on a z machine scan XY only"""
        microscope = self.setup_planner_microscope()
        microscope.motion.move_absolute({"z": 1.0})
        corners = {
            "ll": {
                "x": 0.0,
                "y": 0.0
            },
            "ul": {
                "x": 0.0,
                "y": 0.5
            },
            "lr": {
                "x": 0.5,
                "y": 0.0
            },
        }
        pconfig = microscope_to_planner_config(microscope,
                                               objectivei=0,
                                               corners=corners)
        planner, _out_dir = self.make_planner(microscope, pconfig)
        meta = planner.run()
        self.assertTrue(meta["image-save"]["saved"] >= 1)
        self.assertAlmostEqual(microscope.motion.pos()["z"], 1.0, places=3)

    def test_xy3p_refocus_deferred(self):
        """Refocus moves / autofocus must not run while building the planner"""
        microscope = self.setup_planner_microscope()
        corners = {
            "ll": {
                "x": 0.0,
                "y": 0.0,
                "z": 0.0
            },
            "ul": {
                "x": 0.0,
                "y": 0.5,
                "z": 0.0
            },
            "lr": {
                "x": 0.5,
                "y": 0.0,
                "z": 0.0
            },
        }
        pconfig = microscope_to_planner_config(microscope,
                                               objectivei=0,
                                               corners=corners)
        pconfig["points-xy3p"]["refocus"] = True
        with mock.patch(
                "uscope.planner.plugins.PointGenerator3P.refocus_corners"
        ) as refocus:
            planner, _out_dir = self.make_planner(microscope, pconfig)
            refocus.assert_not_called()
            planner.run()
            refocus.assert_called_once()

    def refocus_pconfig(self, microscope):
        corners = {
            "ll": {
                "x": 0.0,
                "y": 0.0,
                "z": 0.1
            },
            "ul": {
                "x": 0.0,
                "y": 0.5,
                "z": 0.1
            },
            "lr": {
                "x": 0.5,
                "y": 0.0,
                "z": 0.1
            },
        }
        objective = get_objective(microscope, objectivei=0)
        pconfig = microscope_to_planner_config(microscope,
                                               objective=objective,
                                               corners=corners)
        pconfig["points-xy3p"]["refocus"] = True
        # Refocus reads the autofocus step size from the objective NA
        pconfig["app"] = {"objective": dict(objective, na=0.14)}
        return pconfig

    def test_refocus_failure_keeps_planned_z(self):
        """Corner autofocus finds no peak: scan the planned corner Z"""
        microscope = self.setup_planner_microscope()
        pconfig = self.refocus_pconfig(microscope)

        def no_peak(*args, **kwargs):
            # Even if autofocus left Z elsewhere
            microscope.motion.move_absolute({"z": 0.3})
            raise AutofocusError("no focus peak")

        planner, _out_dir = self.make_planner(microscope, pconfig)
        with mock.patch.object(Autofocus, "coarse",
                               side_effect=no_peak) as coarse:
            meta = planner.run()
        self.assertEqual(coarse.call_count, 3)
        self.assertEqual(meta["status"], "complete")
        corners = planner.pc.j["points-xy3p"]["corners"]
        for corner in corners.values():
            self.assertEqual(corner["z"], 0.1)

    def test_refocus_real_coarse_failure(self):
        """Real Autofocus.coarse() path: objective and kinematics resolved"""
        microscope = self.setup_planner_microscope()
        pconfig = self.refocus_pconfig(microscope)
        planner, _out_dir = self.make_planner(microscope, pconfig)
        with mock.patch.object(
                Autofocus, "_coarse",
                side_effect=AutofocusError("no focus peak")) as coarse:
            meta = planner.run()
        self.assertEqual(coarse.call_count, 3)
        self.assertEqual(coarse.call_args[0][1]["na"], 0.14)
        self.assertEqual(meta["status"], "complete")
        corners = planner.pc.j["points-xy3p"]["corners"]
        for corner in corners.values():
            self.assertEqual(corner["z"], 0.1)


class JoystickTestCase(unittest.TestCase):

    def test_unused_axis_filtered(self):
        """A z binding on an XY machine must not reach the jog controller"""
        js = Joystick.__new__(Joystick)
        motion = mock.Mock()
        motion.only_used_axes = lambda d: dict(
            (k, v) for k, v in d.items() if k in "xy")
        js.microscope = types.SimpleNamespace(motion=motion)
        js.jog_controller = mock.Mock()

        def fake_axis():
            js._jog_add_queue("x", 0.5)
            js._jog_add_queue("z", 0.3)

        js.fake_axis = fake_axis
        js.config = types.SimpleNamespace(
            event_list=[], _function_map={"fake_axis": {
                "args": {}
            }})
        with mock.patch("uscope.joystick.pygame") as pygame:
            pygame.event.get.return_value = []
            js.execute()
        js.jog_controller.update.assert_called_once_with({"x": 0.5})


class FakeSerial:
    """Replays canned controller output"""

    def __init__(self, lines=(), flushed=b""):
        self.lines = [l.encode("ascii") + b"\r\n" for l in lines]
        self.flushed = flushed
        self.timeout = 0.05
        self.tx = []

    def readline(self):
        if self.lines:
            return self.lines.pop(0)
        return b""

    def read(self, n):
        ret, self.flushed = self.flushed, b""
        return ret

    def write(self, b):
        self.tx.append(b)

    def flush(self):
        pass

    def flushInput(self):
        pass

    def flushOutput(self):
        pass


class GrblProtocolTestCase(unittest.TestCase):
    """Controller output seen around a limit switch trip"""

    def make_gs(self, lines=(), flushed=b""):
        gs = GRBLSer.__new__(GRBLSer)
        gs.serial = FakeSerial(lines, flushed)
        gs.stats = GrblStats()
        gs.verbose = False
        gs.check_threads = False
        gs.last_thread = None
        gs.ser_timeout = 0.05
        gs.critical_alarm = False
        return gs

    def test_status_skips_alarm_messages(self):
        gs = self.make_gs([
            "ALARM:1",
            "[MSG:Reset to continue]",
            "<Alarm|MPos:1.000,2.000,3.000|FS:0,0|Pn:Y>",
        ])
        self.assertEqual(gs.question(),
                         "Alarm|MPos:1.000,2.000,3.000|FS:0,0|Pn:Y")
        self.assertTrue(gs.critical_alarm)
        self.assertEqual(gs.stats.snapshot()["alarm_codes"], {1: 1})

    def test_command_check_limits(self):
        gs = self.make_gs(["[MSG:Check Limits]", "ok", "ok"])
        with self.assertRaises(LimitSwitchActive):
            gs.txrx0("G90")
        # Response fully consumed
        gs.txrx0("G90")

    def test_jog_in_alarm(self):
        gs = self.make_gs(["error:9"])
        with self.assertRaises(GrblAlarm):
            gs.j("G91 X1.000 F100")

    def test_unlock_message(self):
        gs = self.make_gs(["[MSG:Caution: Unlocked]", "ok"])
        gs.x()

    def test_homing_keeps_alarm_line(self):
        gs = self.make_gs(["ALARM:9", "ok"])
        self.assertEqual(gs.txrxs("$H", trim_data=False), ["ALARM:9"])

    def test_recover_limit_switch_is_not_critical(self):
        """Regression: limit switch message during recovery killed the GUI"""
        gs = self.make_gs(flushed=b"[MSG:Check Limits]\r\n")
        grbl = GRBL(gs=gs, probe=False)
        with self.assertRaises(LimitSwitchActive):
            grbl.general_recover()

    def test_hold_preserved(self):
        gs = mock.Mock(critical_alarm=False)
        grbl = GRBL(gs=gs, probe=False)
        gs.question.side_effect = [
            "Hold:1|MPos:0,0,0", "Hold:0|MPos:0,0,0", "Hold:0|MPos:0,0,0",
            "Idle|MPos:1,0,0"
        ]
        with mock.patch("uscope.motion.grbl.time.sleep"), mock.patch(
                "uscope.motion.grbl.time.time",
                side_effect=iter(range(0, 10000, 40))):
            grbl.move_absolute({"x": 1}, f=1000)
        gs.j.assert_called_once()
        gs.question.side_effect = None
        gs.question.return_value = "Hold:0|MPos:0,0,0"
        grbl.stop()
        grbl.general_recover()
        gs.tilda.assert_not_called()

    def test_persistent_hold_refuses_move(self):
        gs = mock.Mock(critical_alarm=False)
        grbl = GRBL(gs=gs, probe=False)
        gs.question.return_value = "Hold:0|MPos:0,0,0"
        gs.j.side_effect = GrblError("error:8")
        with self.assertRaises(MotionHeld):
            grbl.move_absolute({"x": 1}, f=1000)
        gs.j.assert_called_once()
        grbl.jog_cancel()
        gs.jog_cancel.assert_called()
        grbl.stop()
        gs.tilda.assert_not_called()
        gs.j.assert_called_once()

    def test_jog_cancel_releases_idle_freeze(self):
        """
        Regression: jog cancel left line commands frozen while reporting Idle
        ($I etc timed out until the next cycle start, even across restarts)
        """
        gs = mock.Mock(critical_alarm=False)
        grbl = GRBL(gs=gs, probe=False)
        gs.question.return_value = "Idle|MPos:0,0,0"
        grbl.jog_cancel()
        gs.tilda.assert_called_once()
        gs.tilda.reset_mock()
        self.assertEqual(grbl.general_recover(), "Idle")
        gs.tilda.assert_called_once()

    def test_stop_during_recovery(self):
        gs = mock.Mock(critical_alarm=False)
        grbl = GRBL(gs=gs, probe=False)
        gs.j.side_effect = Timeout("lost reply")

        def cancel():
            raise MicroscopeStop()

        def recover():
            grbl.cancel_check = cancel
            return "Idle"

        grbl.general_recover = recover
        with self.assertRaises(MicroscopeStop):
            grbl.move_absolute({"x": 1}, f=1000)
        gs.j.assert_called_once()
        gs.tilda.assert_not_called()

    def test_recover_resets_critical_alarm(self):
        gs = self.make_gs(["<Alarm|MPos:0.000,0.000,0.000|FS:0,0>"])
        gs.critical_alarm = True
        grbl = GRBL(gs=gs, probe=False)
        with mock.patch.object(grbl, "reset") as reset:
            grbl.general_recover()
        reset.assert_called_once_with()
        self.assertFalse(gs.critical_alarm)


class GrblDamperTestCase(TestCommon):

    def setUp(self):
        super().setUp()
        self.microscope = self.make_microscope("mock-grbl")
        self.motion = self.microscope.motion
        self.fn = self.motion._nominal_rates_fn()
        self.remove_baseline()
        self.addCleanup(self.remove_baseline)
        # Emulated EEPROM
        self.eeprom = {
            "v": {
                "x": 1000.0,
                "y": 1000.0,
                "z": 600.0
            },
            "a": {
                "x": 30.0,
                "y": 30.0,
                "z": 30.0
            },
        }
        self.writes = []
        grbl = self.motion.grbl
        for name, which in (("axes_max_rate", "v"), ("axes_max_acceleration",
                                                     "a")):
            p = mock.patch.object(grbl,
                                  name,
                                  lambda which=which: dict(self.eeprom[which]))
            p.start()
            self.addCleanup(p.stop)
        for name, which in (("axes_set_max_rate", "v"),
                            ("axes_set_max_acceleration", "a")):
            p = mock.patch.object(
                grbl, name, lambda axes, which=which: self.write(which, axes))
            p.start()
            self.addCleanup(p.stop)

    def remove_baseline(self):
        if os.path.exists(self.fn):
            os.unlink(self.fn)

    def write(self, which, axes):
        for axis, v in axes.items():
            self.writes.append((which, axis, v))
            self.eeprom[which][axis] = round(v, 3)

    def restart(self, options=None):
        """Simulate a new session reading GRBL at configure time"""
        self.motion._load_nominal_rates(options or {})

    def test_no_compounding(self):
        self.restart()
        self.motion.apply_damper(0.5)
        self.assertEqual(self.eeprom["v"], {
            "x": 500.0,
            "y": 500.0,
            "z": 300.0
        })
        self.assertTrue(os.path.exists(self.fn))
        # Next launch: EEPROM already damped
        for _ in range(3):
            self.restart()
            self.writes = []
            self.motion.apply_damper(0.5)
            # Unchanged => no EEPROM writes
            self.assertEqual(self.writes, [])
        self.assertEqual(self.eeprom["v"], {
            "x": 500.0,
            "y": 500.0,
            "z": 300.0
        })
        # Undamped restores the true nominal values
        self.motion.apply_damper(1.0)
        self.assertEqual(self.eeprom["v"], {
            "x": 1000.0,
            "y": 1000.0,
            "z": 600.0
        })
        self.assertEqual(self.eeprom["a"], {"x": 30.0, "y": 30.0, "z": 30.0})

    def test_only_changed_axes_written(self):
        self.restart()
        self.eeprom["v"]["y"] = 500.0
        self.motion.apply_damper(0.5)
        self.assertNotIn(("v", "y", 500.0), self.writes)
        self.assertIn(("v", "x", 500.0), self.writes)

    def test_config_rc_wins(self):
        # EEPROM was left damped by an old session before this fix
        self.eeprom["v"]["x"] = 250.0
        self.restart({"grbl_settings": {"$110": 960.0, "$120": 24.0}})
        self.motion.apply_damper(0.5)
        self.assertEqual(self.eeprom["v"]["x"], 480.0)
        self.assertEqual(self.eeprom["a"]["x"], 12.0)
        with open(self.fn) as f:
            j = json.load(f)
        self.assertEqual(j["max_velocities"]["x"], 960.0)
        self.assertEqual(j["max_velocities"]["y"], 1000.0)

    def test_settings_rates(self):
        vel, acc = settings_rates({
            "$110": 960.0,
            "$111": 480,
            "$112": 1,
            "$122": 6.25,
            "$22": 0
        })
        self.assertEqual(vel, {"x": 960.0, "y": 480.0, "z": 1.0})
        self.assertEqual(acc, {"z": 6.25})

    def test_settings_commands(self):
        self.assertEqual(settings_commands({
            "$100": 500.0,
            "$22": 0
        }), ["$100=500.0", "$22=0"])
        self.assertEqual(settings_commands(None), [])
        with self.assertRaises(ValueError):
            settings_commands({"100": 500.0})
        with self.assertRaises(ValueError):
            settings_commands({"$22": True})
        check_rc_commands(["$X", "G55", "$H"], "rc_pre_home")
        with self.assertRaises(ValueError):
            check_rc_commands(["$X", "$22=0"], "rc_pre_home")


if __name__ == "__main__":
    unittest.main()
