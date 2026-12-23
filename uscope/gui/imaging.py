from uscope.planner.planner_util import microscope_to_planner_config
from uscope import config
from collections import OrderedDict
from uscope.gui.widgets import AWidget, ArgusTab, StackingWidget, StabilizationWidget
from uscope.gui.video_record import VideoRecordWidget
from uscope.gui.die_setup import DieSetupWidget
from uscope.imager.camera_hold import camera_hold
from uscope.motion import motion_util
from uscope.operations import OperationBusy
from uscope.scan_util import out_dir_config_to_dir
from uscope import fiji_stitch
from uscope import stitch
from uscope.imagep import stackers
from uscope import xystitch
from uscope.planner import xy3p
from uscope.snapshot import snapshot_fn, snapshot_processing_options, capture_snapshot

from PyQt5.QtGui import *
from PyQt5.QtCore import *
from PyQt5.QtWidgets import *

import os.path
from uscope.util import format_when
from uscope.imager.imager_util import hdr_exposure_sequence, format_exposure_csv
import threading
import time


def format_eta(remaining, now=None):
    """'ETA 14:05 (1:23:45 left)' from seconds remaining (None: unknown)"""
    if remaining is None:
        return "ETA: estimating"
    if now is None:
        now = time.time()
    remaining = int(round(remaining))
    left = "%u:%02u:%02u" % (remaining // 3600, remaining // 60 % 60,
                             remaining % 60)
    return "ETA %s (%s left)" % (time.strftime(
        "%H:%M", time.localtime(now + remaining)), left)


"""
TODO:
-XY w/ third point to correct for angle skew
-XYZ w/ third point to correct for height
    Maybe evolution / same as above
-Many point for distorted dies like packaged chip
"""


# def scan_dir_fn(user, parent):
#    return snapshot_fn(user=user, extension="", parent=parent)


# Not to be confused with the smaller TopMotionWidget
class MotionWidget(AWidget):
    def __init__(self, ac, log, aname=None, parent=None):
        super().__init__(ac=ac, aname=aname, parent=parent)

        self.usc = self.ac.usc
        self.log = log
        self.motion_thread = self.ac.motion_thread

    def _initUI(self):
        layout = QVBoxLayout()

        self.advanced_movement_widgets = []

        def advanced_movement_widget(widget):
            self.advanced_movement_widgets.append(widget)
            return widget

        def move_abs():
            layout = QHBoxLayout()

            layout.addWidget(advanced_movement_widget(QLabel("Absolute move")))
            self.move_abs_le = advanced_movement_widget(QLineEdit())
            self.move_abs_le.returnPressed.connect(self.move_abs_le_process)
            layout.addWidget(self.move_abs_le)

            layout.addWidget(advanced_movement_widget(QLabel("Relative move")))
            self.move_rel_le = advanced_movement_widget(QLineEdit())
            self.move_rel_le.returnPressed.connect(self.move_rel_le_process)
            layout.addWidget(self.move_rel_le)
            """
            layout.addWidget(advanced_movement_widget(QLabel("Backlash compensate?")))
            self.move_abs_backlash_cb = advanced_movement_widget(QCheckBox())
            self.move_abs_backlash_cb.setChecked(True)
            # FIXME: always enabled right now
            self.move_abs_backlash_cb.setEnabled(False)
            layout.addWidget(self.move_abs_backlash_cb)
            """

            return layout

        def measure():
            layout = QHBoxLayout()

            self.set_difference_pb = advanced_movement_widget(
                QPushButton("Set reference"))

            self.set_difference_pb.clicked.connect(
                self.set_difference_pb_pushed)
            layout.addWidget(self.set_difference_pb)

            layout.addWidget(advanced_movement_widget(QLabel("Reference")))
            self.reference_le = advanced_movement_widget(QLineEdit())
            layout.addWidget(self.reference_le)

            self.reference_moveto_pb = advanced_movement_widget(
                QPushButton("MoveTo"))
            self.reference_moveto_pb.clicked.connect(
                self.reference_moveto_pb_pushed)
            layout.addWidget(self.reference_moveto_pb)

            layout.addWidget(advanced_movement_widget(QLabel("Difference")))
            self.difference_le = advanced_movement_widget(QLineEdit())
            layout.addWidget(self.difference_le)

            return layout

        def mdi():
            layout = QHBoxLayout()
            layout.addWidget(QLabel("MDI"))
            self.mdi_le = QLineEdit()
            self.mdi_le.returnPressed.connect(self.mdi_le_process)
            layout.addWidget(self.mdi_le)
            return layout

        layout.addLayout(move_abs())

        self.mdi_le = None
        if self.usc.app("argus").show_mdi():
            layout.addLayout(mdi())

        layout.addLayout(measure())

        gb = QGroupBox("Motion")
        gb.setLayout(layout)
        outer_layout = QVBoxLayout()
        outer_layout.setContentsMargins(0, 0, 0, 0)
        outer_layout.addWidget(gb)
        self.setLayout(outer_layout)

        self.show_advanced_movement(config.bc.dev_mode())
        self.ac.scan.runningChanged.connect(self.scan_running_changed)

    def scan_running_changed(self, running):
        # Direct motion would fight the scan
        widgets = [self.move_abs_le, self.move_rel_le, self.reference_moveto_pb]
        if self.mdi_le is not None:
            widgets.append(self.mdi_le)
        for widget in widgets:
            widget.setEnabled(not running)

    def show_advanced_movement(self, visible):
        for widget in self.advanced_movement_widgets:
            widget.setVisible(visible)
        # Hide the whole box when there is nothing to show
        self.setVisible(visible or self.mdi_le is not None)

    def move_abs_le_process(self):
        s = str(self.move_abs_le.text())
        try:
            pos = motion_util.parse_move(s)
        except ValueError:
            self.ac.log("Failed to parse move. Need like: X1.0 Y2.4")
            return
        """
        # FIXME: should be able to override?
        if self.move_abs_backlash_cb.isChecked():
            bpos = backlash_move_absolute(
                pos, self.usc.motion.backlash(),
                self.usc.motion.backlash_compensation())
            self.motion_thread.move_relative(bpos)
        """
        self.log("Move absolute to %s" %
                 self.ac.usc.motion.format_positions(pos))
        self.log("  From %s" % self.ac.usc.motion.format_positions(
            self.ac.motion_thread.get_pos_cache()))
        self.motion_thread.move_absolute(pos)

    def move_rel_le_process(self):
        s = str(self.move_rel_le.text())
        try:
            pos = motion_util.parse_move(s)
        except ValueError:
            self.ac.log("Failed to parse move. Need like: X1.0 Y2.4")
            return
        self.log("Move relative %s" % self.ac.usc.motion.format_positions(pos))
        self.log("  From %s" % self.ac.usc.motion.format_positions(
            self.ac.motion_thread.get_pos_cache()))
        self.motion_thread.move_relative(pos)

    def mdi_le_process(self):
        if self.mdi_le:
            s = str(self.mdi_le.text())
            self.ac.log("Sending MDI: %s" % s)
            self.motion_thread.mdi(s)

    def set_difference_pb_pushed(self):
        pos = self.ac.motion_thread.get_pos_cache()
        self.reference_le.setText(self.ac.usc.motion.format_positions(pos))

    def reference_moveto_pb_pushed(self):
        try:
            reference = motion_util.parse_move(str(self.reference_le.text()))
        except ValueError:
            self.log("Invalid reference")
            return
        self.motion_thread.move_absolute(reference)

    def update_reference(self):
        def get_str():
            pos = self.ac.motion_thread.get_pos_cache()
            if pos is None:
                return "Invalid"

            try:
                reference = motion_util.parse_move(
                    str(self.reference_le.text()))
            except ValueError:
                return "Invalid"

            diff = {}
            for k in reference:
                diff[k] = pos.get(k, 0.0) - reference.get(k, 0.0)

            return self.ac.usc.motion.format_positions(diff)

        self.difference_le.setText(get_str())

    def _poll_misc(self):
        self.update_reference()

    def _cache_save(self, cachej):
        j = {}
        j["reference"] = str(self.reference_le.text())
        cachej["motion"] = j

    def _cache_load(self, cachej):
        j = cachej.get("motion", {})
        self.reference_le.setText(j.get("reference", ""))


"""
class JoystickTab(ArgusTab):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        layout = QGridLayout()
        row = 0

        for axis in self.ac.motion_thread.motion.axes():
            layout = QGridLayout()
            row = 0
            axis_up = axis.upper()

            widgets = {
                "sensitivity": HLinearSlider100(50),
                "deadzone": HLinearSlider100(10),
                "invert": QCheckBox()
            }

            layout.addWidget(QLabel(f"{axis_up}"), row, 0)
            layout.addWidget((axis), row, 1)
            row += 1

            gb = QGroupBox("Dead zone")
            gb.setLayout(layout)
            return gb

        def deadzone_gb():
            layout = QGridLayout()
            row = 0

            sliders = {
                "x": HLinearSlider100(10),
                "y": HLinearSlider100(10),
                "z": HLinearSlider100(10),
            }

            layout.addWidget(QLabel("X"), row, 0)
            layout.addWidget(sliders["x"], row, 1)
            row += 1

            layout.addWidget(QLabel("Y"), row, 0)
            layout.addWidget(sliders["y"], row, 1)
            row += 1

            layout.addWidget(QLabel("Z"), row, 0)
            layout.addWidget(sliders["z"], row, 1)
            row += 1

            gb = QGroupBox("Dead zone")
            gb.setLayout(layout)
            return gb

        layout.addWidget(deadzone_gb(), row, 0)
        row += 1

        self.setLayout(layout)

    def _cache_save(self, cachej):
        j = {}
        cachej["joystick"] = j

    def _cache_load(self, cachej):
        j = cachej.get("joystick", {})

"""


