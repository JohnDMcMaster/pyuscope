"""
Panorama tab Die mode: find a die's corners and fill in the XY3P corners
Front end for uscope/die_setup.py
"""

from uscope.gui.widgets import AWidget, ImageViewerDialog
from uscope.gui.input_widget import InputWidget
from uscope.gui.scripting import QtScriptHost, exec_prompt
from uscope.die_setup import DieSetup, WaferSetup, exposure_lock, result_freshness
from uscope.operations import OperationBusy
from uscope.threads import ShutdownPhase

from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import *

import time

HELP = """\
1. Center the die lower left corner in the view, roughly in focus, with bare \
substrate in the lower left of the view and the die toward the upper right
2. Find + Scan: confirms the scan, finds the die corners, then scans them
Find die only sets the XY3P corners. Scan and stitch settings are on the \
XY3P tab"""

# result_freshness() level => label style
FRESHNESS_STYLE = {
    "none": "",
    "running": "",
    "ok": "background-color: #b8f0b8; color: black",
    "warn": "background-color: #fff08a; color: black",
    "bad": "background-color: #f8a0a0; color: black",
}
# One offs, start at the script default every session: skipping the exposure
# sample, debug images
NOT_CACHED = ("exposure", "save_debug")
# Refresh the result age this often (ms)
FRESHNESS_PERIOD = 5000


