"""
Panorama tab Die mode: find a die's corners and fill in the XY3P corners
Front end for uscope/die_setup.py
"""

from uscope.gui.widgets import AWidget, ImageViewerDialog
from uscope.gui.input_widget import InputWidget
from uscope.gui.scripting import QtScriptHost, exec_prompt
from uscope.die_setup import DieSetup, result_freshness
from uscope.operations import OperationBusy
from uscope.threads import ShutdownPhase

from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import *

import time

HELP = """\
1. Center the die lower left corner in the view, roughly in focus, with bare \
substrate in the lower left of the view and the die toward the upper right
2. Find die: finds the die corners and sets the XY3P corners. Doesn't scan
3. Scan button below: scans the corners from the last Find die"""

# result_freshness() level => label style
FRESHNESS_STYLE = {
    "none": "",
    "running": "",
    "ok": "background-color: #b8f0b8; color: black",
    "warn": "background-color: #fff08a; color: black",
    "bad": "background-color: #f8a0a0; color: black",
}
# Refresh the result age this often (ms)
FRESHNESS_PERIOD = 5000


class DieSetupWidget(AWidget):
    def __init__(self, ac, xy3p_corners=None, aname=None, parent=None):
        """
        xy3p_corners(): XY3P corners currently set ({name: (x, y)} or None)
        """
        super().__init__(ac=ac, aname=aname, parent=parent)
        self.xy3p_corners = xy3p_corners
        self.host = QtScriptHost(parent=self)
        self.host.log_sig.connect(self.log_local)
        self.host.show_image_sig.connect(self.show_image)
        self.host.prompt_sig.connect(self.show_prompt)
        self.host.done_sig.connect(self.plugin_done)
        self.die_setup = DieSetup(session=self.ac,
                                  host=self.host,
                                  busy=self.ac.busy_message)

    @property
    def running(self):
        return self.die_setup.is_running()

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

        self.freshness_l = QLabel()
        self.freshness_l.setWordWrap(True)
        self.freshness_l.setMargin(4)
        layout.addWidget(self.freshness_l)
        self.freshness_timer = QTimer(self)
        self.freshness_timer.timeout.connect(self.update_freshness)
        self.freshness_timer.start(FRESHNESS_PERIOD)

        self.log_widget = QTextEdit()
        self.log_widget.setReadOnly(True)
        layout.addWidget(self.log_widget)

        self.setLayout(layout)

        self.input.configure(self.die_setup.config)
        if self.die_setup.load_error:
            self.find_pb.setEnabled(False)
            self.set_status(f"unavailable: {self.die_setup.load_error}")
        self.update_freshness()

    def corners_ready(self):
        """
        Find die succeeded with the current objective
        """
        return self.die_setup.corners_ready(self.ac.get_active_objective())

    def freshness(self):
        """
        result_freshness() of the XY3P corners: (level, text)
        """
        status = self.die_setup.status()
        corners = self.xy3p_corners() if self.xy3p_corners else None
        return result_freshness(status["last"],
                                self.ac.get_active_objective(),
                                corners,
                                time.time(),
                                running=status["state"] == "running")

    def update_freshness(self):
        level, text = self.freshness()
        self.freshness_l.setText(text)
        self.freshness_l.setStyleSheet(FRESHNESS_STYLE[level])

    def set_status(self, s, log=False):
        self.status_l.setText("Status: " + s)
        if log:
            self.ac.log("Die setup: " + s)

    def find_clicked(self):
        if self.running:
            return
        try:
            self.die_setup.start(self.input.getValues())
        except (ValueError, OperationBusy) as e:
            self.set_status(f"not started: {e}", log=True)
            return
        self.log_widget.clear()
        self.find_pb.setEnabled(False)
        self.stop_pb.setEnabled(True)
        self.set_status("running")
        self.update_freshness()

    def stop_clicked(self):
        self.die_setup.stop()

    def plugin_done(self, plugin):
        self.find_pb.setEnabled(not self.die_setup.load_error)
        self.stop_pb.setEnabled(False)
        self.update_freshness()
        last = self.die_setup.status()["last"]
        if last["result"] == "ok":
            s = last["summary"]
            self.set_status(
                "die %0.3f x %0.3f mm, rotation %0.2f deg. XY3P corners set: press Scan below to image it"
                % (s["width"], s["height"], s["rotation"]))
            return
        self.set_status(f"failed: {last['error']}")
        text = str(last["error"])
        if last["debug_dir"]:
            text += "\n\nViews and die masks: %s" % last["debug_dir"]
        QMessageBox.warning(self, "Die setup failed", text)

    def show_image(self, im, title):
        ImageViewerDialog(im, title=title, parent=self).show()

    def show_prompt(self, title, text, buttons, box_ev):
        exec_prompt(self, title, text, buttons, box_ev)

    def log_local(self, s):
        # Main log and log file: DieSetup
        self.log_widget.append(str(s))
        status = self.die_setup.status()
        if status["state"] == "running":
            self.set_status("running, view %u: %s" %
                            (status["views"], status["milestone"] or ""))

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
            self.die_setup.stop()

    def _shutdown_join(self):
        # Before the microscope is torn down (ArgusCommon joins last)
        self.die_setup.close()