class ObjectiveWidget(AWidget):
    """
    View over the core objective state (microscope.objective_state)
    """

    # Objective config dict. Lets the state notify from any thread
    stateChanged = pyqtSignal(dict)

    def __init__(self, ac, aname=None, parent=None):
        super().__init__(ac=ac, aname=aname, parent=parent)
        self.state = self.ac.microscope.objective_state
        # Ignore combo box changes we make ourselves
        self.updating_objectives = False
        self.stateChanged.connect(self.state_changed)
        self.state.add_listener(self.stateChanged.emit)

    @property
    def obj_config(self):
        """Active objective config (dict)"""
        return self.state.config()

    def _initUI(self):
        self.advanced_widgets = []

        def advanced_widget(widget):
            self.advanced_widgets.append(widget)
            return widget

        layout = QGridLayout()

        row = 0
        l = QLabel("Objective")
        layout.addWidget(l, row, 0)

        self.obj_cb = QComboBox()
        layout.addWidget(self.obj_cb, row, 1)
        self.obj_view = advanced_widget(QLabel(""))
        layout.addWidget(self.obj_view, row, 2)

        self.setLayout(layout)

    def show_advanced(self, visible):
        for widget in self.advanced_widgets:
            widget.setVisible(visible)

    def _post_ui_init(self):
        self.state.reload()

    def state_changed(self, config):
        """Make the widgets reflect the core state"""
        self.updating_objectives = True
        try:
            names = self.state.names()
            if [self.obj_cb.itemText(i)
                    for i in range(self.obj_cb.count())] != names:
                self.obj_cb.clear()
                for name in names:
                    self.obj_cb.addItem(name)
            self.obj_cb.setCurrentText(config["name"])
            im_w_um, im_h_um = self.state.view_um()
            self.obj_view.setText('View : %0.3fx %0.3fy' % (im_w_um, im_h_um))
        finally:
            self.updating_objectives = False
        self.ac.objectiveChanged.emit(config)

    def obj_cb_changed(self):
        if self.updating_objectives:
            return
        name = str(self.obj_cb.currentText())
        if name:
            self.state.select(name)

    def go_parfocal_z(self, name=None):
        """Move Z by the stored offset for name versus the current objective."""
        self.state.go_parfocal_z(name)

    def get_objective_meta_cache(self):
        return self.state.config()

    def _cache_sn_save(self, cachej):
        self.state.cache_sn_save(cachej)

    def _cache_sn_load(self, cachej):
        self.state.cache_sn_load(cachej)
        self.obj_cb.currentIndexChanged.connect(self.obj_cb_changed)


class CameraResolutionWidget(AWidget):
    """
    Camera resolution, applied immediately (see SessionGeometry)
    Shows the resulting image size after crop / scalar and the resolution the
    scale was calibrated at
    """
    # Calibration store listeners may be called from any thread
    storeChanged = pyqtSignal()

    def __init__(self, ac, aname=None, parent=None):
        super().__init__(ac=ac, aname=aname, parent=parent)
        # Reasons the selection is temporarily disabled (ex: "scan")
        self.busy = set()
        self.selectable = False

    def _initUI(self):
        layout = QGridLayout()
        layout.addWidget(QLabel("Camera resolution"), 0, 0)
        self.resolution_cb = QComboBox()
        layout.addWidget(self.resolution_cb, 0, 1)
        self.size_l = QLabel("")
        layout.addWidget(self.size_l, 0, 2)
        layout.addWidget(QLabel("Calibrated"), 1, 0)
        self.calibrated_l = QLabel("")
        layout.addWidget(self.calibrated_l, 1, 1, 1, 2, Qt.AlignLeft)
        self.setLayout(layout)

    def _post_ui_init(self):
        self.resolution_cb.activated.connect(self.resolution_activated)
        self.ac.imageGeometryChanged.connect(self.refresh)
        self.ac.objectiveChanged.connect(
            lambda _config: self.refresh_calibrated())
        self.storeChanged.connect(self.refresh_calibrated)
        store = getattr(self.ac.microscope, "cal_store", None)
        if store is not None:
            store.subscribe(lambda _store, _keys: self.storeChanged.emit())
        self.refresh()

    def refresh_calibrated(self):
        """Resolution the scale in use was measured at versus the current one"""
        from uscope.cal.calibrations.scale import calibrated_resolution
        try:
            info = calibrated_resolution(self.ac.microscope)
        except Exception as e:
            info = None
            self.ac.log(f"WARNING: calibrated resolution unknown: {e}")
        selector = self.ac.resolution_selector()
        # Captures go back to the user's selection after a temporary switch
        if selector is not None and getattr(selector, "temporary", False):
            raw_wh = tuple(selector.user_wh())
        else:
            raw_wh = tuple(self.ac.usc.imager.raw_wh())
        style = ("QLabel { background-color: %s; color: white; "
                 "font-weight: bold; padding: 2px 6px; }")
        if info is None:
            self.calibrated_l.setText("Not calibrated (microscope.j5 scale)")
            self.calibrated_l.setStyleSheet("QLabel { color: gray; }")
            self.calibrated_l.setToolTip(
                "Run Imager scale (Calibrate tab) to measure um / pixel")
            return
        when = format_when(info["measured_at"])
        what = "objective scale" if info["objective"] else "scale"
        if info["wh"] is None:
            self.calibrated_l.setText("Resolution unknown, %s" % when)
            self.calibrated_l.setStyleSheet("QLabel { color: gray; }")
            self.calibrated_l.setToolTip(
                "The %s calibration didn't record its camera resolution" %
                what)
            return
        ok = tuple(info["wh"]) == raw_wh
        self.calibrated_l.setText("%u x %u, %s" % (info["wh"][0],
                                                    info["wh"][1], when))
        self.calibrated_l.setStyleSheet("" if ok else style % "#c00000")
        if ok:
            self.calibrated_l.setToolTip(
                "The %s was measured at this resolution" % what)
        else:
            self.calibrated_l.setToolTip(
                "The %s was measured at %u x %u, not %u x %u. um / pixel "
                "is scaled by the width ratio, which is wrong if the modes "
                "see different parts of the sensor. Rerun Imager scale at "
                "this resolution" %
                (what, info["wh"][0], info["wh"][1], raw_wh[0], raw_wh[1]))

    def refresh(self):
        selector = self.ac.resolution_selector()
        usc_imager = self.ac.usc.imager
        temporary = None
        self.resolution_cb.blockSignals(True)
        try:
            self.resolution_cb.clear()
            if selector is not None and selector.can_select():
                self.selectable = True
                active = selector.user_wh()
                if selector.temporary:
                    temporary = selector.selected_wh()
                for r in selector.resolutions:
                    wh = (r["width"], r["height"])
                    self.resolution_cb.addItem(selector.label(r), wh)
                    if wh == tuple(active):
                        self.resolution_cb.setCurrentIndex(
                            self.resolution_cb.count() - 1)
                self.resolution_cb.setToolTip(
                    "Applied immediately. Saved per microscope and camera")
            else:
                self.selectable = False
                self.resolution_cb.addItem("%u x %u" % usc_imager.raw_wh())
                if selector is None:
                    why = "Camera source %s can't select resolution" % (
                        usc_imager.source(), )
                else:
                    why = selector.unavailable_reason()
                self.resolution_cb.setToolTip(why)
        finally:
            self.resolution_cb.blockSignals(False)
        self.update_enabled()

        crop_w, crop_h = usc_imager.cropped_wh()
        final_w, final_h = usc_imager.final_wh()
        if temporary:
            self.size_l.setText("Temporarily %u x %u (setup)" % temporary)
        elif (crop_w, crop_h) == (final_w, final_h):
            self.size_l.setText("Image %u x %u" % (final_w, final_h))
        else:
            self.size_l.setText("Cropped %u x %u, final %u x %u" %
                                (crop_w, crop_h, final_w, final_h))
        self.size_l.setToolTip("After crop (%s) and image scalar (%g)" %
                               (usc_imager.crop_tblr() or "none",
                                usc_imager.scalar()))
        self.refresh_calibrated()

    def show_advanced(self, visible):
        self.size_l.setVisible(visible)

    def update_enabled(self):
        self.resolution_cb.setEnabled(self.selectable and not self.busy)

    def set_busy(self, reason, busy):
        if busy:
            self.busy.add(reason)
        else:
            self.busy.discard(reason)
        self.update_enabled()

    def resolution_activated(self, index):
        wh = self.resolution_cb.itemData(index)
        if wh is None:
            return
        try:
            self.ac.set_camera_resolution(tuple(wh))
        except Exception as e:
            self.ac.log(f"Failed to set camera resolution: {e}")
        # Also snaps back on failure
        self.refresh()


"""
Provides camera overview and ROI side by side
"""


