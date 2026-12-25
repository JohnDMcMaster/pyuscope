"""
Die setup (uscope/script/die_setup.py) run from a front end
(Argus Panorama Die tab, web API)
Finds the die corners and sets the XY3P corners: the front end then scans them

Front ends only differ in how inputs are entered and results are shown
Everything else (inputs, admission, progress, result, shutdown) is here
"""

from uscope.planner.xy3p import planner_corners
from uscope.scan_runner import ScanRunnerListener
from uscope.script.die_setup import SCAN_KEYS
from uscope.scripting import (HeadlessScriptHost, ScriptHost, ScriptRunner,
                              input_convert, input_defaults, status_is_idle)
from uscope import app_log
from uscope import operations as uoperations

import os
import threading
import time
import traceback

SCRIPT = os.path.join(os.path.dirname(__file__), "script", "die_setup.py")

# Find die results older than this (seconds) are suspicious / probably stale
# (ex: sample moved / swapped since)
AGE_WARN = 5 * 60
AGE_BAD = 30 * 60
# XY3P corners further than this (mm) from what Find die set were edited
CORNER_TOLERANCE = 0.002


class DieSetupBusy(uoperations.OperationBusy):
    pass


def format_age(seconds):
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "%u s" % seconds
    if seconds < 3600:
        return "%u min" % (seconds // 60)
    return "%u h %u min" % (seconds // 3600, seconds % 3600 // 60)


def corners_changed(last, xy3p_corners):
    """
    XY3P corners ({name: (x, y)}, None if unknown) differ from the ok
    Find die result last
    """
    if xy3p_corners is None or not last["corners"]:
        return False
    for name, pos in last["corners"].items():
        cur = xy3p_corners.get(name)
        if cur is None or max(abs(cur[0] - pos["x"]), abs(
                cur[1] - pos["y"])) > CORNER_TOLERANCE:
            return True
    return False


def is_result(last, objective, xy3p_corners):
    """
    The XY3P corners are the ok Find die result last
    """
    return (last is not None and last["result"] == "ok"
            and last["objective"] == objective
            and not corners_changed(last, xy3p_corners))


def exposure_lock(last, objective, xy3p_corners):
    """
    Exposure for a scan of the XY3P corners (pconfig imager lock_exposure)
    while they are the Find die result last, else None
    """
    if not is_result(last, objective, xy3p_corners):
        return None
    return last["exposure"]


def result_freshness(last, objective, xy3p_corners, now, running=False):
    """
    How much to trust that the XY3P corners are the last Find die result
    last: DieSetup.status()["last"]
    xy3p_corners: {name: (x, y)} currently set or None if unknown
    Returns (level, text)
        level: "none" (not run), "running", "ok", "warn", "bad"
    """
    if running:
        return "running", "Find die: running"
    if last is None:
        return "none", "Find die: not run yet"
    age = now - last["t"]
    when = "%s ago (%s)" % (format_age(age),
                            time.strftime("%H:%M", time.localtime(last["t"])))
    if last["result"] != "ok":
        return "bad", "Find die: failed %s" % when
    if last["objective"] != objective:
        return "bad", (
            "Find die: done %s with objective %s, now %s: run it again" %
            (when, last["objective"], objective))
    if corners_changed(last, xy3p_corners):
        return "bad", (
            "Find die: done %s but the XY3P corners were changed since" %
            when)
    text = "Find die: done %s" % when
    summary = last.get("summary")
    if summary and "wafer" in summary:
        text += ", diameter %.3f mm" % (2 * summary["wafer"]["radius"])
    elif summary:
        text += ", die %0.2f x %0.2f mm" % (summary["width"],
                                            summary["height"])
    if age >= AGE_BAD:
        return "bad", text + ". Stale? Run Find die again"
    if age >= AGE_WARN:
        return "warn", text
    return "ok", text


class _Host(ScriptHost):
    """
    Script thread: DieSetup bookkeeping, then the front end host
    """
    def __init__(self, die_setup, frontend):
        self.die_setup = die_setup
        self.frontend = frontend

    def log(self, msg):
        self.die_setup._log(msg)
        self.frontend.log(msg)

    def show_image(self, im, title):
        self.frontend.show_image(im, title)

    def prompt(self, title, text, buttons, check_running):
        return self.frontend.prompt(title, text, buttons, check_running)

    def progress(self, frac, text):
        self.frontend.progress(frac, text)

    def done(self, plugin):
        # Microscope released before the front end hears about it
        self.die_setup._done(plugin)
        self.frontend.done(plugin)


class DieSetup(ScanRunnerListener):
    """
    Thread safe
    Reserves the whole microscope (uscope.operations) from start() until the
    script's cleanup is done
    """
    # close(): wait this long for the script to stop by itself, then again
    # after a microscope stop
    JOIN_TIMEOUT = 5.0
    script = SCRIPT
    kind = "die"

    def __init__(self, session, host=None, operations=None, busy=None):
        """
        host: front end ScriptHost (log / show_image / prompt / done)
            Default: nothing shown, prompts take the safe (last) choice
        busy(): front end activity the microscope status doesn't cover
            None if idle, otherwise a message. Called from start()
        """
        self.session = session
        if operations is None:
            operations = uoperations.for_session(session)
        self.operations = operations
        if host is None:
            host = HeadlessScriptHost(log_fn=lambda msg: None,
                                      interactive=False)
        self.busy = busy
        self.op = None
        self.closed = False
        self.lock = threading.Lock()
        self.runner = ScriptRunner(session=session, host=_Host(self, host))
        self.log_fd = None
        # label => input config, scan inputs left to the front end's scan
        self.config = {}
        self.load_error = None
        try:
            self.config = {
                label: lconfig
                for label, lconfig in self.runner.load(
                    self.script).input_config().items()
                if lconfig.get("key") not in SCAN_KEYS
            }
        except Exception as e:
            self.load_error = str(e)
            self.log(f"WARNING: die setup: failed to load {self.script}: {e}")
            traceback.print_exc()
        self.running = False
        # Last log line that isn't a detail (indented)
        self.milestone = None
        # {"result", "error", "summary", "corners", "objective", "debug_dir", "t"}
        self.last = None
        # Set when not running (done reported or start failed)
        self.finished = threading.Event()
        self.finished.set()
        self.session.scan_runner.add_listener(self)

    def scan_started(self, hconfig):
        """
        Scan thread: the first scan of the found corners gets Find die's debug
        images, whatever started it (Find + Scan, XY3P tab, web API)
        """
        last = self.status()["last"]
        pconfig = hconfig["pconfig"]
        corners = pconfig.get("points-xy3p", {}).get("corners")
        if (hconfig.get("dry") or not corners or last is None
                or not last["corners"] or not last["debug_dir"]):
            return
        # The planner's corners are half a view out from the view centers
        found = planner_corners(self.session.usc, last["corners"],
                                pconfig["imager"]["x_view"])
        scanned = {name: (pos["x"], pos["y"]) for name, pos in corners.items()}
        if not is_result(dict(last, corners=found),
                         self.session.get_active_objective(), scanned):
            return
        plugin = self.runner.plugin
        plugin.move_debug(hconfig["out_dir"])
        with self.lock:
            self.last["debug_dir"] = plugin.debug_dir

    def log(self, msg):
        # Thread safe (ArgusCommon.log isn't)
        self.session.microscope.log(msg)

    def close(self):
        """
        Refuse new starts, stop a running die setup and wait for its thread
        Call before the session shuts down
        Returns False if the script thread is still alive
        """
        with self.lock:
            if not self.closed:
                self.session.scan_runner.remove_listener(self)
            self.closed = True
            running = self.running
        if running:
            self.log("Die setup: stopping (shutting down)")
            self.stop()
            if not self.finished.wait(self.JOIN_TIMEOUT):
                # Blocked in a hardware wait (ex: a move): interrupt it
                self.log(
                    "WARNING: die setup didn't stop, stopping the microscope")
                self.session.microscope.stop()
                self.finished.wait(self.JOIN_TIMEOUT)
        ret = True
        plugin = self.runner.plugin
        if plugin is not None:
            # done() is reported just before the thread exits
            plugin.join(timeout=1.0)
            if plugin.is_alive():
                self.log("WARNING: die setup thread didn't exit")
                ret = False
        with self.lock:
            if ret and self.log_fd is not None:
                self.log_fd.close()
                self.log_fd = None
        return ret

    def is_running(self):
        with self.lock:
            return self.running

    def inputs(self):
        """
        Input schema: [{"key", "label", "default", "values" or "type"}]
        """
        ret = []
        for label, lconfig in self.config.items():
            entry = {
                "key": lconfig["key"],
                "label": label,
                "default": lconfig.get("default"),
            }
            if "values" in lconfig:
                entry["values"] = list(lconfig["values"])
            else:
                entry["type"] = lconfig.get("type", str).__name__
            ret.append(entry)
        return ret

    def make_input(self, values):
        """
        Script defaults updated by values (key => value)
        Raises ValueError on an unknown key or bad value
        """
        ret = input_defaults(self.config)
        by_key = {
            lconfig["key"]: (label, lconfig)
            for label, lconfig in self.config.items()
        }
        for key, val in values.items():
            if key not in by_key:
                raise ValueError(f"Unknown die setup input {key}")
            label, lconfig = by_key[key]
            if "values" in lconfig:
                if val not in lconfig["values"]:
                    raise ValueError(
                        f"{key}: {val!r} not one of {lconfig['values']}")
                ret[key] = val
            else:
                ret[key] = input_convert(lconfig, label, val)
        return ret

    def start(self, values):
        """
        Start in the background
        values: key => value, others are the script defaults
        Raises ValueError (bad input) or OperationBusy (ex: a scan or jog
        is running)
        """
        if self.load_error:
            raise ValueError(f"Die setup unavailable: {self.load_error}")
        input_ = self.make_input(values)
        with self.lock:
            if self.closed:
                raise DieSetupBusy("Shutting down")
        # Not under self.lock: status() stays available
        op = self.operations.reserve(self.kind + "_setup",
                                     self.kind.title() + " setup is running")
        try:
            # Work admission doesn't know about (ex: a queued move)
            if not status_is_idle(self.session.microscope.system_status_ts()):
                raise DieSetupBusy("Microscope is busy")
            busy = self.busy() if self.busy else None
            if busy:
                raise DieSetupBusy(busy)
            with self.lock:
                if self.closed:
                    raise DieSetupBusy("Shutting down")
                self.running = True
                self.op = op
                self.milestone = None
                self.finished.clear()
        except Exception:
            op.release()
            raise
        self.log(self.kind.title() + " setup: starting")
        try:
            self.runner.run(input_, parent=op)
        except Exception:
            with self.lock:
                self.running = False
                self.op = None
            op.release()
            self.finished.set()
            raise
        with self.lock:
            closed = self.closed
        if closed:
            # close() raced the start: its stop() may predate run()
            self.stop()

    def stop(self):
        self.runner.stop()

    def status(self):
        """
        state: idle, running
        """
        plugin = self.runner.plugin
        with self.lock:
            return {
                "state": "running" if self.running else "idle",
                "views": plugin.views if plugin and self.running else 0,
                "milestone": self.milestone,
                "last": dict(self.last) if self.last else None,
            }

    def corners_ready(self, objective):
        """
        Last run succeeded with objective: its XY3P corners are good to scan
        """
        with self.lock:
            return (not self.running and self.last is not None
                    and self.last["result"] == "ok"
                    and self.last["objective"] == objective)

    """
    Script thread
    """

    def _write_log(self, msg):
        with self.lock:
            if self.log_fd is None:
                microscope = self.session.microscope
                self.log_fd = open(
                    app_log.log_fn(microscope.usc.bc.get_data_dir(),
                                   microscope.name,
                                   tag=self.kind + "_setup"), "a")
            self.log_fd.write(msg + "\n")
            self.log_fd.flush()

    def _log(self, msg):
        msg = str(msg)
        try:
            self._write_log(msg)
        except Exception as e:
            print(f"Die setup: log file: {e}")
        # Indented lines are details (ex: per view)
        if not msg or msg[0].isspace():
            return
        with self.lock:
            self.milestone = msg
        label = self.kind.title() + " setup"
        self.log(msg if msg.startswith(label) else label + ": " + msg)

    def _done(self, plugin):
        last = None
        try:
            ok = plugin.succeeded()
            last = {
                "result": "ok" if ok else "failed",
                "error": None if ok else str(plugin.error
                                             or plugin.result_message),
                "summary": plugin.summary,
                # View centers, only valid for this objective
                "corners": plugin.corners if ok else None,
                "objective": plugin.objective if ok else None,
                "exposure": plugin.exposure_lock if ok else None,
                "debug_dir": plugin.debug_dir,
                "t": time.time(),
            }
        finally:
            if last is None:
                last = {
                    "result": "failed",
                    "error": "Internal error",
                    "summary": None,
                    "corners": None,
                    "objective": None,
                    "exposure": None,
                    "debug_dir": None,
                    "t": time.time(),
                }
            if last["result"] == "ok":
                self.log(self.kind.title() + " setup: done, XY3P corners set")
            else:
                self.log(f"{self.kind.title()} setup failed: {last['error']}")
            # Script cleanup has run: free the microscope
            with self.lock:
                self.last = last
                self.running = False
                op = self.op
                self.op = None
            if op is not None:
                op.release()
            self.finished.set()

class WaferSetup(DieSetup):
    """Use the same reservation, cancellation and result handling as Die."""
    script = os.path.join(os.path.dirname(SCRIPT), "wafer_setup.py")
    kind = "wafer"
