"""
Die setup (uscope/script/die_setup.py) started from the web API
Finds the die corners and sets the XY3P corners: POST /scan then scans them
"""

from uscope.script.die_setup import SCAN_KEYS
from uscope.scripting import HeadlessScriptHost, ScriptRunner, input_convert, input_defaults
from uscope.web.events import is_idle

import os
import threading
import time
import traceback

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(__file__)), "script",
                      "die_setup.py")


class DieSetupBusy(RuntimeError):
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
    """

    def __init__(self, session):
        self.session = session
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

    def close(self):
        self.stop()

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

    def start(self, values, scan_busy=False):
        """
        Start in the background
        Raises ValueError (bad request) or DieSetupBusy
        """
        if self.load_error:
            raise ValueError(f"Die setup unavailable: {self.load_error}")
        input_ = self.make_input(values)
        with self.lock:
            if self.running:
                raise DieSetupBusy("Die setup is already running")
            if scan_busy:
                raise DieSetupBusy("A scan is running")
            if not is_idle(self.session.microscope.system_status_ts()):
                raise DieSetupBusy("Microscope is busy")
            self.running = True
            self.milestone = None
        self.session.log("Die setup: starting")
        try:
            self.runner.run(input_)
        except Exception:
            with self.lock:
                self.running = False
            raise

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
        with self.lock:
            self.last = last
            self.running = False
