#!/usr/bin/env -S uv run
"""
Every scan request completes exactly once (busy, startup failure, skipped,
callback exceptions, STOP) and related worker / script wait behavior
No hardware, no Qt required (Qt / OpenCV parts skip if not installed)
"""

import importlib.util
import os
import shutil
import tempfile

# Keep test data out of the working tree
# Must be set before uscope.config is imported
_TMP_ROOT = tempfile.mkdtemp(prefix="pyuscope-test-scan-completion-")
os.environ["PYUSCOPE_DATA_DIR"] = os.path.join(_TMP_ROOT, "data")

import threading
import types
import unittest
from unittest import mock

from uscope.microscope import Microscope, MicroscopeStop
from uscope import scan_runner as scan_runner_mod
from uscope.scan_runner import ScanRunner, ScanRunnerListener
from uscope.scripting import ScriptJob, ScriptHost
from uscope.threads import CBSync, CommandThreadBase, CommandThreadDead

HAVE_QT = importlib.util.find_spec("PyQt5") is not None
HAVE_CV2 = importlib.util.find_spec("cv2") is not None
TIMEOUT = 10.0


def tearDownModule():
    shutil.rmtree(_TMP_ROOT, ignore_errors=True)


class FakeMotionThread:
    def __init__(self):
        self.idle = threading.Event()
        self.idle.set()
        self.dead = None
        self.jog = []

    def wait_idle(self, timeout=None):
        if self.dead is not None:
            return False
        return self.idle.wait(timeout)

    def jog_enable(self, val):
        self.jog.append(val)


class FakeMicroscope:
    # Real STOP registry
    stop = Microscope.stop
    stop_register = Microscope.stop_register
    stop_register_event = Microscope.stop_register_event
    stop_unregister = Microscope.stop_unregister

    def __init__(self):
        self.motion_thread = FakeMotionThread()
        self.stops = {}
        self.stops_lock = threading.Lock()
        self.logs = []
        self.usc = types.SimpleNamespace(usj={})
        self.bc = types.SimpleNamespace(stress_test=lambda: False)

    def log(self, msg=""):
        self.logs.append(msg)


class FakeImager:
    def __init__(self):
        self.props = {"exposure": 100}
        self.fail_set = False

    def get_properties(self):
        return dict(self.props)

    def set_properties(self, props):
        if self.fail_set:
            raise IOError("camera gone")
        self.props.update(props)


class FakeSession:
    def __init__(self):
        self.microscope = FakeMicroscope()
        self.imager = FakeImager()
        self.imager_properties = types.SimpleNamespace(
            auto_exposure_enabled=lambda: False)


class FakePlanner:
    """pconfig["behavior"]: ok, fail, props (changes imager properties)"""
    def __init__(self, session, pconfig):
        self.session = session
        self.pconfig = pconfig

    def register_progress_callback(self, cb):
        pass

    def is_paused(self):
        return False

    def shutdown_request(self, phase):
        pass

    def shutdown_join(self):
        pass

    def run(self):
        behavior = self.pconfig.get("behavior", "ok")
        if behavior == "fail":
            raise ValueError("planner failed")
        if behavior == "props":
            self.session.imager.props["exposure"] = 999
        return {}


class Listener(ScanRunnerListener):
    def __init__(self, runner):
        self.runner = runner
        self.done = threading.Event()
        self.events = []

    def queue_done(self, results):
        self.events.append(("queue_done", len(results)))
        self.done.set()


class RecordingRunner(ScanRunner):
    """finished: set once the queue thread is completely done, callbacks included"""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.finished = threading.Event()

    def _run_queue(self, *args):
        try:
            super()._run_queue(*args)
        finally:
            self.finished.set()


class ScanRunnerTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=_TMP_ROOT)
        self.session = FakeSession()
        self.runner = RecordingRunner(self.session,
                                      os.path.join(self.tmp, "scans"))
        self.listener = Listener(self.runner)
        self.runner.add_listener(self.listener)
        self.calls = []
        patcher = mock.patch.object(
            scan_runner_mod,
            "get_planner",
            side_effect=lambda pconfig, **_kw: FakePlanner(
                self.session, pconfig))
        patcher.start()
        self.addCleanup(patcher.stop)

    def hconfig(self, name, behavior="ok", callback=None):
        def default_callback(result):
            self.calls.append((name, result["result"],
                               self.runner.is_running()))

        return {
            "pconfig": {
                "behavior": behavior
            },
            "out_dir_config": {
                "user_basename": name
            },
            "callback_done": callback or default_callback,
        }

    def wait_queue(self):
        self.assertTrue(self.runner.finished.wait(TIMEOUT), "queue hung")
        self.assertTrue(self.listener.done.is_set())
        self.assertFalse(self.runner.is_running())

    def test_ok(self):
        self.runner.run([self.hconfig("a"), self.hconfig("b")])
        self.wait_queue()
        # The last callback runs after cleanup: not running anymore
        self.assertEqual(self.calls, [("a", "ok", True), ("b", "ok", False)])
        self.assertEqual(self.session.microscope.motion_thread.jog,
                         [False, True])

    def test_busy_refused(self):
        self.runner.thread = threading.Thread()
        try:
            with self.assertRaises(RuntimeError):
                self.runner.run([self.hconfig("a"), self.hconfig("b")])
        finally:
            self.runner.thread = None
        # Refusal must not clear the existing queue's reservation.
        self.assertEqual(self.calls, [("a", "busy", True),
                                      ("b", "busy", True)])
        self.assertEqual(self.session.microscope.motion_thread.jog, [])

    def test_startup_error(self):
        # Scan directory can't be created: parent is a file
        parent = os.path.join(self.tmp, "file")
        open(parent, "w").close()
        self.runner.scan_dir = os.path.join(parent, "scans")
        with self.assertRaises(OSError):
            self.runner.run([self.hconfig("a"), self.hconfig("b")])
        self.assertEqual(self.calls, [("a", "init_failure", False),
                                      ("b", "init_failure", False)])
        self.assertFalse(self.runner.is_running())
        # Failed before jogging was disabled
        self.assertEqual(self.session.microscope.motion_thread.jog, [])
        # Usable afterwards
        self.runner.scan_dir = os.path.join(self.tmp, "scans")
        self.runner.run([self.hconfig("c")])
        self.wait_queue()
        self.assertEqual(self.calls[-1], ("c", "ok", False))

    def test_temporary_resolution_refused(self):
        # Ex: autofocus didn't put the camera back: don't capture at its mode
        selector = types.SimpleNamespace(temporary=True,
                                         selected_wh=lambda: (1920, 1080),
                                         user_wh=lambda: (3840, 2160))
        self.session.resolution_selector = lambda: selector
        with self.assertRaisesRegex(RuntimeError, "3840x2160"):
            self.runner.run([self.hconfig("a")])
        self.assertEqual(self.calls, [("a", "init_failure", False)])
        selector.temporary = False
        self.runner.run([self.hconfig("b")])
        self.wait_queue()
        self.assertEqual(self.calls[-1], ("b", "ok", False))

    def test_scan_log_unwritable(self):
        with mock.patch.object(scan_runner_mod,
                               "open",
                               side_effect=PermissionError("denied"),
                               create=True):
            self.runner.run([self.hconfig("a"), self.hconfig("b")],
                            abort_on_failure=False)
            self.wait_queue()
        # Hard failure ends the queue: both delivered after cleanup
        self.assertEqual(self.calls, [("a", "init_failure", False),
                                      ("b", "skipped", False)])

    def test_skipped_after_failure(self):
        self.runner.run([
            self.hconfig("a", behavior="fail"),
            self.hconfig("b"),
            self.hconfig("c")
        ])
        self.wait_queue()
        self.assertEqual(self.calls, [("a", "exception", False),
                                      ("b", "skipped", False),
                                      ("c", "skipped", False)])
        self.assertEqual(self.listener.events, [("queue_done", 1)])

    def test_callback_exception_once(self):
        def raising(name):
            def callback(result):
                self.calls.append((name, result["result"]))
                raise ValueError("callback bug")

            return callback

        self.runner.run([
            self.hconfig("a", callback=raising("a")),
            self.hconfig("b", callback=raising("b"))
        ])
        self.wait_queue()
        self.assertEqual(self.calls, [("a", "ok"), ("b", "ok")])

    def test_properties_restored(self):
        self.runner.run([self.hconfig("a", behavior="props")])
        self.wait_queue()
        self.assertEqual(self.session.imager.props["exposure"], 100)

    def test_properties_restore_failure(self):
        self.session.imager.fail_set = True
        self.runner.run([self.hconfig("a", behavior="props"),
                         self.hconfig("b")])
        self.wait_queue()
        self.assertEqual(self.calls, [("a", "ok", True), ("b", "ok", False)])

    def test_stop_while_waiting_for_motion(self):
        motion_thread = self.session.microscope.motion_thread
        motion_thread.idle.clear()
        # Doesn't block the caller (GUI thread) on the move
        self.runner.run([self.hconfig("a"), self.hconfig("b")])
        self.assertTrue(self.runner.is_running())
        self.assertFalse(self.listener.done.is_set())
        # Wait for the StopEvent to be registered, then STOP
        microscope = self.session.microscope
        for _ in range(int(TIMEOUT / 0.01)):
            with microscope.stops_lock:
                if microscope.stops:
                    break
            threading.Event().wait(0.01)
        microscope.stop()
        self.wait_queue()
        self.assertEqual(self.calls, [("a", "stopped", False),
                                      ("b", "stopped", False)])
        scan_runner_mod.get_planner.assert_not_called()
        self.assertEqual(microscope.stops, {})

    def test_shutdown_while_waiting_for_motion(self):
        self.session.microscope.motion_thread.idle.clear()
        self.runner.run([self.hconfig("a")])
        self.runner.shutdown_request(None)
        self.wait_queue()
        self.assertEqual(self.calls, [("a", "stopped", False)])

    def test_waits_for_motion(self):
        motion_thread = self.session.microscope.motion_thread
        motion_thread.idle.clear()
        self.runner.run([self.hconfig("a")])
        self.assertFalse(self.listener.done.wait(0.3))
        scan_runner_mod.get_planner.assert_not_called()
        motion_thread.idle.set()
        self.wait_queue()
        self.assertEqual(self.calls, [("a", "ok", False)])


