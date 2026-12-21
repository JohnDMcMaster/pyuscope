"""
Die setup (uscope/script/die_setup.py) started from the web API
Finds the die corners and sets the XY3P corners: POST /scan then scans them
"""

from uscope.script.die_setup import SCAN_KEYS
from uscope.scripting import HeadlessScriptHost, ScriptRunner, input_convert, input_defaults
from uscope.web.events import is_idle
from uscope import operations as uoperations

import os
import threading
import time
import traceback

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(__file__)), "script",
                      "die_setup.py")


class DieSetupBusy(uoperations.OperationBusy):
    pass


class _Host(HeadlessScriptHost):
    def __init__(self, tracker):
        super().__init__(log_fn=tracker._log, interactive=False)
        self.tracker = tracker

    def done(self, plugin):
        super().done(plugin)
        self.tracker._done(plugin)


class DieSetupTracker:
    """
    Thread safe
    Reserves the whole microscope (uscope.operations) from start() until the
    script's cleanup is done
    """
    # close(): wait this long for the script to stop by itself, then again
    # after a microscope stop
    JOIN_TIMEOUT = 5.0

    def __init__(self, session, operations=None):
        self.session = session
        if operations is None:
            operations = uoperations.for_session(session)
        self.operations = operations
        self.op = None
        self.closed = False
        self.lock = threading.Lock()
        self.host = _Host(self)
        self.runner = ScriptRunner(session=session, host=self.host)
        self.config = {}
        self.load_error = None
        try:
            self.config = {
                label: lconfig
                for label, lconfig in self.runner.load(
                    SCRIPT).input_config().items()
                if lconfig.get("key") not in SCAN_KEYS
            }
        except Exception as e:
            self.load_error = str(e)
            session.log(f"WARNING: die setup: failed to load {SCRIPT}: {e}")
            traceback.print_exc()
        self.running = False
        # Last log line that isn't a detail (indented)
        self.milestone = None
        # {"result", "error", "summary", "corners", "debug_dir", "t"}
        self.last = None
        # Set when not running (done reported or start failed)
        self.finished = threading.Event()
        self.finished.set()

    def close(self):
        """
        Refuse new starts, stop a running die setup and wait for its thread
        Call before the session shuts down
        Returns False if the script thread is still alive
        """
        with self.lock:
            self.closed = True
            running = self.running
        if running:
            self.session.log("Die setup: stopping (server shutdown)")
            self.stop()
            if not self.finished.wait(self.JOIN_TIMEOUT):
                # Blocked in a hardware wait (ex: a move): interrupt it
                self.session.log(
                    "WARNING: die setup didn't stop, stopping the microscope")
                self.session.microscope.stop()
                self.finished.wait(self.JOIN_TIMEOUT)
        plugin = self.runner.plugin
        if plugin is not None:
            # done() is reported just before the thread exits
            plugin.join(timeout=1.0)
            if plugin.is_alive():
                self.session.log("WARNING: die setup thread didn't exit")
                return False
        return True

    def is_running(self):
        with self.lock:
            return self.running

    def inputs(self):
        """
        Schema of the inputs POST /die_setup accepts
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
        Raises ValueError (bad request) or OperationBusy (ex: a scan or jog
        is running)
        """
        if self.load_error:
            raise ValueError(f"Die setup unavailable: {self.load_error}")
        input_ = self.make_input(values)
        with self.lock:
            if self.closed:
                raise DieSetupBusy("Server is shutting down")
        # Not under self.lock: status() stays available
        op = self.operations.reserve("die_setup", "Die setup is running")
        try:
            # Work admission doesn't know about (ex: a queued move)
            if not is_idle(self.session.microscope.system_status_ts()):
                raise DieSetupBusy("Microscope is busy")
            with self.lock:
                if self.closed:
                    raise DieSetupBusy("Server is shutting down")
                self.running = True
                self.op = op
                self.milestone = None
                self.finished.clear()
        except Exception:
            op.release()
            raise
        self.session.log("Die setup: starting")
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

    """
    Script thread
    """

    def _log(self, msg):
        msg = str(msg)
        # Indented lines are details (ex: per view): in the debug dir log.txt
        if not msg or msg[0].isspace():
            return
        with self.lock:
            self.milestone = msg
        self.session.log(
            msg if msg.startswith("Die setup") else "Die setup: " + msg)

    def _done(self, plugin):
        last = None
        try:
            ok = plugin.succeeded()
            last = {
                "result": "ok" if ok else "failed",
                "error": None if ok else str(plugin.error
                                             or plugin.result_message),
                "summary": plugin.summary,
                "corners": None,
                "debug_dir": plugin.debug_dir,
                "t": time.time(),
            }
            if ok:
                last["corners"] = dict(self.session.xy3p.get_corners())
        finally:
            if last is None:
                last = {
                    "result": "failed",
                    "error": "Internal error",
                    "summary": None,
                    "corners": None,
                    "debug_dir": None,
                    "t": time.time(),
                }
            # Script cleanup has run: free the microscope
            with self.lock:
                self.last = last
                self.running = False
                op = self.op
                self.op = None
            if op is not None:
                op.release()
            self.finished.set()