class PlannerWidget(AWidget):
    click_corner = pyqtSignal(tuple)
    go_corner = pyqtSignal(tuple)

    def __init__(self, ac, scan_widget, aname=None, parent=None):
        super().__init__(ac=ac, aname=aname, parent=parent)
        self.scan_widget = scan_widget
        self.click_corner.connect(self.click_corner_slot)
        self.go_corner.connect(self.go_corner_slot)
        self.corner_widgets = OrderedDict()

    # FIXME: abstract these better

    def get_out_dir_j(self):
        j = self.scan_widget.getNameJ()
        out_dir = out_dir_config_to_dir(j, self.ac.usc.app("argus").scan_dir())
        if os.path.exists(out_dir):
            self.ac.log("Refusing to create config: dir already exists: %s" %
                        out_dir)
            return None
        return j

    def get_objective_meta_cache(self):
        return self.ac.objective_config()

    def show_minmax(self, visible):
        self.showing_minmax = visible
        for label in self.axis_machine_min_label.values():
            label.setVisible(visible)
        for label in self.axis_soft_min_label.values():
            label.setVisible(visible)
        for label in self.axis_soft_max_label.values():
            label.setVisible(visible)
        for label in self.axis_machine_max_label.values():
            label.setVisible(visible)
        for label in self.minmax_labels:
            label.setVisible(visible)

    def fill_minmax(self):
        """
        These values are fixed per machine as currently configured
        As in you can't change soft limit after launch
        """

        # Access motion before motion thread starts while its still thread safe
        # although it should be cached at startup
        machine_limits = self.ac.motion_thread.motion.get_machine_limits()
        soft_limits = self.ac.motion_thread.motion.get_soft_limits()

        # Sanity check
        # 2023-09-18: VM1 Z axis sign issue
        # want soft limit, so disable this check
        if 0:
            for axis in self.ac.motion_thread.motion.axes():
                machine_min = machine_limits["mins"].get(axis)
                soft_min = soft_limits["mins"].get(axis)
                if machine_min is not None and soft_min is not None:
                    assert machine_min <= soft_min, f"Invalid limit min config on {axis}, expect {machine_min} <= {soft_min}"

                machine_max = machine_limits["maxs"].get(axis)
                soft_max = soft_limits["maxs"].get(axis)
                if machine_max is not None and soft_max is not None:
                    assert machine_max >= soft_max, f"Invalid limit max config on {axis}, expect {machine_max} >= {soft_max}"

        def fill_group(label_group, limits_group, axis):
            val = limits_group.get(axis, None)
            if val is None:
                s = "None"
            else:
                s = self.ac.usc.motion.format_position(axis, val)
            label = label_group[axis]
            label.setText(s)

        for axis in "xyz":
            fill_group(self.axis_machine_min_label,
                       machine_limits.get("mins", {}), axis)
            fill_group(self.axis_soft_min_label, soft_limits.get("mins", {}),
                       axis)
            fill_group(self.axis_soft_max_label, soft_limits.get("maxs", {}),
                       axis)
            fill_group(self.axis_machine_max_label,
                       machine_limits.get("maxs", {}), axis)

    def add_axis_rows(self, gl, row):
        gl.addWidget(QLabel("X (mm)"), row, 1)
        gl.addWidget(QLabel("Y (mm)"), row, 2)
        gl.addWidget(QLabel("Z (mm)"), row, 3)
        row += 1

        self.minmax_labels = []

        def add_axis_row(label_dict, label):
            nonlocal row

            def minmax_label(txt):
                label = QLabel(txt)
                self.minmax_labels.append(label)
                return label

            gl.addWidget(minmax_label(label), row, 0)
            label = QLabel("?")
            gl.addWidget(label, row, 1)
            label_dict['x'] = label
            label = QLabel("?")
            gl.addWidget(label, row, 2)
            label_dict['y'] = label
            label = QLabel("?")
            gl.addWidget(label, row, 3)
            label_dict['z'] = label
            row += 1

        self.axis_machine_min_label = {}
        add_axis_row(self.axis_machine_min_label, "Machine Minimum")
        self.axis_soft_min_label = {}
        add_axis_row(self.axis_soft_min_label, "Soft Minimum")
        self.axis_pos_label = {}
        add_axis_row(self.axis_pos_label, "Current")
        self.axis_soft_max_label = {}
        add_axis_row(self.axis_soft_max_label, "Soft Maximum")
        self.axis_machine_max_label = {}
        add_axis_row(self.axis_machine_max_label, "Machine Maximum")

        # Useful but clutters the UI a bit
        # Give a drop down option for now
        # but show if you want "programmer GUI"
        self.show_minmax(self.ac.bc.dev_mode())

        return row

    def _post_ui_init(self):
        self.fill_minmax()

    def peek_corners(self):
        """
        Corner field of view centers as {name: (x, y)}
        None if any is unset / invalid. Doesn't log: safe to poll
        """
        ret = OrderedDict()
        for name, widgets in self.corner_widgets.items():
            try:
                ret[name] = (float(widgets["x_le"].text().replace(" ", "")),
                             float(widgets["y_le"].text().replace(" ", "")))
            except ValueError:
                return None
        return ret

    # Thread safety to bring back to GUI thread for GUI operations
    def emit_click_corner(self, corner_name, done=None):
        self.click_corner.emit((corner_name, done))

    def click_corner_slot(self, args):
        corner_name, done = args
        self.corner_clicked(corner_name)
        if done:
            done.set()

    def emit_go_corner(self, corner_name, done=None):
        self.go_corner.emit((corner_name, done))

    def go_corner_slot(self, args):
        corner_name, done = args
        pos = self.get_corner_move_pos(corner_name)
        if pos is None:
            raise Exception("Failed to get corner")
        self.ac.motion_thread.move_absolute(pos, done=done)


"""
Integrates both 2D planner controls and current display
2.5D: XY planner controls + XYZ display
"""


class XYPlanner2PWidget(PlannerWidget):
    def __init__(self, ac, scan_widget, aname=None, parent=None):
        super().__init__(ac=ac,
                         scan_widget=scan_widget,
                         aname=aname,
                         parent=parent)

    def _initUI(self):
        gl = QGridLayout()
        row = 0

        row = self.add_axis_rows(gl, row)

        # TODO 2023-10-15: all modern systems are ll
        # we should consider removing non-ll origin support entirely
        start_label, end_label, start_icon, end_icon = {
            "ll": ("Lower left", "Upper right", config.GUI.icon_files["SW"],
                   config.GUI.icon_files["NE"]),
            "ul": ("Upper left", "Lower right", config.GUI.icon_files["NW"],
                   config.GUI.icon_files["SE"]),
        }[self.ac.usc.motion.origin()]

        self.plan_start_pb = QPushButton(start_label)
        self.plan_start_pb.clicked.connect(self.set_start_pos)
        self.plan_start_pb.setIcon(QIcon(start_icon))
        gl.addWidget(self.plan_start_pb, row, 0)
        self.plan_x0_le = QLineEdit("")
        gl.addWidget(self.plan_x0_le, row, 1)
        self.plan_y0_le = QLineEdit("")
        gl.addWidget(self.plan_y0_le, row, 2)
        self.corner_widgets["ll"] = {
            "x_le": self.plan_x0_le,
            "y_le": self.plan_y0_le,
            "pb": QPushButton("MoveTo"),
        }
        gl.addWidget(self.corner_widgets["ll"]["pb"], row, 3)
        row += 1

        self.plan_end_pb = QPushButton(end_label)
        self.plan_end_pb.clicked.connect(self.set_end_pos)
        self.plan_end_pb.setIcon(QIcon(end_icon))
        gl.addWidget(self.plan_end_pb, row, 0)
        self.plan_x1_le = QLineEdit("")
        gl.addWidget(self.plan_x1_le, row, 1)
        self.plan_y1_le = QLineEdit("")
        gl.addWidget(self.plan_y1_le, row, 2)
        self.corner_widgets["ur"] = {
            "x_le": self.plan_x1_le,
            "y_le": self.plan_y1_le,
            "pb": QPushButton("MoveTo"),
        }
        gl.addWidget(self.corner_widgets["ur"]["pb"], row, 3)
        row += 1

        for corner_name in ("ll", "ur"):

            def connect_corner_widget(corner_name, ):
                def go_clicked():
                    pos = self.get_corner_move_pos(corner_name)
                    if pos is not None and self.ac.is_idle():
                        self.ac.motion_thread.move_absolute(pos)

                self.corner_widgets[corner_name]["pb"].clicked.connect(
                    go_clicked)

            connect_corner_widget(corner_name)

        gl.setRowStretch(row, 1)
        self.setLayout(gl)

    def af_corners(self):
        # return ("ll", "ur")
        # Only makes sense to focus one corner since we don't track z
        # TODO: do center instead?
        return ("ll", )

    def _cache_save(self, cachej):
        cachej["XY2P"] = {
            "x0": str(self.plan_x0_le.text()),
            "y0": str(self.plan_y0_le.text()),
            "x1": str(self.plan_x1_le.text()),
            "y1": str(self.plan_y1_le.text()),
        }

    def _cache_load(self, cachej):
        j = cachej.get("XY2P", {})
        self.plan_x0_le.setText(j.get("x0", ""))
        self.plan_y0_le.setText(j.get("y0", ""))
        self.plan_x1_le.setText(j.get("x1", ""))
        self.plan_y1_le.setText(j.get("y1", ""))

    def _poll_misc(self):
        last_pos = self.ac.motion_thread.get_pos_cache()
        if last_pos:
            self.update_pos(last_pos)

    def update_pos(self, pos):
        for axis, axis_pos in pos.items():
            # hack...not all systems use z but is included by default
            if axis == 'z' and axis not in self.axis_pos_label:
                continue
            self.axis_pos_label[axis].setText(
                self.ac.usc.motion.format_position(axis, axis_pos))

    def mk_contour_json(self):
        pos0 = self.get_corner_planner_pos("ll")
        if pos0 is None:
            return
        pos1 = self.get_corner_planner_pos("ur")
        if pos1 is None:
            return

        # Planner will sort order as needed
        ret = {"start": pos0, "end": pos1}

        return ret

    def get_current_planner_hconfig(self):
        contour_json = self.mk_contour_json()
        if not contour_json:
            return

        objective = self.get_objective_meta_cache()
        pconfig = microscope_to_planner_config(microscope=self.ac.microscope,
                                               objective=objective,
                                               contour=contour_json)

        try:
            self.ac.mw.update_pconfig(pconfig)
        # especially ValueError from bad GUI items
        except Exception as e:
            self.log(f"Scan config aborted: {e}")
            return

        # Ignored app specific metadata
        pconfig["app"] = {
            "app": "argus",
            "objective": objective,
            "microscope": self.ac.microscope.name,
        }

        out_dir_config = self.get_out_dir_j()
        if not out_dir_config:
            return

        return {
            "pconfig": pconfig,
            "out_dir_config": out_dir_config,
        }

    def set_start_pos(self):
        '''
        try:
            lex = float(self.plan_x0_le.text())
        except ValueError:
            self.ac.log('WARNING: bad X value')

        try:
            ley = float(self.plan_y0_le.text())
        except ValueError:
            self.ac.log('WARNING: bad Y value')
        '''
        # take as upper left corner of view area
        # this is the current XY position
        pos = self.ac.motion_thread.get_pos_cache()
        #self.ac.log("Updating start pos w/ %s" % (str(pos)))
        self.plan_x0_le.setText(
            self.ac.usc.motion.format_position("x", pos["x"]))
        self.plan_y0_le.setText(
            self.ac.usc.motion.format_position("y", pos["y"]))

    def x_view(self):
        # XXX: maybe put better abstraction on this
        return self.ac.objective_config()["x_view"]

    def get_view(self):
        x_view = self.x_view()
        im_w_pix, im_h_pix = self.ac.usc.imager.cropped_wh()
        y_view = 1.0 * x_view * im_h_pix / im_w_pix
        return x_view, y_view

    def set_end_pos(self):
        # take as lower right corner of view area
        # this is the current XY position + view size
        pos = self.ac.motion_thread.get_pos_cache()
        #self.ac.log("Updating end pos from %s" % (str(pos)))
        self.plan_x1_le.setText(
            self.ac.usc.motion.format_position("x", pos["x"]))
        self.plan_y1_le.setText(
            self.ac.usc.motion.format_position("y", pos["y"]))

    def corner_clicked(self, corner_name):
        pos_cur = self.ac.motion_thread.get_pos_cache()
        widgets = self.corner_widgets[corner_name]

        widgets["x_le"].setText(
            self.ac.usc.motion.format_position("x", pos_cur["x"]))
        widgets["y_le"].setText(
            self.ac.usc.motion.format_position("y", pos_cur["y"]))

    def get_corner_widget_pos(self, corner_name):
        widgets = self.corner_widgets[corner_name]
        try:
            x = float(widgets["x_le"].text().replace(" ", ""))
            y = float(widgets["y_le"].text().replace(" ", ""))
        except ValueError:
            self.ac.log("Bad scan x/y")
            return None

        return {"x": x, "y": y}

    def get_corner_move_pos(self, corner_name):
        return self.get_corner_widget_pos(corner_name)

    def set_corners(self, corners):
        """
        corners: "ll" / "ur" => {"x", "y"} field of view centers
        """
        for corner_name, pos in corners.items():
            widgets = self.corner_widgets[corner_name]
            for axis in "xy":
                widgets[axis + "_le"].setText(
                    self.ac.usc.motion.format_position(axis, pos[axis]))

    def get_corner_planner_pos(self, corner_name):
        pos = self.get_corner_widget_pos(corner_name)
        if pos is None:
            return None
        x_view, y_view = self.get_view()
        # ll
        if corner_name == "ll":
            pos["x"] -= x_view / 2
            pos["y"] -= y_view / 2
        # ur
        elif corner_name == "ur":
            pos["x"] += x_view / 2
            pos["y"] += y_view / 2
        else:
            assert 0, corner_name
        return pos


