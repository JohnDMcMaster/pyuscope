"""
Front end independent scan (planner) runner

Runs a queue of scan hconfigs one after another in a background thread
(see ScriptingPlugin.run_planner_hconfig() for the hconfig format)
Used by Argus (ImagingTaskWidget) and HeadlessSession
"""

from uscope.benchmark import Benchmark
from uscope.microscope import MicroscopeStop
from uscope.planner.planner import PlannerStop
from uscope.planner.planner_util import get_planner
from uscope.scan_util import out_dir_config_to_dir

from io import StringIO
import os
import threading
import time
import traceback


class ScanRunnerListener:
    """
    Override what you need
    Called from the scan thread
    """
    def scan_started(self, hconfig):
        pass

    def scan_progress(self, state):
        """Planner progress callback state (type: begin, image, ...)"""
        pass

    def scan_done(self, hconfig, result):
        pass

    def queue_done(self, results):
        pass


def complete_hconfig(hconfig, result):
    """
    Deliver hconfig["callback_done"](result=...), if any
    Callback exceptions are logged, not raised: they must not stop the queue
    or cause the callback to be called again
    """
    callback = hconfig.get("callback_done")
    if not callback:
        return
    try:
        callback(result=result)
    except Exception:
        print("WARNING: scan callback_done raised")
        traceback.print_exc()


def complete_hconfigs(hconfigs, result):
    """
    Give requests that will never run a terminal result
    result: ex {"result": "busy"}. Each callback gets its own copy
    """
    for hconfig in hconfigs:
        complete_hconfig(hconfig, dict(result))