class EchoThread(CommandThreadBase, threading.Thread):
    def __init__(self, microscope, poll_fail=False):
        threading.Thread.__init__(self, daemon=True)
        CommandThreadBase.__init__(self, microscope)
        self.poll_fail = poll_fail
        self.command_map = {"echo": lambda x: x}

    def loop_poll(self):
        if self.poll_fail:
            raise RuntimeError("worker bug")

    def shutdown_join(self, timeout=3.0):
        self.join(timeout)


class CommandThreadTestCase(unittest.TestCase):
    def test_callback_exception_isolated(self):
        t = EchoThread(FakeMicroscope())
        t.start()
        self.addCleanup(t.shutdown)
        done = threading.Event()

        def callback(command, args, ret):
            raise ValueError("callback bug")

        t.command("echo", 1, callback=callback, done=done)
        self.assertTrue(done.wait(TIMEOUT))
        # Thread survived
        self.assertEqual(t.command("echo", 2, block=True), 2)

    def test_worker_crash_fails_pending(self):
        t = EchoThread(FakeMicroscope(), poll_fail=True)
        got = []
        done = threading.Event()
        t.command("echo",
                  1,
                  callback=lambda c, a, ret: got.append(ret),
                  done=done)
        t.start()
        self.assertTrue(done.wait(TIMEOUT))
        t.join(TIMEOUT)
        self.assertIsInstance(got[0], CommandThreadDead)
        with self.assertRaises(CommandThreadDead):
            t.command("echo", 2, block=True)

    def test_shutdown_fails_later_commands(self):
        t = EchoThread(FakeMicroscope())
        t.start()
        self.assertEqual(t.command("echo", 1, block=True), 1)
        t.shutdown(timeout=TIMEOUT)
        self.assertFalse(t.is_alive())
        with self.assertRaises(CommandThreadDead):
            t.command("echo", 2, block=True)