class XYPlanner3PWidget(PlannerWidget):
    def __init__(self, ac, scan_widget, aname=None, parent=None):
        super().__init__(ac=ac,
                         scan_widget=scan_widget,
                         aname=aname,
                         parent=parent)

    def _initUI(self):
        gl = QGridLayout()
        row = 0

        row = self.add_axis_rows(gl, row)

        def make_corner_widget(corner_name, button_text):
            pb_set = QPushButton(button_text)
            pb_go = QPushButton("MoveTo")

            def set_clicked():
                self.corner_clicked(corner_name)

            pb_set.clicked.connect(set_clicked)

            def go_clicked():
                pos = self.get_corner_move_pos(corner_name)
                if pos is not None and self.ac.is_idle():
                    self.ac.motion_thread.move_absolute(pos)

            pb_go.clicked.connect(go_clicked)

            gl.addWidget(pb_set, row, 0)
            x_le = QLineEdit("")
            gl.addWidget(x_le, row, 1)
            y_le = QLineEdit("")
            gl.addWidget(y_le, row, 2)
            z_le = QLineEdit("")
            gl.addWidget(z_le, row, 3)
            gl.addWidget(pb_go, row, 4)
            self.corner_widgets[corner_name] = {
                "pb": pb_set,
                "x_le": x_le,
                "y_le": y_le,
                "z_le": z_le,
                "pb_go": pb_go,
            }

        make_corner_widget("ll", "Lower left")
        row += 1
        make_corner_widget("ul", "Upper left")
        row += 1
        make_corner_widget("lr", "Lower right")
        row += 1

        # FIXME: consider removing entirely
        # this is an advanced feature not needed in most use cases
        show_track_z = False
        self.track_z_label = QLabel("Track Z?")
        gl.addWidget(self.track_z_label, row, 0)
        self.track_z_cb = QCheckBox()
        self.track_z_cb.stateChanged.connect(self.track_z_cb_changed)
        self.track_z_cb_changed(None)
        gl.addWidget(self.track_z_cb, row, 1)
        self.track_z_cb.setEnabled(self.ac.microscope.has_z())
        self.track_z_label.setVisible(show_track_z)
        self.track_z_cb.setVisible(show_track_z)

        row += 1
        gl.setRowStretch(row, 1)

        self.setLayout(gl)

    def _cache_save(self, cachej):
        j1 = {}
        j1["track_z"] = self.track_z_cb.isChecked()
        for group in ("ll", "ul", "lr"):
            widgets = self.corner_widgets[group]
            j2 = {
                "x_le": str(widgets["x_le"].text()),
                "y_le": str(widgets["y_le"].text()),
                "z_le": str(widgets["z_le"].text()),
            }
            j1[group] = j2
        cachej["XY3P"] = j1

    def _cache_load(self, cachej):
        j1 = cachej.get("XY3P", {})

        # This needs to be tracked per s/n or it can become "contaminated"
        # just force for now since no-track-z is basically deprecated anyway
        self.track_z_cb.setChecked(self.ac.microscope.has_z())
        #if self.ac.microscope.has_z():
        #    self.track_z_cb.setChecked(j1.get("track_z", True))

        for group in ("ll", "ul", "lr"):
            widgets = self.corner_widgets[group]
            j2 = j1.get(group, {})
            widgets["x_le"].setText(j2.get("x_le", ""))
            widgets["y_le"].setText(j2.get("y_le", ""))
            widgets["z_le"].setText(j2.get("z_le", ""))

    def af_corners(self):
        return xy3p.AF_CORNER_NAMES

    def moving_z(self):
        return self.track_z_cb.isChecked()

    def track_z_cb_changed(self, arg):
        for corner_widgets in self.corner_widgets.values():
            le = corner_widgets["z_le"]
            if self.moving_z():
                le.setReadOnly(False)
                le.setStyleSheet(None)
            else:
                le.setReadOnly(True)
                le.setStyleSheet("background-color: rgb(240, 240, 240);")

    def _poll_misc(self):
        last_pos = self.ac.motion_thread.get_pos_cache()
        if last_pos:
            self.update_pos(last_pos)

    def update_pos(self, pos):
        for axis, axis_pos in pos.items():
            # hack...not all systems use z but is included by default
            if axis == 'z' and axis not in self.axis_pos_label:
                continue
            self.axis_pos_label[axis].setText(
                self.ac.usc.motion.format_position(axis, axis_pos))

    def get_current_planner_hconfig(self):
        corners = OrderedDict()
        for name in self.corner_widgets.keys():
            corner = self.get_corner_widget_pos(name)
            if corner is None:
                return
            corners[name] = corner

        pconfig = xy3p.make_pconfig(microscope=self.ac.microscope,
                                    objective=self.get_objective_meta_cache(),
                                    corners=corners,
                                    update_pconfig=self.ac.mw.update_pconfig,
                                    app="argus")

        out_dir_config = self.get_out_dir_j()
        if not out_dir_config:
            return

        return {
            "pconfig": pconfig,
            "out_dir_config": out_dir_config,
        }

    def corner_clicked(self, corner_name):
        pos_cur = self.ac.motion_thread.get_pos_cache()
        widgets = self.corner_widgets[corner_name]

        widgets["x_le"].setText(
            self.ac.usc.motion.format_position("x", pos_cur["x"]))
        widgets["y_le"].setText(
            self.ac.usc.motion.format_position("y", pos_cur["y"]))
        if "z" in pos_cur:
            widgets["z_le"].setText(
                self.ac.usc.motion.format_position("z", pos_cur["z"]))

    def get_corner_widget_pos(self, corner_name):
        widgets = self.corner_widgets[corner_name]
        try:
            x = float(widgets["x_le"].text().replace(" ", ""))
            y = float(widgets["y_le"].text().replace(" ", ""))
            if self.moving_z():
                z = float(widgets["z_le"].text().replace(" ", ""))
        except ValueError:
            self.ac.log("Bad scan x/y")
            return None
        corner = {"x": x, "y": y}
        if self.moving_z():
            corner["z"] = z
        return corner

    def get_corner_move_pos(self, corner_name):
        return self.get_corner_widget_pos(corner_name)

    def set_corners(self, corners):
        """
        corners: corner name => {"x", "y"[, "z"]} as corner_clicked() records
        """
        for corner_name, pos in corners.items():
            widgets = self.corner_widgets[corner_name]
            for axis in "xyz":
                if axis in pos:
                    widgets[axis + "_le"].setText(
                        self.ac.usc.motion.format_position(axis, pos[axis]))


"""
Monitors the current scan
Set output job name
"""


