"""
Panorama tab Die mode: find a die's corners and fill in the XY3P corners
Runs uscope/script/die_setup.py in the background
"""

from uscope.gui.widgets import AWidget, ImageViewerDialog
from uscope.gui.input_widget import InputWidget
from uscope.gui.scripting import QtScriptHost, exec_prompt
from uscope.scripting import ScriptRunner
from uscope.script.die_setup import SCAN_KEYS
from uscope.threads import ShutdownPhase
from uscope import app_log

from PyQt5.QtWidgets import *

import os
import traceback

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(__file__)), "script",
                      "die_setup.py")

HELP = """\
1. Center the die lower left corner in the view, roughly in focus, with bare \
substrate in the lower left of the view and the die toward the upper right
2. Find die: walks the die edges and sets the XY3P corners
3. Scan (allowed once Find die succeeds)"""


class DieSetupWidget(AWidget):
    def __init__(self, ac, aname=None, parent=None):
        super().__init__(ac=ac, aname=aname, parent=parent)
        self.host = QtScriptHost(parent=self)
        self.host.log_sig.connect(self.log_local)
        self.host.show_image_sig.connect(self.show_image)
        self.host.prompt_sig.connect(self.show_prompt)
        self.host.done_sig.connect(self.plugin_done)
        self.runner = ScriptRunner(session=self.ac, host=self.host)
        self.running = False
        # Objective the current XY3P corners were found with
        self.corners_objective = None
        self.milestone = ""
        self.log_fd = None

    def _initUI(self):
        layout = QVBoxLayout()

        help_l = QLabel(HELP)
        help_l.setWordWrap(True)
        layout.addWidget(help_l)

        self.input = InputWidget()
        layout.addWidget(self.input)

        hl = QHBoxLayout()
        self.find_pb = QPushButton("Find die")
        self.find_pb.clicked.connect(self.find_clicked)
        hl.addWidget(self.find_pb)
        self.stop_pb = QPushButton("Stop")
        self.stop_pb.setEnabled(False)
        self.stop_pb.clicked.connect(self.stop_clicked)
        hl.addWidget(self.stop_pb)
        layout.addLayout(hl)

        self.status_l = QLabel("Status: idle")
        self.status_l.setWordWrap(True)
        layout.addWidget(self.status_l)

        self.log_widget = QTextEdit()
        self.log_widget.setReadOnly(True)
        layout.addWidget(self.log_widget)

        self.setLayout(layout)

        try:
            plugin = self.runner.load(SCRIPT)
            self.input.configure({
                label: lconfig
                for label, lconfig in plugin.input_config().items()
                if lconfig.get("key") not in SCAN_KEYS
            })
        except Exception as e:
            self.ac.log(f"Die setup: failed to load {SCRIPT}: {e}")
            traceback.print_exc()
            self.find_pb.setEnabled(False)

    def corners_ready(self):
        """
        Find die succeeded with the current objective
        """
        return (not self.running and self.corners_objective is not None
                and self.corners_objective == self.ac.get_active_objective())

    def set_status(self, s, log=False):
        self.status_l.setText("Status: " + s)
        if log:
            self.ac.log("Die setup: " + s)

    def find_clicked(self):
        if self.running or self.runner.plugin is None:
            return
        if self.ac.scan_runner.is_running() or not self.ac.is_idle():
            self.set_status("not started: wait for the microscope to be idle",
                            log=True)
            return
        try:
            vals = self.input.getValues()
        except ValueError as e:
            self.set_status(f"not started: {e}", log=True)
            return
        self.log_widget.clear()
        self.corners_objective = None
        self.milestone = ""
        self.runner.run(vals)
        self.running = True
        self.find_pb.setEnabled(False)
        self.stop_pb.setEnabled(True)
        self.set_status("running")

    def stop_clicked(self):
        self.runner.stop()

    def plugin_done(self, plugin):
        self.running = False
        self.find_pb.setEnabled(True)
        self.stop_pb.setEnabled(False)
        if plugin.succeeded():
            self.corners_objective = self.ac.get_active_objective()
            s = plugin.summary
            self.set_status(
                "die %0.3f x %0.3f mm, rotation %0.2f deg. XY3P corners set: press Scan"
                % (s["width"], s["height"], s["rotation"]),
                log=True)
            return
        error = plugin.error or plugin.result_message
        self.set_status(f"failed: {error}", log=True)
        text = str(error)
        if plugin.debug_dir:
            text += "\n\nViews and die masks: %s" % plugin.debug_dir
        QMessageBox.warning(self, "Die setup failed", text)

    def show_image(self, im, title):
        ImageViewerDialog(im, title=title, parent=self).show()

    def show_prompt(self, title, text, buttons, box_ev):
        exec_prompt(self, title, text, buttons, box_ev)

    def log_local(self, s):
        s = str(s)
        self.log_widget.append(s)
        if self.log_fd is None:
            self.log_fd = open(
                app_log.log_fn(self.ac.microscope.usc.bc.get_data_dir(),
                               self.ac.microscope.name,
                               tag="die_setup"), "w")
        self.log_fd.write(s + "\n")
        self.log_fd.flush()
        # Indented lines are details (ex: per view)
        if s and not s[0].isspace():
            self.milestone = s
            self.ac.log(s if s.startswith("Die setup") else "Die setup: " + s)
        if self.running and self.runner.plugin:
            self.set_status("running, view %u: %s" %
                            (self.runner.plugin.views, self.milestone))

    def _cache_save(self, cachej):
        try:
            cachej["die_setup"] = self.input.getValues()
        except ValueError:
            pass

    def _cache_load(self, cachej):
        try:
            self.input.setValues(cachej.get("die_setup", {}))
        except Exception as e:
            self.ac.log(f"Die setup: failed to load settings: {e}")

    def _shutdown_request(self, phase):
        if phase == ShutdownPhase.INITIAL:
            self.runner.stop()