class CBSyncTestCase(unittest.TestCase):
    def test_first_result_only(self):
        got = []
        cbsync = CBSync(block=True, callback=lambda **kw: got.append(kw))
        cbsync.callback(result={"result": "busy"})
        cbsync.callback(result={"result": "ok"})
        self.assertEqual(cbsync.check_return_kw1(), {"result": "busy"})
        self.assertEqual(got, [{"result": {"result": "busy"}}])

    def test_wait_cancelled(self):
        cbsync = CBSync(block=True)
        checks = []

        def check():
            checks.append(1)
            if len(checks) >= 2:
                raise MicroscopeStop()

        with self.assertRaises(MicroscopeStop):
            cbsync.check_return_kw1(check=check)


class StopSession(FakeSession):
    """run_planner_hconfigs() accepts but never completes the scan"""
    def __init__(self):
        super().__init__()
        self.submitted = threading.Event()

    def run_planner_hconfigs(self, hconfigs):
        self.submitted.set()


class RecordingJob(ScriptJob):
    def __init__(self, session, body):
        super().__init__(session, host=ScriptHost())
        self.body = body
        self.cleanups = []

    def run_job(self):
        self.body(self)

    def cleanup(self):
        self.cleanups.append("cleanup")

    def stop_cleanup(self):
        self.cleanups.append("stop_cleanup")


class ScriptJobTestCase(unittest.TestCase):
    def test_stop_runs_stop_cleanup_only(self):
        def body(job):
            raise MicroscopeStop()

        job = RecordingJob(FakeSession(), body)
        job.run()
        self.assertFalse(job.succeeded())
        self.assertEqual(job.result_message, "Aborted")
        self.assertEqual(job.cleanups, ["stop_cleanup"])

    def test_failure_runs_cleanup(self):
        job = RecordingJob(FakeSession(), lambda job: job.fail("x"))
        job.run()
        self.assertEqual(job.cleanups, ["cleanup"])

    def test_planner_wait_stopped(self):
        session = StopSession()
        job = RecordingJob(
            session, lambda job: job.run_planner_hconfig({"pconfig": {}}))
        job.start()
        self.assertTrue(session.submitted.wait(TIMEOUT))
        session.microscope.stop()
        job.join(TIMEOUT)
        self.assertFalse(job.is_alive(), "script wait not cancelled")
        self.assertEqual(job.result_message, "Aborted")
        self.assertEqual(job.cleanups, ["stop_cleanup"])

    def test_planner_wait_aborted(self):
        session = StopSession()
        job = RecordingJob(
            session, lambda job: job.run_planner_hconfig({"pconfig": {}}))
        job.start()
        self.assertTrue(session.submitted.wait(TIMEOUT))
        job.shutdown()
        job.join(TIMEOUT)
        self.assertFalse(job.is_alive(), "script wait not cancelled")
        self.assertEqual(job.cleanups, ["cleanup"])


class RecordingImagerMixin:
    def record(self, job):
        self.ops = []
        job.imager_set_auto_exposure = lambda v: self.ops.append(
            ("auto", bool(v)))
        job.imager_set_exposure = lambda v: self.ops.append(("exposure", v))
        job.imager_set_disp_properties = lambda v: self.ops.append(
            ("auto_state", dict(v)))
        job.log = lambda s: None