class PanoramaScanWidget(AWidget):
    """
    Panorama tab scan controls: output name, scan options, Scan / Pause
    The scans themselves run in ac.scan
    """
    def __init__(self, ac, panorama, aname=None, parent=None):
        super().__init__(ac=ac, aname=aname, parent=parent)
        self.panorama = panorama
        # Planner widgets may read the name before initUI
        self.scan_name_le = QLineEdit("unknown")
        self.go_pause_pb = QPushButton("Scan")
        self.go_pause_pb.clicked.connect(self.go_pause_clicked)
        self.go_pause_pb.setIcon(QIcon(config.GUI.icon_files['go']))
        self.progress_bar = QProgressBar()
        self.ac.scan.listener.scanProgress.connect(self.scan_progress)
        self.ac.scan.runningChanged.connect(self.scan_running_changed)
        self.ac.scan.post_process_enabled = (
            lambda: self.stitch_gb.isChecked())
        self.ac.scan.post_process_ippj = self.ippj

    def _initUI(self):
        layout = QVBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        # Hidden on the Die tab, which has its own name row
        self.name_w = QWidget()
        name_layout = QHBoxLayout()
        name_layout.setContentsMargins(0, 0, 0, 0)
        name_layout.addWidget(QLabel("File name"))
        name_layout.addWidget(self.scan_name_le)
        self.name_w.setLayout(name_layout)
        layout.addWidget(self.name_w)
        self.controls_w = QWidget()
        controls_layout = QVBoxLayout()
        controls_layout.setContentsMargins(0, 0, 0, 0)
        controls_layout.addWidget(self.options_gb())
        controls_layout.addWidget(self.go_pause_pb)
        progress_layout = QHBoxLayout()
        progress_layout.addWidget(self.progress_bar, 1)
        self.eta_l = QLabel("")
        self.eta_l.setToolTip("From the average time per image so far")
        progress_layout.addWidget(self.eta_l)
        controls_layout.addLayout(progress_layout)
        self.controls_w.setLayout(controls_layout)
        layout.addWidget(self.controls_w)
        self.local_stitch_l = QLabel("")
        self.local_stitch_l.setWordWrap(True)
        self.local_stitch_l.setToolTip(
            "Local stitches (Fiji, xystitch) run in the background")
        self.local_stitch_l.hide()
        self.ac.localStitchChanged.connect(self.local_stitch_changed)
        layout.addWidget(self.local_stitch_l)
        self.setLayout(layout)

    def linked_name_le(self):
        """Another line edit for the scan's file name, kept in sync"""
        ret = QLineEdit(self.scan_name_le.text())

        def link(src, dst):
            # setText() moves the cursor: not back to the one being edited
            src.textChanged.connect(lambda text: dst.text() == text or dst.
                                    setText(text))

        link(ret, self.scan_name_le)
        link(self.scan_name_le, ret)
        return ret

    def local_stitch_changed(self, text):
        self.local_stitch_l.setText(text)
        self.local_stitch_l.setVisible(bool(text))

    def options_gb(self):
        layout = QVBoxLayout()

        self.autofocus_cb = QCheckBox("Autofocus corners")
        self.autofocus_cb.setChecked(self.ac.microscope.has_z())
        layout.addWidget(self.autofocus_cb)

        def process_gb():
            layout = QVBoxLayout()

            layout.addLayout(self.stacker_layout())

            self.fiji_stitch_cb = QCheckBox("Fiji stitch (local)")
            try:
                fiji = fiji_stitch.find_fiji()
            except ValueError as e:
                fiji = None
                self.ac.log(f"Fiji stitch: ERROR: {e}")
            if fiji:
                self.ac.log(f"Fiji stitch: available ({fiji})")
            else:
                self.fiji_stitch_cb.setEnabled(False)
                self.fiji_stitch_cb.setToolTip(
                    "Fiji not found. Install Fiji or set fiji_path")
            layout.addWidget(self.fiji_stitch_cb)

            layout.addLayout(self.xystitch_layout())

            # Engine name => check box, see uscope/stitch.py
            self.stitch_engine_cbs = {}
            for name, engine in stitch.ENGINES.items():
                if name in stitch.BUILTIN_ENGINES:
                    continue
                cb = QCheckBox(engine.title)
                why = engine.unavailable()
                if why:
                    cb.setEnabled(False)
                    cb.setToolTip(why)
                self.stitch_engine_cbs[name] = cb
                layout.addWidget(cb)

            self.keep_intermediate_cb = QCheckBox(
                "Keep intermediate (unstitched) files")
            self.keep_intermediate_cb.setChecked(True)
            layout.addWidget(self.keep_intermediate_cb)

            self.html_cb = QCheckBox("HTML viewer")
            layout.addWidget(self.html_cb)

            self.quick_stitch_cb = QCheckBox("Quick stitch")
            layout.addWidget(self.quick_stitch_cb)

            self.snapshot_grid_cb = QCheckBox("Snapshot grid overview")
            layout.addWidget(self.snapshot_grid_cb)

            self.stitch_gb = QGroupBox("Post-processing")
            self.stitch_gb.setCheckable(True)
            self.stitch_gb.setLayout(layout)

            return self.stitch_gb

        layout.addWidget(process_gb())

        gb = QGroupBox("Scan options")
        gb.setLayout(layout)
        return gb

    def stacker_layout(self):
        layout = QHBoxLayout()
        label = QLabel("Stack with")
        layout.addWidget(label)
        self.stacker_cb = QComboBox()
        tip = "Merges the images of focus stacks, if the scan has any"
        for i, plugin in enumerate(stackers.STACKERS):
            self.stacker_cb.addItem(stackers.title(plugin), plugin)
            why = stackers.unavailable(plugin)
            if why:
                self.stacker_cb.model().item(i).setEnabled(False)
                self.stacker_cb.setItemData(i, why, Qt.ToolTipRole)
                tip += f"\n{stackers.title(plugin)}: {why}"
        label.setToolTip(tip)
        self.stacker_cb.setToolTip(tip)
        self.set_stacker(self.ac.usc.ipp.stack_plugin())
        layout.addWidget(self.stacker_cb)
        layout.addStretch()
        return layout

    def set_stacker(self, plugin):
        index = self.stacker_cb.findData(plugin)
        # Not available (anymore): keep the current one
        if index >= 0 and self.stacker_cb.model().item(index).isEnabled():
            self.stacker_cb.setCurrentIndex(index)

    # (label, ippj["xystitch"])
    XYSTITCH_MODES = (("Off", None), ("Local", "local"), ("Remote", "remote"))

    def xystitch_layout(self):
        layout = QHBoxLayout()
        layout.addWidget(QLabel("xystitch"))
        self.xystitch_cb = QComboBox()
        for label, _mode in self.XYSTITCH_MODES:
            self.xystitch_cb.addItem(label)
        model = self.xystitch_cb.model()

        def disable(mode, why):
            index = [m for _label, m in self.XYSTITCH_MODES].index(mode)
            model.item(index).setEnabled(False)
            self.xystitch_cb.setItemData(index, why, Qt.ToolTipRole)

        try:
            xy_job = xystitch.find_xy_job()
        except ValueError as e:
            xy_job = None
            self.ac.log(f"xystitch local: ERROR: {e}")
        if xy_job:
            self.ac.log(f"xystitch local: available ({xy_job})")
        else:
            disable("local",
                    "xy-job not found. Install xystitch or set xystitch.job_cli")
        why = xystitch.remote_unavailable_reason()
        if why:
            if xystitch.remote_config():
                self.ac.log(f"xystitch remote: ERROR: {why}")
            disable("remote", why)
        else:
            self.ac.log("xystitch remote: available (%s)" %
                        (xystitch.remote_config()["url"], ))
        layout.addWidget(self.xystitch_cb)
        layout.addStretch()
        return layout

    def xystitch_mode(self):
        return self.XYSTITCH_MODES[self.xystitch_cb.currentIndex()][1]

    def set_xystitch_mode(self, mode):
        modes = [m for _label, m in self.XYSTITCH_MODES]
        if mode not in modes:
            return
        index = modes.index(mode)
        # Not available (anymore): stay off
        if self.xystitch_cb.model().item(index).isEnabled():
            self.xystitch_cb.setCurrentIndex(index)

    def getNameJ(self):
        return {
            "dt_prefix": True,
            "user_basename": str(self.scan_name_le.text()),
        }

    def scan_progress(self, state):
        if state["type"] == "begin":
            self.progress_bar.setMinimum(0)
            self.progress_bar.setMaximum(state["images_to_capture"])
            self.progress_bar.setValue(0)
            self.eta_l.setText("ETA: estimating")
        elif state["type"] == "image":
            self.progress_bar.setValue(state["images_captured"])
            progress = self.ac.scan_runner.progress_ts() or {}
            self.eta_l.setText(format_eta(progress.get("remaining_time")))

    def scan_running_changed(self, running):
        self.go_pause_pb.setText("Pause" if running else "Scan")
        if not running:
            self.eta_l.setText("")

    def afgo(self, planner_widget):
        # Corner autofocus is part of the scan: reserve until the scan starts
        try:
            op = self.ac.operations.reserve("scan", "A scan is starting")
        except OperationBusy as e:
            self.ac.log(str(e))
            return
        # Keyboard / joystick jogs aren't admitted: drop them like a scan does
        self.ac.motion_thread.jog_enable(False)

        def offload(ac):
            # Corner widgets live in the GUI thread
            def gui_call(emit, **kwargs):
                done = threading.Event()
                emit(done=done, **kwargs)
                done.wait()

            def autofocus():
                self.ac.image_processing_thread.auto_focus(
                    objective_config=self.ac.objective_config(), block=True)

            try:
                xy3p.autofocus_corners_then(
                    self.ac.microscope,
                    go_corner=lambda corner_name: gui_call(
                        planner_widget.emit_go_corner,
                        corner_name=corner_name),
                    autofocus=autofocus,
                    set_corner=lambda corner_name: gui_call(
                        planner_widget.emit_click_corner,
                        corner_name=corner_name),
                    then=lambda: gui_call(
                        self.panorama.emit_go_current_pconfig, parent=op),
                    corner_names=planner_widget.af_corners(),
                    hold=camera_hold(self.ac))
            finally:
                op.release()
                # A started scan re-enables jogging when done
                if not self.ac.scan_runner.is_running():
                    self.ac.motion_thread.jog_enable(True)

        try:
            self.ac.task_thread.offload(offload)
        except BaseException:
            op.release()
            self.ac.motion_thread.jog_enable(True)
            raise

    def go_pause_clicked(self):
        # CNC already running? pause/continue
        scan = self.ac.scan
        if scan.is_running():
            # Pause
            if scan.is_paused():
                self.go_pause_pb.setText("Pause")
                scan.unpause()
            else:
                self.go_pause_pb.setText("Continue")
                scan.pause()
        # Go go go!
        else:
            die_mode = self.panorama.die_mode()
            if not self.scan_ready(die_mode):
                return
            if not self.confirm_scan(die_mode):
                return
            self.start_scan(die_mode)

    def scan_autofocus(self, die_mode):
        # Find die already focused the corners
        return self.autofocus_cb.isChecked() and not die_mode

    def scan_ready(self, die_mode):
        """
        Can a scan start now? Tells the user why not
        die_mode: scan the corners found by Find die
        """
        if not self.ac.is_idle():
            return False
        if die_mode and not self.panorama.die_setup_widget.corners_ready():
            QMessageBox.warning(
                self, "Find die first",
                "Die mode scans the corners found by Find die."
                " Run Find die first (again after changing objective)"
                " or use the XY3P tab")
            return False
        return True

    def confirm_scan(self, die_mode, find_first=False, find_exposure=False):
        """
        "Start scan?" with the scan / post processing settings
        find_first: Find die runs first (Die mode Find + Scan)
        find_exposure: ... and samples / locks the exposure
        Returns True if confirmed
        """
        autofocus = self.scan_autofocus(die_mode)
        # Scans of a Find die result lock its exposure
        lock = None if find_first else self.panorama.exposure_lock(die_mode)
        locked = find_first or lock is not None
        auto_exposure = self.ac.auto_exposure_enabled() and not locked
        auto_color = self.ac.auto_color_enabled()
        auto_color = False
        mb_type = QMessageBox.question

        warning = ""
        if auto_exposure or auto_color:
            warning = f"\n\nWARNING: you have automatic exposure ({auto_exposure}) and/or color correction ({auto_color}) enabled. This will lead to an inconsistent capture"
            mb_type = QMessageBox.warning

        if find_first:
            warning += "\n\nDie corners: Find die runs first, then the scan starts"
        elif die_mode:
            level, text = self.panorama.die_setup_widget.freshness()
            if level in ("warn", "bad"):
                warning += "\n\nWARNING: " + text
                mb_type = QMessageBox.warning
            else:
                warning += "\n\nDie corners: " + text

        if find_first and find_exposure:
            warning += "\nExposure: sampled across the die by Find die, then fixed (auto exposure off for the scan)"
        elif find_first:
            warning += "\nExposure: current value, fixed by Find die (auto exposure off for the scan)"
        elif locked:
            warning += f"\nExposure: {lock}, fixed by Find die (auto exposure off for the scan)"
        if locked:
            if self.ac.auto_color_enabled():
                warning += "\nWARNING: auto white balance is on: colors may vary between images"
                mb_type = QMessageBox.warning

        scan_settings = "Scan settings:"
        if die_mode:
            scan_settings += "\nAutofocus corners: done by Find die"
        else:
            scan_settings += "\nAutofocus corners: %s" % (autofocus, )
        for summary in self.ac.scan.settings_summaries:
            for line in summary():
                scan_settings += "\n" + line

        if self.stitch_gb.isChecked():
            post_settings = "Post processing (stitching) settings:"
            ippj = {}
            self.update_ippj(ippj)
            post_settings += "\nFocus stacks: %s" % (stackers.title(
                ippj["stack_plugin"]), )
            post_settings += "\nFiji stitch: %s" % (ippj["fiji_stitch"], )
            post_settings += "\nxystitch: %s" % (ippj["xystitch"] or "off", )
            post_settings += "\nKeeping intermediate files: %s" % (
                ippj["keep_intermediates"], )
            if ippj["write_html_viewer"]:
                post_settings += "\nWriting overview as HTML index"
            if ippj["write_quick_pano"]:
                post_settings += "\nWriting overview as quick image stitch"
            if ippj["write_snapshot_grid"]:
                post_settings += "\nWriting overview as grid image"
        else:
            post_settings = "Post processing (stitching) disabled"

        ret = mb_type(
            self, "Start scan?", "Start scan?%s\n\n%s\n\n%s" %
            (warning, scan_settings, post_settings),
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel)
        return ret == QMessageBox.Yes

    def start_scan(self, die_mode):
        """
        Start the confirmed scan (see scan_ready() / confirm_scan())
        die_mode: the XY3P corners found by Find die, whatever tab is shown
        """
        if self.scan_autofocus(die_mode):
            self.afgo(self.panorama.active_planner_widget())
        elif die_mode:
            self.panorama.go_current_pconfig(
                planner=self.panorama.planner_widget_xy3p)
        else:
            self.panorama.go_current_pconfig()

    def ippj(self):
        ret = {}
        self.update_ippj(ret)
        return ret

    def plugin_engines(self):
        return [
            name for name, cb in self.stitch_engine_cbs.items()
            if cb.isChecked()
        ]

    def update_ippj(self, ippj):
        ippj["stack_plugin"] = self.stacker_cb.currentData()
        ippj["fiji_stitch"] = self.fiji_stitch_cb.isChecked()
        ippj["xystitch"] = self.xystitch_mode()
        ippj["stitch_engines"] = self.plugin_engines()
        ippj["write_html_viewer"] = self.html_cb.isChecked()
        ippj["write_quick_pano"] = self.quick_stitch_cb.isChecked()
        ippj["write_snapshot_grid"] = self.snapshot_grid_cb.isChecked()
        ippj["keep_intermediates"] = self.keep_intermediate_cb.isChecked()

    def _update_pconfig(self, pconfig):
        # Serialized into process_scan.py CLI option
        ippj = pconfig.setdefault("ipp", {})
        self.update_ippj(ippj)
        # Was the scan marked for stitching? See uscope/stitch.py
        ippj["post_process"] = self.stitch_gb.isChecked()

    def _cache_save(self, cachej):
        # Shared with ImagingTaskWidget
        cachej.setdefault("imaging", {}).update({
            "scan_file_name": str(self.scan_name_le.text()),
            "stitch": self.stitch_gb.isChecked(),
            "stack_plugin": self.stacker_cb.currentData(),
            "fiji_stitch": self.fiji_stitch_cb.isChecked(),
            "xystitch": self.xystitch_mode(),
            "stitch_engines": self.plugin_engines(),
            "autofocus": self.autofocus_cb.isChecked(),
            "keep_intermediate": self.keep_intermediate_cb.isChecked(),
            "html": self.html_cb.isChecked(),
            "quick_stitch": self.quick_stitch_cb.isChecked(),
            "snapshot_grid": self.snapshot_grid_cb.isChecked(),
        })

    def _cache_load(self, cachej):
        j = cachej.get("imaging", {})
        # Snapshots and scans used to share the file name
        self.scan_name_le.setText(
            j.get("scan_file_name", j.get("file_name", "unknown")))
        self.stitch_gb.setChecked(j.get("stitch", True))
        self.set_stacker(j.get("stack_plugin"))
        if self.fiji_stitch_cb.isEnabled():
            self.fiji_stitch_cb.setChecked(j.get("fiji_stitch", False))
        self.set_xystitch_mode(j.get("xystitch", None))
        for name, cb in self.stitch_engine_cbs.items():
            if cb.isEnabled():
                cb.setChecked(name in j.get("stitch_engines", []))
        self.autofocus_cb.setChecked(
            j.get("autofocus", self.ac.microscope.has_z()))
        self.keep_intermediate_cb.setChecked(j.get("keep_intermediate", True))
        self.html_cb.setChecked(j.get("html", False))
        self.quick_stitch_cb.setChecked(j.get("quick_stitch", False))
        self.snapshot_grid_cb.setChecked(j.get("snapshot_grid", False))