class DieSetupWidget(AWidget):
    setup_class = DieSetup
    help_text = HELP
    kind = "die"

    def __init__(self,
                 ac,
                 xy3p_corners=None,
                 scan_widget=None,
                 aname=None,
                 parent=None):
        """
        xy3p_corners(): XY3P corners currently set ({name: (x, y)} or None)
        scan_widget: PanoramaScanWidget for Find + Scan
        """
        super().__init__(ac=ac, aname=aname, parent=parent)
        self.xy3p_corners = xy3p_corners
        self.scan_widget = scan_widget
        # Find + Scan: scan once this Find die succeeds
        self.scan_after = False
        # Find + Scan: show the XY3P tab once its scan starts
        self.show_scan = False
        self.ac.scan.runningChanged.connect(self.scan_running_changed)
        self.host = QtScriptHost(parent=self)
        self.host.log_sig.connect(self.log_local)
        self.host.show_image_sig.connect(self.show_image)
        self.host.prompt_sig.connect(self.show_prompt)
        self.host.done_sig.connect(self.plugin_done)
        self.die_setup = self.setup_class(session=self.ac,
                                  host=self.host,
                                  busy=self.ac.busy_message)

    @property
    def running(self):
        return self.die_setup.is_running()

    def _initUI(self):
        layout = QVBoxLayout()

        help_l = QLabel(self.help_text)
        help_l.setWordWrap(True)
        layout.addWidget(help_l)

        self.input = InputWidget()
        layout.addWidget(self.input)

        if self.scan_widget is not None:
            hl = QHBoxLayout()
            hl.addWidget(QLabel("File name"))
            self.scan_name_le = self.scan_widget.linked_name_le()
            hl.addWidget(self.scan_name_le)
            layout.addLayout(hl)

        hl = QHBoxLayout()
        self.find_pb = QPushButton("Find " + self.kind)
        self.find_pb.clicked.connect(self.find_clicked)
        hl.addWidget(self.find_pb)
        self.find_scan_pb = QPushButton("Find + Scan")
        self.find_scan_pb.clicked.connect(self.find_scan_clicked)
        self.find_scan_pb.setVisible(self.scan_widget is not None)
        hl.addWidget(self.find_scan_pb)
        if self.kind == "wafer":
            self.scan_found_pb = QPushButton("Scan found wafer")
            self.scan_found_pb.clicked.connect(self.confirm_found)
            hl.addWidget(self.scan_found_pb)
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
            self.set_find_enabled(False)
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
        level, text = result_freshness(status["last"],
                                self.ac.get_active_objective(),
                                corners,
                                time.time(),
                                running=status["state"] == "running")
        return level, text.replace("Find die", "Find " + self.kind)

    def exposure_lock(self):
        return exposure_lock(
            self.die_setup.status()["last"], self.ac.get_active_objective(),
            self.xy3p_corners() if self.xy3p_corners else None)

    def update_freshness(self):
        level, text = self.freshness()
        if self.kind == "wafer":
            self.scan_found_pb.setEnabled(level == "ok")
        self.freshness_l.setText(text)
        self.freshness_l.setStyleSheet(FRESHNESS_STYLE[level])

    def set_status(self, s, log=False):
        self.status_l.setText("Status: " + s)
        if log:
            self.ac.log(self.kind.title() + " setup: " + s)

    def set_find_enabled(self, enabled):
        self.find_pb.setEnabled(enabled)
        self.find_scan_pb.setEnabled(enabled)

    def find_clicked(self):
        self.start_find()

    def find_scan_clicked(self):
        """
        Find die then scan its corners: the scan is confirmed up front
        """
        if self.running:
            return
        try:
            values = self.input.getValues()
        except ValueError as e:
            self.set_status(f"not started: {e}", log=True)
            return
        if not self.ac.is_idle():
            self.set_status("not started: microscope is busy", log=True)
            return
        if not self.scan_widget.confirm_scan(
                die_mode=True,
                find_first=True,
                wafer=self.kind == "wafer",
                find_exposure=values.get("exposure") == "Sample"):
            return
        if self.start_find(values):
            self.scan_after = True

    def start_find(self, values=None):
        """Returns True if Find die started"""
        if self.running:
            return False
        try:
            if values is None:
                values = self.input.getValues()
            self.die_setup.start(values)
        except (ValueError, OperationBusy) as e:
            self.set_status(f"not started: {e}", log=True)
            return False
        self.show_scan = False
        self.log_widget.clear()
        self.set_find_enabled(False)
        self.stop_pb.setEnabled(True)
        self.set_status("running")
        self.update_freshness()
        return True

    def stop_clicked(self):
        self.die_setup.stop()

    def plugin_done(self, plugin):
        scan = self.scan_after
        self.scan_after = False
        self.set_find_enabled(not self.die_setup.load_error)
        self.stop_pb.setEnabled(False)
        self.update_freshness()
        last = self.die_setup.status()["last"]
        if last["result"] == "ok":
            s = last["summary"]
            self.set_status(self.result_text(s))
            if scan:
                self.scan_found()
            return
        self.set_status(f"failed: {last['error']}")
        text = str(last["error"])
        if last["debug_dir"]:
            text += "\n\nViews and die masks: %s" % last["debug_dir"]
        QMessageBox.warning(self, self.kind.title() + " setup failed", text)

    def result_text(self, s):
        return ("die %0.3f x %0.3f mm, rotation %0.2f deg. XY3P corners set"
                % (s["width"], s["height"], s["rotation"]))

    def scan_found(self):
        """
        Find + Scan: Find die succeeded and released the microscope
        Same checks as the Scan button, already confirmed
        """
        if not self.scan_widget.scan_ready(die_mode=True):
            self.set_status("Find die done, scan not started", log=True)
            return
        level, text = self.freshness()
        if level != "ok":
            self.set_status("Find die done, scan not started: " + text,
                            log=True)
            QMessageBox.warning(self, "Scan not started", text)
            return
        self.set_status("Find die done, scanning", log=True)
        # Corner autofocus may run first: the scan starts later
        self.show_scan = True
        self.scan_widget.start_scan(die_mode=True)

    def scan_running_changed(self, running):
        if not running:
            return
        show, self.show_scan = self.show_scan, False
        panorama = getattr(self.scan_widget, "panorama", None)
        if show and panorama is not None:
            panorama.planner_widget_tabs.setCurrentWidget(
                panorama.planner_widget_xy3p)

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
            values = self.input.getValues()
        except ValueError:
            return
        for key in NOT_CACHED:
            values.pop(key, None)
        cachej[self.kind + "_setup"] = values

    def _cache_load(self, cachej):
        try:
            values = dict(cachej.get(self.kind + "_setup", {}))
            for key in NOT_CACHED:
                values.pop(key, None)
            self.input.setValues(values)
        except Exception as e:
            self.ac.log(f"Die setup: failed to load settings: {e}")

    def _shutdown_request(self, phase):
        if phase == ShutdownPhase.INITIAL:
            self.die_setup.stop()

    def _shutdown_join(self):
        # Before the microscope is torn down (ArgusCommon joins last)
        self.die_setup.close()


class WaferSetupWidget(DieSetupWidget):
    setup_class = WaferSetup
    kind = "wafer"
    help_text = (
        "Center a curved edge in focus, preferably on the left with bare stage "
        "to the left and wafer to the right. Orient a flat at the top or bottom. "
        "Use the correct objective and set exposure first. Find walks the rim "
        "and checks distant edges at the same Z. Check clearance across the wafer. "
        "Scan here for circular coverage. XY3P shows the enclosing rectangle.")

    def result_text(self, summary):
        w = summary["wafer"]
        return "Diameter %.3f mm, center X %.3f Y %.3f mm" % (
            2 * w["radius"], w["x"], w["y"])

    def confirm_found(self):
        if self.scan_widget.confirm_scan(die_mode=True, wafer=True):
            self.scan_found()

    def scan_found(self):
        level, text = self.freshness()
        if level != "ok" or not self.ac.is_idle():
            self.set_status("Scan not started. " + text, log=True)
            return
        panorama = self.scan_widget.panorama
        last = self.die_setup.status()["last"]
        self.show_scan = True
        self.set_status("Scanning wafer", log=True)
        panorama.go_current_pconfig(planner=panorama.planner_widget_xy3p,
                                    wafer=last["summary"]["wafer"])