@unittest.skipUnless(HAVE_CV2, "OpenCV not installed")
class DieSetupRestoreTestCase(RecordingImagerMixin, unittest.TestCase):
    def plugin(self):
        from uscope.script.die_setup import Plugin
        plugin = Plugin(session=FakeSession(), host=ScriptHost())
        self.record(plugin)
        return plugin

    def test_stop_restores_auto_exposure(self):
        plugin = self.plugin()
        auto = {"Auto Exposure (SW)": False, "Auto Exposure (HW)": True}
        plugin.exposure_restore = {"auto": auto, "exposure": 50}
        plugin.stop_cleanup()
        # Exposure first: ignored while the camera's auto exposure is on
        expected = [("exposure", 50), ("auto_state", auto)]
        self.assertEqual(self.ops, expected)
        # Once only
        plugin.cleanup()
        self.assertEqual(self.ops, expected)

    def test_stop_restores_manual_exposure(self):
        plugin = self.plugin()
        auto = {"Auto Exposure (SW)": False, "Auto Exposure (HW)": False}
        plugin.exposure_restore = {"auto": auto, "exposure": 50}
        plugin.stop_cleanup()
        self.assertEqual(self.ops, [("exposure", 50), ("auto_state", auto)])

    def test_locked_exposure_kept(self):
        plugin = self.plugin()
        # Set by reset(): nothing temporary to undo (ex: after locking)
        plugin.stop_cleanup()
        plugin.cleanup()
        self.assertEqual(self.ops, [])


@unittest.skipUnless(HAVE_QT and HAVE_CV2, "PyQt5 / OpenCV not installed")
class RingRestoreTestCase(RecordingImagerMixin, unittest.TestCase):
    def test_stop_restores_auto_exposure(self):
        from uscope.gui_plugins.ring_light.tab import RotationJob
        job = RotationJob(FakeSession(),
                          host=ScriptHost(),
                          ring=None,
                          lock=threading.Lock(),
                          settings={},
                          out_dir=self.id())
        self.record(job)
        job._restore_auto_exposure = True
        job.stop_cleanup()
        job.cleanup()
        self.assertEqual(self.ops, [("auto", True)])


@unittest.skipUnless(HAVE_QT, "PyQt5 not installed")
class ScanServiceTestCase(unittest.TestCase):
    def service(self, idle=True, controls_fail=False):
        from uscope.gui.scan_service import ScanService
        session = FakeSession()
        runner = ScanRunner(session, os.path.join(_TMP_ROOT, "svc_scans"))

        def enable_user_controls(val):
            if controls_fail and not val:
                raise RuntimeError("widget bug")

        ac = types.SimpleNamespace(
            scan_runner=runner,
            is_idle=lambda: idle,
            control_scroll=types.SimpleNamespace(
                enable_user_controls=enable_user_controls))
        service = ScanService(ac)
        running = []
        service.runningChanged.connect(running.append)
        return service, running

    def hconfig(self, got):
        return {
            "pconfig": {},
            "callback_done": lambda result: got.append(result["result"]),
        }

    def test_busy_refused(self):
        service, running = self.service(idle=False)
        got = []
        service.run([self.hconfig(got)])
        self.assertEqual(got, ["busy"])
        self.assertEqual(running, [])

    def test_startup_exception(self):
        service, running = self.service(controls_fail=True)
        got = []
        with self.assertRaises(RuntimeError):
            service.run([self.hconfig(got)])
        self.assertEqual(got, ["init_failure"])
        self.assertEqual(running, [True, False])

    def test_runner_busy(self):
        service, running = self.service()
        service.ac.scan_runner.thread = threading.Thread()
        got = []
        with self.assertRaises(RuntimeError):
            service.run([self.hconfig(got)])
        # Completed once, by the runner
        self.assertEqual(got, ["busy"])
        self.assertEqual(running, [True, False])


if __name__ == "__main__":
    unittest.main()