class ImagingTaskWidget(AWidget):
    """
    Snapshot / video record controls: ac.snapshot_widget
    Owned by the main window so any tab can place it (Snapshots does)
    Panorama scan controls are PanoramaScanWidget
    """
    snapshotDone = pyqtSignal()

    def __init__(self, ac, aname=None, parent=None):
        super().__init__(ac=ac, aname=aname, parent=parent)
        self.imaging_config = None
        self._save_extension = None
        self.taking_snapshot = False
        self.ac.register_busy_source(
            lambda: "Wait for snapshot to complete before CNC'ing"
            if self.taking_snapshot else None)
        self.snapshotDone.connect(self.snapshot_done)
        self.ac.takeSnapshot.connect(self.take_snapshot)
        self.ac.scan.runningChanged.connect(self.scan_running_changed)
        self.capture_mode = "composite"
        self.video_record_widget = VideoRecordWidget(
            ac=ac,
            filename_base=self.video_fn,
            aname="video_record",
            parent=self)

    def _initUI(self):
        def getNameLayout():
            hl = QHBoxLayout()
            hl.addWidget(QLabel("File name"))

            self.job_name_le = QLineEdit("unknown")
            self.snapshot_suffix_cb = QComboBox()
            self.snapshot_suffix_cb_map = {
                0: ".jpg",
                1: ".tif",
            }
            self.snapshot_suffix_cb.addItem(".jpg")
            self.snapshot_suffix_cb.addItem(".tif")

            self.snapshot_suffix_cb.setSizePolicy(
                QSizePolicy(QSizePolicy.Minimum, QSizePolicy.Minimum))

            hl.addWidget(self.job_name_le)
            hl.addWidget(self.snapshot_suffix_cb)
            self.snapshot_suffix_cb.currentIndexChanged.connect(
                self.update_save_extension)
            return hl

        layout = QVBoxLayout()

        layout.addLayout(getNameLayout())
        self.add_scalebar_cb = QCheckBox("Add scalebar")
        self.add_scalebar_cb.stateChanged.connect(self.update_imaging_config)
        layout.addWidget(self.add_scalebar_cb)

        self.snapshot_pb = QPushButton("Snapshot")
        self.snapshot_pb.setIcon(QIcon(config.GUI.icon_files["camera"]))
        self.snapshot_pb.clicked.connect(self.take_snapshot)
        layout.addWidget(self.snapshot_pb)
        layout.addWidget(self.video_record_widget)

        gb = QGroupBox()
        gb.setLayout(layout)

        layoutW = QVBoxLayout()
        layoutW.addWidget(gb)
        self.setLayout(layoutW)

    def snapshot_options(self, save_filename):
        return snapshot_processing_options(
            self.ac.usc,
            save_filename=save_filename,
            add_scalebar=self.imaging_config.get("add_scalebar", False),
            qr_regex=config.bc.qr_regex())

    def take_snapshot(self):
        # joystick can stack up events
        if not self.snapshot_pb.isEnabled():
            self.ac.log(
                "Snapshot already requested. Please wait before requesting another"
            )
            return

        if not self.ac.is_idle():
            return
        # Disable until snapshot is completed
        self.snapshot_pb.setEnabled(False)
        self.taking_snapshot = True

        options = self.snapshot_options(self.snapshot_fn())

        def offload(ac):
            try:
                capim = capture_snapshot(self.ac.microscope,
                                         options,
                                         mode=self.capture_mode)

                data = {
                    "image": capim.image,
                    "captured_image": capim,
                    "objective_config": capim.meta["objective_config"]
                }
                self.ac.snapshotCaptured.emit(data)
            finally:
                self.snapshotDone.emit()

        self.ac.task_thread.offload(offload)

    def scan_running_changed(self, running):
        self.snapshot_pb.setEnabled(not running)

    def snapshot_done(self):
        self.snapshot_pb.setEnabled(True)
        self.taking_snapshot = False

    def save_extension(self):
        # ex: .jpg, .tif
        return self._save_extension

    def update_save_extension(self):
        self._save_extension = self.snapshot_suffix_cb_map[
            self.snapshot_suffix_cb.currentIndex()]

    def snapshot_fn(self):
        return snapshot_fn(user=str(self.job_name_le.text()),
                           extension=self.save_extension(),
                           parent=self.ac.usc.app("argus").snapshot_dir())

    def video_fn(self, extension):
        return snapshot_fn(user=str(self.job_name_le.text()),
                           extension=extension,
                           parent=self.ac.usc.app("argus").snapshot_dir())

    def _post_ui_init(self):
        self.update_save_extension()
        snapshot_dir = self.ac.usc.app("argus").snapshot_dir()
        if not os.path.isdir(snapshot_dir):
            self.ac.log('Snapshot dir %s does not exist' % snapshot_dir)
            if os.path.exists(snapshot_dir):
                raise Exception("Snapshot directory is not accessible")
            os.mkdir(snapshot_dir)
            self.ac.log('Snapshot dir %s created' % snapshot_dir)

        self.update_imaging_config()

    def _update_pconfig(self, pconfig):
        imagerj = pconfig.setdefault("imager", {})
        imagerj["save_extension"] = self.save_extension()
        imagerj["save_quality"] = self.ac.usc.imager.save_quality()

    def _cache_save(self, cachej):
        # Shared with PanoramaScanWidget
        cachej.setdefault("imaging", {}).update({
            "file_name": str(self.job_name_le.text()),
            "extension": self.snapshot_suffix_cb.currentIndex(),
            "add_scalebar": self.add_scalebar_cb.isChecked(),
        })

    def _cache_load(self, cachej):
        j = cachej.get("imaging", {})
        self.job_name_le.setText(j.get("file_name", "unknown"))
        self.snapshot_suffix_cb.setCurrentIndex(j.get("extension", 0))
        self.add_scalebar_cb.setChecked(j.get("add_scalebar", False))

    def update_imaging_config(self):
        self.imaging_config = {
            "add_scalebar": self.add_scalebar_cb.isChecked(),
        }