class ScanRunner:
    def __init__(self, session, scan_dir):
        """
        session: provides microscope, imager, imager_properties
        scan_dir: base directory scans are written into
        """
        self.session = session
        self.microscope = session.microscope
        self.scan_dir = scan_dir
        self.listeners = []
        self.lock = threading.RLock()
        self.thread = None
        self.planner = None
        self.hconfig = None
        self.progress = None
        self.bench = None
        self.log_fd_scan = None
        self.restore_properties = None
        # Shutdown requested: don't start (more) planners
        self._cancel = threading.Event()
        self._stopped = None

    def log(self, msg=""):
        self.microscope.log(msg)

    def add_listener(self, listener):
        self.listeners.append(listener)

    def remove_listener(self, listener):
        self.listeners.remove(listener)

    def _notify(self, method, *args):
        for listener in list(self.listeners):
            try:
                getattr(listener, method)(*args)
            except Exception:
                traceback.print_exc()

    """
    Control
    """

    def is_running(self):
        return self.thread is not None

    def is_paused(self):
        with self.lock:
            return bool(self.planner and self.planner.is_paused())

    def pause(self):
        with self.lock:
            if self.planner:
                self.planner.pause()

    def unpause(self):
        with self.lock:
            if self.planner:
                self.planner.unpause()

    def run(self, hconfigs, dry=False, abort_on_failure=True):
        """
        Queue hconfigs and start running them
        Each hconfig["callback_done"](result=...) is called exactly once:
            when it finishes, is skipped ("skipped": queue aborted / "stopped"),
            or before raising here ("busy", "init_failure")
        abort_on_failure: stop the queue at the first scan that doesn't complete ok
        Doesn't wait for motion: the scan thread waits for the stage to be idle
        """
        hconfigs = list(hconfigs)
        if not hconfigs:
            return
        with self.lock:
            busy = self.thread is not None
            if not busy:
                # Reserve before anything that can fail or block
                self.thread = threading.Thread(target=self._run_queue,
                                               args=(hconfigs, dry,
                                                     abort_on_failure),
                                               name="scan-runner",
                                               daemon=True)
                # Cover the entire queue, including startup and gaps between
                # planners. A later queue gets a fresh event.
                self._stopped = threading.Event()
                self.microscope.stop_register_event(self._stopped)
        if busy:
            complete_hconfigs(hconfigs, {"result": "busy"})
            raise RuntimeError("Planner is already running")
        jog_disabled = False
        try:
            if not dry:
                self.check_capture_resolution()
            if any("lock_exposure" not in hconfig["pconfig"].get("imager", {})
                   for hconfig in hconfigs
                   ) and self.session.imager_properties.auto_exposure_enabled():
                self.log(
                    "WARNING: auto-exposure is enabled. This may result in an unevently exposed panorama"
                )
            with self.lock:
                self.restore_properties = None
                if not dry:
                    self.restore_properties = self.session.imager.get_properties(
                    )
                    if not os.path.exists(self.scan_dir):
                        os.mkdir(self.scan_dir)
                self.microscope.motion_thread.jog_enable(False)
                jog_disabled = True
                self.thread.start()
        except BaseException as e:
            with self.lock:
                self.microscope.stop_unregister(self._stopped)
                self.thread = None
                self.restore_properties = None
            if jog_disabled:
                self.microscope.motion_thread.jog_enable(True)
            self.log(f"WARNING: scan startup failed: {e}")
            complete_hconfigs(hconfigs, {
                "result": "init_failure",
                "exception": e
            })
            raise

    def check_capture_resolution(self):
        """
        Captures must be at the user's resolution, not a temporary setup one
        (ex: autofocus that didn't switch back)
        """
        get = getattr(self.session, "resolution_selector", None)
        selector = get() if get else None
        if selector is None or not getattr(selector, "temporary", False):
            return
        w, h = selector.selected_wh()
        uw, uh = selector.user_wh()
        raise RuntimeError(
            "camera is temporarily at %ux%u, not the selected %ux%u" %
            (w, h, uw, uh))

    def join(self, timeout=None):
        thread = self.thread
        # Not started yet: reserved by run()
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)

    def shutdown_request(self, phase):
        with self.lock:
            # Don't start a planner still waiting for motion
            self._cancel.set()
            if self.planner:
                self.planner.shutdown_request(phase)

    def shutdown_join(self, timeout=10.0):
        with self.lock:
            planner = self.planner
        if planner:
            planner.shutdown_join()
        self.join(timeout=timeout)

    """
    Status
    """

    def progress_ts(self):
        """
        Current scan progress (images_to_capture, images_captured, remaining_time, eta_message)
        None if not running
        """
        with self.lock:
            if self.thread is None or self.progress is None:
                return None
            return dict(self.progress)

    def scan_log_write(self, s):
        """Copy a log message into the running scan's uscan.log"""
        with self.lock:
            if self.log_fd_scan is not None:
                self.log_fd_scan.write(s)
                self.log_fd_scan.flush()

    """
    Scan thread
    """

    def _wait_motion_idle(self):
        """
        If user had started some movement before hitting run wait until its done
        Returns False if STOP or shutdown was requested meanwhile
        """
        motion_thread = self.microscope.motion_thread
        while not self._stopped.is_set() and not self._cancel.is_set():
            if motion_thread.wait_idle(timeout=0.1):
                return not (self._stopped.is_set() or self._cancel.is_set())
            if motion_thread.dead is not None:
                self.log(f"Cannot start scan: {motion_thread.dead}")
                return False
        return False

    def _restore_properties(self):
        # Restore defaults between each run
        # Ex: if HDR doesn't clean up simplifies things
        if not self.restore_properties:
            return
        try:
            self.session.imager.set_properties(self.restore_properties)
        except Exception as e:
            self.log(f"WARNING: failed to restore imager properties: {e}")
            traceback.print_exc()

    def _run_queue(self, hconfigs, dry, abort_on_failure):
        results = []
        # (hconfig, result) not yet delivered. Popped before the call: exactly once
        # The last callbacks must run after cleanup: callers may queue another scan from them
        pending = []
        unrun = {"result": "skipped"}

        def deliver():
            while pending:
                complete_hconfig(*pending.pop(0))

        try:
            if not self._wait_motion_idle():
                self.log("Scan stopped before starting")
                unrun = {"result": "stopped"}
                return
            for hconfig in hconfigs:
                deliver()
                if self._cancel.is_set() or self._stopped.is_set():
                    unrun = {"result": "stopped"}
                    break
                try:
                    result = self._run_hconfig(hconfig, dry)
                finally:
                    self._restore_properties()
                results.append(result)
                self._notify("scan_done", hconfig, result)
                pending.append((hconfig, result))
                if result.get("hard_fail"):
                    break
                if result["result"] != "ok" and abort_on_failure:
                    break
        finally:
            with self.lock:
                self.microscope.stop_unregister(self._stopped)
                self.microscope.motion_thread.jog_enable(True)
                self.thread = None
                self.planner = None
                self.hconfig = None
                self.progress = None
                self.restore_properties = None
            self._notify("queue_done", results)
            # Includes the one in progress if something unexpected escaped
            for hconfig in hconfigs[len(results):]:
                pending.append((hconfig, dict(unrun)))
            deliver()

    def _run_hconfig(self, hconfig, dry):
        ret = {"result": None}
        hconfig["dry"] = dry
        try:
            out_dir_config = hconfig.get("out_dir_config") or {
                "dt_prefix": True,
                "user_basename": "scan",
            }
            out_dir = out_dir_config_to_dir(out_dir_config, self.scan_dir)
            hconfig["out_dir"] = out_dir
            pconfig = hconfig["pconfig"]
            if os.path.exists(out_dir):
                self.log("Run aborted: directory already exists")
                ret["result"] = "init_failure"
                return ret
            finder = None
            if "auto_setup" in hconfig:
                from uscope.auto_scan import prepare, FindFailed
                if dry:
                    raise ValueError("Automatic setup requires live images")
                try:
                    finder = prepare(
                        self.session, hconfig,
                        lambda: self._stopped.is_set() or self._cancel.is_set(),
                        self.log)
                except MicroscopeStop:
                    return {"result": "stopped", "hard_fail": True}
                except FindFailed as exc:
                    self.log("Automatic setup failed: %s" % exc)
                    return {"result": "init_failure", "reason": str(exc)}
            # Fixed exposure, whatever happened to the camera since it was chosen
            exposure = pconfig.get("imager", {}).get("lock_exposure")
            if exposure is not None and not dry:
                exposure = self.session.imager_properties.lock_exposure(
                    exposure)
                self.log(f"Auto exposure off, exposure locked at {exposure}")
            if "hdr" in pconfig.get(
                    "imager",
                {}) and self.session.imager_properties.auto_exposure_enabled():
                self.log("Run aborted: requested HDR but auto-exposure enabled")
                ret["result"] = "init_failure"
                return ret
            if dry:
                log_fd_scan = StringIO()
            else:
                os.mkdir(out_dir)
                if finder and finder.debug_dir:
                    finder.move_debug(out_dir)
                log_fd_scan = open(os.path.join(out_dir, "uscan.log"), "w")
        except Exception as e:
            self.log(f"WARNING: scan setup failed: {e}")
            traceback.print_exc()
            return {"result": "init_failure", "hard_fail": True, "exception": e}

        with self.lock:
            self.hconfig = hconfig
            self.progress = {}
            self.log_fd_scan = log_fd_scan
        self._notify("scan_started", hconfig)
        try:
            self.log('Initializing planner!')
            planner = get_planner(
                pconfig=pconfig,
                microscope=self.microscope,
                out_dir=out_dir,
                # Includes microscope.json in the output
                meta_base={"microscope": self.microscope.usc.usj},
                # Set to true if should try to mimimize hardware actions
                dry=dry,
                log=self.log)
            planner.register_progress_callback(self._progress_cb)
            with self.lock:
                self.planner = planner
            self.log(f"Planner: running to {out_dir}")
            b = Benchmark()
            if self._stopped.is_set() or self._cancel.is_set():
                raise MicroscopeStop()
            ret["meta"] = planner.run()
            ret["result"] = "ok"
            b.stop()
            self.log('Planner done!  Took : %s' % str(b))
        except (MicroscopeStop, PlannerStop):
            ret["result"] = "stopped"
        except Exception as e:
            self.log('WARNING: planner thread crashed: %s' % str(e))
            traceback.print_exc()
            ret["result"] = "exception"
            ret["exception"] = e
        finally:
            with self.lock:
                self.planner = None
                if self.log_fd_scan:
                    self.log_fd_scan.close()
                self.log_fd_scan = None
        self.log("RX planner done, result: %s" % (ret["result"], ))
        return ret

    def _progress_cb(self, state):
        with self.lock:
            progress = self.progress
            if state["type"] == "begin":
                progress["images_to_capture"] = state["images_to_capture"]
                progress["images_captured"] = 0
                self.bench = Benchmark(state["images_to_capture"])
            elif state["type"] == "image":
                cur_time = time.time()
                progress["images_captured"] = state["images_captured"]
                self.bench.set_cur_items(state["images_captured"])
                progress["remaining_time"] = self.bench.remaining_time(
                    cur_time=cur_time)
                progress["eta_message"] = self.bench.__str__(
                    cur_time=cur_time)
        self._notify("scan_progress", state)