class MainTab(ArgusTab):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.objective_widget = ObjectiveWidget(ac=self.ac,
                                                aname="objective",
                                                parent=self)
        self.camera_resolution_widget = CameraResolutionWidget(
            ac=self.ac, aname="camera_resolution", parent=self)
        self.ac.scan.runningChanged.connect(
            lambda running: self.camera_resolution_widget.set_busy(
                "scan", running))

        self.motion_widget = MotionWidget(ac=self.ac,
                                          log=self.ac.log,
                                          aname="motion",
                                          parent=self)

    def _initUI(self):
        def left_layout():
            layout = QVBoxLayout()
            layout.addWidget(self.objective_widget)
            layout.addWidget(self.camera_resolution_widget)
            layout.addWidget(self.motion_widget)
            layout.addWidget(self.ac.log_widget, 1)

            widget = QWidget()
            widget.setLayout(layout)
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.NoFrame)
            scroll.setWidget(widget)
            return scroll

        layout = QHBoxLayout()
        layout.addWidget(left_layout())
        self.setLayout(layout)

    def create_menus(self, mw):
        self.expert = False
        self.advanced_objective_action = QAction("Advanced objective",
                                                 mw,
                                                 checkable=True)
        mw.videoMenu.addAction(self.advanced_objective_action)
        self.advanced_objective_action.triggered.connect(self.update_advanced)
        self.advanced_movement_action = QAction("Advanced movement",
                                                mw,
                                                checkable=True)
        mw.motionMenu.addAction(self.advanced_movement_action)
        self.advanced_movement_action.triggered.connect(self.update_advanced)

    def set_expert_view(self, expert):
        self.expert = expert
        self.camera_resolution_widget.show_advanced(expert)
        self.advanced_objective_action.setVisible(expert)
        self.advanced_movement_action.setVisible(expert)
        self.update_advanced()

    def update_advanced(self):
        self.objective_widget.show_advanced(
            self.expert and self.advanced_objective_action.isChecked())
        self.motion_widget.show_advanced_movement(
            self.expert and self.advanced_movement_action.isChecked())

    def _cache_save(self, cachej):
        j = cachej.setdefault("main_window", {})
        j["display_advanced_movement"] = (
            self.advanced_movement_action.isChecked())
        j["display_advanced_objective"] = (
            self.advanced_objective_action.isChecked())

    def _cache_load(self, cachej):
        j = cachej.get("main_window", {})
        self.advanced_movement_action.setChecked(
            j.get("display_advanced_movement", False))
        self.advanced_objective_action.setChecked(
            j.get("display_advanced_objective", False))
        self.update_advanced()

    def _post_ui_init(self):
        snapshot_widget = self.ac.snapshot_widget
        if snapshot_widget:
            snapshot_widget.video_record_widget.recordingChanged.connect(
                lambda recording: self.camera_resolution_widget.set_busy(
                    "recording", recording))


class PanoramaTab(ArgusTab):
    """
    Panoramic (XY tiled) scan setup and run
    """
    go_current_pconfig_signal = pyqtSignal(tuple)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.scan_widget = PanoramaScanWidget(ac=self.ac,
                                              panorama=self,
                                              aname="scan",
                                              parent=self)

        # Labels: in the group's tab bar, see group_pages()
        self.planner_widget_tabs = QStackedWidget()
        self.planner_widget_xy2p = XYPlanner2PWidget(
            ac=self.ac,
            scan_widget=self.scan_widget,
            aname="XY2P",
            parent=self)
        self.planner_widget_xy3p = XYPlanner3PWidget(
            ac=self.ac,
            scan_widget=self.scan_widget,
            aname="XY3P",
            parent=self)
        self.die_setup_widget = DieSetupWidget(
            ac=self.ac,
            xy3p_corners=self.planner_widget_xy3p.peek_corners,
            scan_widget=self.scan_widget,
            aname="die_setup",
            parent=self)
        # Make XY3P default since its more widely used
        self.planner_pages = {
            "XY3P": self.planner_widget_xy3p,
            "XY2P": self.planner_widget_xy2p,
            "Die": self.die_setup_widget,
        }
        for widget in self.planner_pages.values():
            self.planner_widget_tabs.addWidget(widget)
        self.planner_widget_tabs.currentChanged.connect(
            lambda _index: self.groupPageChanged.emit(self.current_group_page()))

        self.go_current_pconfig_signal.connect(self.go_current_pconfig_slot)
        self.ac.scan.planner = self
        # Scripts (ScriptingPlugin.planner_set_xy3p_corners())
        self.ac.setPlannerXY3PCorners.connect(self.set_xy3p_corners)

    def _initUI(self):
        layout = QVBoxLayout()
        layout.addWidget(self.planner_widget_tabs)
        layout.addWidget(self.scan_widget)
        layout.addStretch()

        # Too tall for some screens: scroll so the main window can still maximize
        widget = QWidget()
        widget.setLayout(layout)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(widget)
        top = QVBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.addWidget(scroll)
        self.setLayout(top)

    def group_pages(self):
        return list(self.planner_pages)

    def current_group_page(self):
        current = self.planner_widget_tabs.currentWidget()
        for page, widget in self.planner_pages.items():
            if widget is current:
                return page

    def show_group_page(self, page):
        self.planner_widget_tabs.setCurrentWidget(self.planner_pages[page])

    def _post_ui_init(self):
        self.planner_widget_tabs.currentChanged.connect(
            self.planner_tab_changed)
        self.planner_tab_changed()

    def go_current_pconfig(self, callback_done=None, parent=None,
                           planner=None):
        """
        parent: reservation the caller holds for this scan (see ScanService.run())
        planner: planner widget to scan, default active_planner_widget()
        """
        if planner is None:
            planner = self.active_planner_widget()
        planner_hconfig = planner.get_current_planner_hconfig()
        if planner_hconfig is None:
            self.ac.log("Failed to get scan config :(")
            return
        # Leave image controls at current value when not batching?
        # Should be a nop but better to just leave alone
        del planner_hconfig["pconfig"]["imager"]["properties"]
        if planner is self.planner_widget_xy3p:
            lock = self.die_setup_widget.exposure_lock()
            if lock is not None:
                planner_hconfig["pconfig"]["imager"]["lock_exposure"] = lock
        if callback_done:
            planner_hconfig["callback_done"] = callback_done
        self.ac.scan.run([planner_hconfig], parent=parent)

    def exposure_lock(self, die_mode=False):
        """
        Find die's exposure lock if the scan is of its corners, else None
        die_mode: scan of the XY3P corners whatever tab is shown
        """
        if not die_mode and self.active_planner_widget(
        ) is not self.planner_widget_xy3p:
            return None
        return self.die_setup_widget.exposure_lock()

    def emit_go_current_pconfig(self, callback_done=None, parent=None,
                                done=None):
        """
        done: threading.Event set once the scan was started or refused
        """
        self.go_current_pconfig_signal.emit((callback_done, parent, done))

    def go_current_pconfig_slot(self, args):
        callback_done, parent, done = args
        try:
            self.go_current_pconfig(callback_done=callback_done,
                                    parent=parent)
        finally:
            if done:
                done.set()

    def die_mode(self):
        return self.planner_widget_tabs.currentWidget(
        ) is self.die_setup_widget

    def planner_tab_changed(self, _index=None):
        # Die mode scans with the settings from the XY3P tab
        self.scan_widget.name_w.setVisible(not self.die_mode())
        self.scan_widget.controls_w.setVisible(not self.die_mode())
        # QStackedWidget is as tall as its tallest page otherwise (Die: log)
        current = self.planner_widget_tabs.currentWidget()
        for i in range(self.planner_widget_tabs.count()):
            page = self.planner_widget_tabs.widget(i)
            policy = (QSizePolicy.Preferred
                      if page is current else QSizePolicy.Ignored)
            page.setSizePolicy(policy, policy)
            page.updateGeometry()
        self.planner_widget_tabs.updateGeometry()

    def active_planner_widget(self):
        # Die mode scans the XY3P corners it found
        if self.die_mode():
            return self.planner_widget_xy3p
        return self.planner_widget_tabs.currentWidget()

    def set_xy3p_corners(self, corners):
        self.planner_widget_xy3p.set_corners(corners)
        # Keep the Die tab result visible
        if not self.die_setup_widget.running:
            self.planner_widget_tabs.setCurrentWidget(self.planner_widget_xy3p)

    def set_xy2p_corners(self, corners):
        self.planner_widget_xy2p.set_corners(corners)
        self.planner_widget_tabs.setCurrentWidget(self.planner_widget_xy2p)

    def _cache_save(self, cachej):
        cachej["panorama"] = {
            "planner_tab": self.planner_widget_tabs.currentIndex(),
        }
        cachej.setdefault("main_window", {})["display_limits"] = (
            self.display_limits_action.isChecked())

    def _cache_load(self, cachej):
        # Was under "main" before panorama got its own tab
        j = cachej.get("panorama") or cachej.get("main", {})
        planner = j.get("planner_tab")
        if planner is not None:
            self.planner_widget_tabs.setCurrentIndex(planner)
        self.display_limits_action.setChecked(
            cachej.get("main_window", {}).get("display_limits",
                                              config.bc.dev_mode()))
        self.display_limits_triggered()

    def create_menus(self, mw):
        # Adds a lot of clutter
        self.display_limits_action = QAction("Limit display",
                                             mw,
                                             checkable=True)
        mw.motionMenu.addAction(self.display_limits_action)
        self.display_limits_action.setChecked(config.bc.dev_mode())
        self.display_limits_action.triggered.connect(
            self.display_limits_triggered)

    def display_limits_triggered(self):
        self.show_minmax(self.display_limits_action.isChecked())

    def show_minmax(self, visible):
        self.planner_widget_xy2p.show_minmax(visible)
        self.planner_widget_xy3p.show_minmax(visible)


class ImagerTab(ArgusTab):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._hdr_pconfig = None
        self._hdr_checked = None
        self.stabilization_widget = StabilizationWidget(ac=self.ac,
                                                        aname="stabilization",
                                                        parent=self)
        self.stacking_widget = None
        if self.ac.microscope.has_z():
            self.stacking_widget = StackingWidget(ac=self.ac,
                                                  aname="stacking",
                                                  parent=self)
        self.ac.register_capture_modifier("hdr", self.hdr_pconfig)
        self.ac.register_capture_modifier("stacker", self.stacker_pconfig)
        self.ac.register_capture_modifier("stabilization",
                                          self.image_stabilization_pconfig)
        self.ac.scan.settings_summaries.append(self.scan_settings_summary)

    def _initUI(self):
        # Most of the layout is filled in from the ControlScroll
        self.layout = QVBoxLayout()

        def hdr_widget():
            layout = QGridLayout()
            row = 0

            layout.addWidget(QLabel("HDR exposure sequence (csv in us)"), row,
                             0)
            self.hdr_le = QLineEdit("")
            layout.addWidget(self.hdr_le, row, 1)
            row += 1

            layout.addWidget(QLabel("Auto-HDR?"), row, 0)
            self.hdr_auto = QCheckBox()
            layout.addWidget(self.hdr_auto, row, 1)
            row += 1

            layout.addWidget(QLabel("+/- stops"), row, 0)
            self.hdr_auto_stops = QLineEdit("1")
            layout.addWidget(self.hdr_auto_stops, row, 1)
            row += 1

            layout.addWidget(QLabel("Stops per exposure"), row, 0)
            self.hdr_auto_stops_per = QLineEdit("2")
            layout.addWidget(self.hdr_auto_stops_per, row, 1)
            row += 1

            layout.setRowStretch(row, 1)
            widget = QWidget()
            widget.setLayout(layout)
            return widget

        def advanced_widget():
            layout = QGridLayout()
            row = 0

            self.roi_cb = QCheckBox("Enable camera ROI")
            self.roi_cb.setToolTip(
                "Crop to the usable sensor area (imager.crop_fractions). "
                "Off: full sensor. Not saved: on at startup")
            layout.addWidget(self.roi_cb, row, 0)
            self.roi_l = QLabel("")
            layout.addWidget(self.roi_l, row, 1)
            row += 1

            layout.setRowStretch(row, 1)
            layout.setColumnStretch(1, 1)
            widget = QWidget()
            widget.setLayout(layout)
            return widget

        self.capture_tabs = QTabWidget()
        self.capture_tabs.addTab(hdr_widget(), "HDR")
        if self.stacking_widget:
            self.capture_tabs.addTab(self.stacking_widget, "Stacking")
        self.capture_tabs.addTab(self.stabilization_widget, "Stabilization")
        # Expert view only, see show_advanced()
        self.advanced_widget = advanced_widget()
        self.capture_tabs.addTab(self.advanced_widget, "Advanced")
        self.capture_tabs.setSizePolicy(QSizePolicy.Preferred,
                                        QSizePolicy.Maximum)
        self.layout.addWidget(self.capture_tabs)
        self.layout.addWidget(self.ac.control_scroll)

        self.setLayout(self.layout)

    def _post_ui_init(self):
        self.roi_cb.toggled.connect(self.roi_toggled)
        # Also follows calibrations that temporarily disable the ROI
        self.ac.imageGeometryChanged.connect(self.refresh_roi)
        self.refresh_roi()

    def set_expert_view(self, expert):
        self.show_advanced(expert)

    def show_advanced(self, visible):
        index = self.capture_tabs.indexOf(self.advanced_widget)
        if visible and index < 0:
            self.capture_tabs.addTab(self.advanced_widget, "Advanced")
        elif not visible and index >= 0:
            self.capture_tabs.removeTab(index)

    def roi_toggled(self, checked):
        try:
            self.ac.set_crop_enabled(checked)
        except Exception as e:
            self.ac.log("Failed to %s camera ROI: %s" %
                        ("enable" if checked else "disable", e))
        else:
            if not checked:
                self.ac.log("Camera ROI disabled: capturing the full sensor")
        # Also snaps back on failure
        self.refresh_roi()

    def refresh_roi(self):
        usc_imager = self.ac.usc.imager
        configured = usc_imager.crop_fractions() is not None
        self.roi_cb.blockSignals(True)
        try:
            self.roi_cb.setChecked(usc_imager.crop_enabled)
        finally:
            self.roi_cb.blockSignals(False)
        # Leave enabled if off so it can always be turned back on
        self.roi_cb.setEnabled(configured or not usc_imager.crop_enabled)
        if not configured:
            self.roi_l.setText("No crop configured")
        elif usc_imager.crop_enabled:
            self.roi_l.setText("%u x %u of %u x %u" %
                               (usc_imager.cropped_wh() + usc_imager.raw_wh()))
        else:
            self.roi_l.setText("Full sensor %u x %u" % usc_imager.raw_wh())

    def _poll_misc(self):
        auto = self.hdr_auto.isChecked()
        self.hdr_auto_stops.setReadOnly(not auto)
        self.hdr_auto_stops_per.setReadOnly(not auto)
        if auto:
            try:
                # val = self.ac.imager.get_property(self.exposure_property)
                val = self.ac.get_exposure()
                if val is None:
                    return None
                hdr_seq = hdr_exposure_sequence(
                    val, int(self.hdr_auto_stops.text()),
                    float(self.hdr_auto_stops_per.text()))
                le_str = format_exposure_csv(hdr_seq)
                if le_str != self.hdr_le.text():
                    self.hdr_le.setText(le_str)
            except ValueError:
                return

        try:
            # Update cache for snapshot engine
            self._update_pconfig({})
        except ValueError:
            pass

    def scan_settings_summary(self):
        ret = []
        if self.image_stacking_enabled():
            pm_n = self.image_stacking_pm_n()
            ret.append(
                "Focus stacking enabled (+/- %u images => %u per stack)" %
                (pm_n, pm_n * 2 + 1))
            if self.stack_drift_correction_enabled():
                ret.append("Focus stacking drift correction enabled")
        stabilization = self.stabilization_widget
        if stabilization.image_stablization_enabled():
            ret.append("Image stabilization enabled (n=%u)" %
                       (stabilization.get_image_stablization(), ))
        return ret

    def hdr_pconfig(self):
        return self._hdr_pconfig

    def image_stabilization_pconfig(self):
        return self.stabilization_widget.image_stabilization_pconfig()

    def stacker_pconfig(self):
        if not self.stacking_widget:
            return None
        return self.stacking_widget.stacker_pconfig()

    def image_stacking_enabled(self):
        return bool(self.stacking_widget
                    and self.stacking_widget.image_stacking_enabled())

    def image_stacking_pm_n(self):
        return self.stacking_widget.image_stacking_pm_n()

    def stack_drift_correction_enabled(self):
        return bool(self.stacking_widget
                    and self.stacking_widget.drift_correction_enabled())

    def check_hdr_resolution(self, properties_list):
        """
        Warn if the camera can't distinguish the requested exposures
        """
        disp = self.ac.get_exposure_disp_property()
        vals = [x[disp] for x in properties_list]
        if vals == self._hdr_checked:
            return
        self._hdr_checked = vals
        prop = self.ac.imager_properties.disp2prop.get(disp, {})
        if prop.get("type") == "int":
            vals = [int(round(x)) for x in vals]
        if len(set(vals)) != len(vals):
            self.ac.log(
                "WARNING: HDR exposures %s are not distinct at camera resolution. Increase exposure or stops per exposure"
                % (",".join(str(x) for x in vals), ))

    def update_pconfig_hdr(self, pconfig):
        raw = str(self.hdr_le.text()).strip()
        if not raw:
            self._hdr_pconfig = None
            return

        try:
            # XXX: consider gain as well
            properties_list = []
            for val in [float(x) for x in raw.split(",")]:
                properties_list.append(
                    {self.ac.get_exposure_disp_property(): val})
        except ValueError:
            self.ac.log("Invalid HDR exposure value")
            raise
        self.check_hdr_resolution(properties_list)
        ret = {
            "properties_list": properties_list,
            # this is probably a good approximation for now
            "tsettle": self.ac.usc.kinematics.tsettle_hdr()
        }
        self._hdr_pconfig = ret
        pconfig.setdefault("imager", {})["hdr"] = ret

    def _update_pconfig(self, pconfig):
        pconfig.setdefault("imager",
                           {})["properties"] = self.ac.imager.get_properties()
        self.update_pconfig_hdr(pconfig)

    def _cache_save(self, cachej):
        cachej["imager"] = {
            "hdr_le": str(self.hdr_le.text()),
        }

    def _cache_load(self, cachej):
        j = cachej.get("imager", {})
        self.hdr_le.setText(j.get("hdr_le", ""))
