#!/usr/bin/env -S uv run

# Load Matplotlib before Qt and GStreamer. Mixing uv-managed Matplotlib with
# distribution-provided native GUI bindings is sensitive to initialization
# order and can otherwise abort while importing pyplot.
# Plots are only saved to files. A GUI backend (gtk4agg is the default here)
# loads GTK 4 next to Qt's GTK 3 and aborts the process
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: F401,E402

from uscope.gui.gstwidget import gstwidget_main
from uscope.util import add_bool_arg
from uscope.gui.widgets import AMainWindow
from uscope import config
from uscope import app_log
from uscope import stitch_queue
from uscope.gui.input_widget import InputWidget

from PyQt5 import Qt
from PyQt5.QtGui import *
from PyQt5.QtCore import *
from PyQt5.QtWidgets import *

import copy
import traceback
import threading

from uscope.gui.common import ArgusCommon, error

from uscope.gui.widgets import TabGroup, TopWidget
from uscope.gui.imaging import ImagingTaskWidget
from uscope.gui.scripting import ScriptingTab
from uscope.gui import plugins as gui_plugins
from uscope.instrument_db import InstrumentDB, default_script_dirs


# Can't save a dict like {(1, 2): "a"}
def tupledict_to_json(j):
    # {(1, 2): "a"} => [((1, 2), "a")]
    return [(k, v) for k, v in j.items()]


def json_to_tupledict(j):
    # [((1, 2), "a")] => {(1, 2): "a"}
    return dict([(tuple(k), v) for k, v in j])


class ArgusOptionsWindow(QWidget):
    def __init__(self, mw, parent=None):
        super().__init__(parent=parent)
        self.mw = mw
        self.ac = self.mw.ac
        # self.motion_damper = None
        self.initUI()

    def initUI(self):
        layout = QVBoxLayout()

        def motion_gb():
            layout = QGridLayout()
            row = 0

            layout.addWidget(
                QLabel("Motion damper (default 1.0 => full speed)"), row, 0)
            self.motion_damper_le = QLineEdit("")
            self.motion_damper_le.returnPressed.connect(
                self.motion_damper_le_return)
            layout.addWidget(self.motion_damper_le, row, 1)
            row += 1

            gb = QGroupBox("Motion")
            gb.setLayout(layout)

            return gb

        def joystick_gb():
            layout = QVBoxLayout()

            self.joystick_iw = None
            if self.ac.microscope.joystick is None:
                layout.addWidget(QLabel("None"))
            else:
                self.joystick_iw = InputWidget(
                    return_pressed=self.joystick_return)
                iconfig = {}
                joystick_config = self.ac.microscope.joystick.config.get_user_config(
                )
                for function_name, function_val in joystick_config.items():
                    for k, v in function_val.items():
                        label = "%s.%s (default %s)" % (function_name, k,
                                                        v.get("default"))
                        iconfig[label] = {
                            "key": (function_name, k),
                            # better to be none by default
                            # "default": v.get("default"),
                            "type": float,
                            "empty_as_none": True,
                            "widget": "QLineEdit",
                        }
                self.joystick_iw.configure(iconfig)
                layout.addWidget(self.joystick_iw)

            gb = QGroupBox("Joystick")
            gb.setLayout(layout)

            return gb

        layout.addWidget(motion_gb())
        layout.addWidget(joystick_gb())
        layout.addStretch()
        general = QWidget()
        general.setLayout(layout)

        self.tabs = QTabWidget()
        self.tabs.addTab(general, "General")
        for plugin, tab in self.mw.plugin_tabs:
            if plugin.placement == gui_plugins.OPTIONS:
                self.tabs.addTab(tab, plugin.title)
        top = QVBoxLayout()
        top.addWidget(self.tabs)
        self.setLayout(top)
        self.setWindowTitle("Advanced options")
        self.resize(1100, 700)

    def motion_damper_le_return(self, lazy=False):
        s = str(self.motion_damper_le.text()).strip()
        if s:
            try:
                motion_damper = float(s)
            except ValueError:
                self.ac.log("Failed to parse motion damper scalar")
                return
            if motion_damper <= 0 or motion_damper > 1.0:
                self.ac.log(
                    f"Require motion damper 0 < {motion_damper} <= 1.0")
                return
        else:
            if lazy:
                return
            motion_damper = 1.0
        self.ac.log(f"Setting motion damper {motion_damper}")
        self.ac.microscope.motion_ts().apply_damper(motion_damper)
        # self.motion_damper = motion_damper

    def joystick_return(self):
        try:
            value = self.joystick_iw.getValues()
        except Exception as e:
            self.ac.log(f"Failed to parse input value: {type(e)}, {e}")
            return
        # print("joystick value", value)
        config = {}
        for (function_name, k), v in value.items():
            config.setdefault(function_name, {})[k] = v
        # print("joystick config", config)
        self.ac.microscope.joystick.config.set_user_config(config)

    def cache_load(self, j):
        j = j.get("main_window", {}).get("options", {})
        self.motion_damper_le.setText(j.get("motion_damper", ""))
        self.motion_damper_le_return(lazy=True)
        if self.joystick_iw:
            try:
                saved_val = j.get("joystick_iw")
                if saved_val:
                    self.joystick_iw.setValues(json_to_tupledict(saved_val))
            except Exception as e:
                print("WARNING: failed to load joystick calibration", e)

    def cache_save(self, j):
        j = j.setdefault("main_window", {}).setdefault("options", {})
        j["motion_damper"] = str(self.motion_damper_le.text())
        if self.joystick_iw:
            values = self.joystick_iw.getValues()
            j["joystick_iw"] = tupledict_to_json(values)


class FullscreenVideo(QWidget):
    closing = pyqtSignal()

    def __init__(self, widget, confirm_close):
        super().__init__()
        self.confirm_close = confirm_close
        self.setWindowTitle("pyuscope fullscreen")
        layout = QVBoxLayout()
        layout.addWidget(widget)
        policy = QSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        widget.setSizePolicy(policy)
        layout.setAlignment(Qt.AlignCenter)
        self.setLayout(layout)
        self.showMaximized()

    def closeEvent(self, event):
        if not self.confirm_close():
            event.ignore()
            return
        self.closing.emit()


class MainWindow(AMainWindow):
    def __init__(self, microscope=None, verbose=False, layout=None):
        """
        layout: GUI layout name or list of tab names (see
        uscope/gui/plugins.py). Default: microscope config
        apps.argus.layout, else every tab
        """
        AMainWindow.__init__(self)
        self.layout_arg = layout
        # Homing may need attention in CLI
        # Make sure user sees that before UI
        self.hide()
        self.verbose = verbose
        self.ac = ArgusCommon(microscope_name=microscope, mw=self)
        self.init_objects()
        self.initUI()
        # something causes this to pop back up
        # keep it hidden until we are homed since homing is still on CLI...
        self.hide()
        self.post_ui_init()

        # Load last GUI state
        # Must be done after post_ui_init() as may depend on threads being fully initialized
        self.cache_load()

        # Some window managers drop a maximize request made before the
        # window is mapped. Request it up front and again once events run
        self.setWindowState(self.windowState() | Qt.WindowMaximized)
        self.show()
        QTimer.singleShot(250, self.ensure_maximized)

    def confirm_close(self):
        thread = self.ac.local_stitch_thread
        # Logging out: don't hold it up
        if (self.shutting_down or thread is None
                or QApplication.instance().isSavingSession()):
            return True
        running, queued = thread.unfinished()
        if not running and not queued:
            return True
        counts = []
        notes = []
        if running:
            counts.append("1 local stitch in progress (%s)" % running["name"])
            notes.append("By default, the running stitch will stop and retry "
                         "when Argus restarts.")
        if queued:
            counts.append("%u local stitch%s queued" %
                          (len(queued), "" if len(queued) == 1 else "es"))
            notes.append("Queued stitches resume when Argus is started again "
                         "(or run %s)." % stitch_queue.RERUN_CLI)
        dialog = QMessageBox(QMessageBox.Question, "Quit?",
                             "%s.\n\n%s" % ("\n".join(counts), "\n".join(notes)),
                             QMessageBox.Yes | QMessageBox.Cancel, self)
        dialog.button(QMessageBox.Yes).setText("Quit")
        dialog.setDefaultButton(QMessageBox.Cancel)
        if running:
            keep = QCheckBox("Keep stitching after Argus quits (current job only)")
            dialog.setCheckBox(keep)
        if dialog.exec_() != QMessageBox.Yes:
            return False
        if running and keep.isChecked():
            thread.keep_on_exit(running)
        return True

    def ensure_maximized(self):
        if self.isMaximized() or self.isFullScreen():
            return
        screen = QApplication.desktop().availableGeometry(self)
        hint = self.minimumSizeHint()
        if hint.width() > screen.width() or hint.height() > screen.height():
            self.ac.log(
                "WARNING: window minimum size %ux%u exceeds screen %ux%u, can't maximize"
                % (hint.width(), hint.height(), screen.width(),
                   screen.height()))
        self.showMaximized()

    def expertViewTriggered(self):
        """
        Show / hide tabs and options most users don't need
        """
        expert = self.expertView.isChecked()
        self.enableRtspServer.setVisible(expert)
        for _plugin, tab in self.plugin_tabs:
            tab.set_expert_view(expert)
        self.place_tabs()

    def place_tabs(self):
        """
        Update the top level tabs and groups from ac.tabs, without the expert
        only ones unless in expert view. The selected tabs stay selected
        """
        expert = self.expertView.isChecked()
        top = []
        members = {}
        for title, tab in self.ac.tabs.items():
            if tab in self.expert_tabs and not expert:
                # Not placed yet at startup => would draw over the main window
                tab.hide()
                continue
            group = self.tab_groups.get(tab)
            if group is None:
                top.append((title, tab))
                continue
            if group not in members:
                members[group] = []
                top.append((group, self.group_widgets[group]))
            members[group].append((title, tab))
        for group, widget in self.group_widgets.items():
            widget.set_tabs(members.get(group, []))
            if group not in members:
                widget.hide()
        self.sync_tab_widget(self.tab_widget, top)

    @staticmethod
    def sync_tab_widget(tab_widget, wanted):
        """
        wanted: [(title, widget)]
        (QTabWidget.setTabVisible() is Qt 5.15+ => remove / re-insert)
        """
        widgets = [widget for _title, widget in wanted]
        for index in reversed(range(tab_widget.count())):
            if tab_widget.widget(index) not in widgets:
                tab_widget.removeTab(index)
        for index, (title, widget) in enumerate(wanted):
            if tab_widget.widget(index) is not widget:
                tab_widget.insertTab(index, widget, title)

    def tab_container(self, tab):
        """Its TabGroup, else the top level QTabWidget"""
        return self.group_widgets.get(self.tab_groups.get(tab),
                                      self.tab_widget)

    def get_tab(self, name):
        """
        Tab / page by aname (ex: "Calibrate", "instrument:foo"), None if not
        loaded
        """
        return self.awidgets.get(name)

    def show_tab(self, name):
        """
        Bring a tab to the front, enabling expert view if that's what hides it
        Advanced options pages open that window. Returns the tab, None if
        not loaded or hidden
        """
        tab = self.get_tab(name)
        if tab is None:
            return None
        options = self.argus_options_window.tabs
        if options.indexOf(tab) >= 0:
            options.setCurrentWidget(tab)
            self.argus_options_window.show()
            self.argus_options_window.raise_()
            return tab
        container = self.tab_container(tab)
        if container.indexOf(tab) < 0:
            if tab not in self.expert_tabs:
                return None
            self.ac.log("Enabling expert view to show the %s tab" %
                        self.tab_widget_name(tab))
            self.expertView.setChecked(True)
            self.expertViewTriggered()
        container.setCurrentWidget(tab)
        if container is not self.tab_widget:
            self.tab_widget.setCurrentWidget(container)
        self.raise_()
        self.activateWindow()
        return tab

    def tab_widget_name(self, tab):
        for name, other in self.ac.tabs.items():
            if other is tab:
                return name
        return None

    def _cache_load(self, j):
        j = j.get("main_window", {})
        self.expertView.setChecked(j.get("expert_view", config.bc.dev_mode()))
        self.expertViewTriggered()
        self.argus_options_window.cache_load(j)

    def _cache_save(self, j):
        j = j.setdefault("main_window", {})
        j["expert_view"] = self.expertView.isChecked()
        self.argus_options_window.cache_save(j)

    def init_objects(self):
        # Placed by the Snapshots tab, but available to any layout
        self.snapshot_widget = ImagingTaskWidget(ac=self.ac,
                                                 aname="imaging",
                                                 parent=self)
        self.ac.snapshot_widget = self.snapshot_widget

        # Instrument tabs are created below, InstrumentsTab reads this
        self.instrument_db = InstrumentDB.for_microscope(self.ac.microscope)

        # Every tab and Advanced options page (uscope/gui/plugins.py)
        self.plugin_tabs = []
        self.expert_tabs = set()
        # Grouped tab => group name, group name => TabGroup
        self.tab_groups = {}
        self.group_widgets = {}
        layout = self.layout_arg
        if layout is None:
            layout = self.ac.aconfig.layout()
        for plugin in gui_plugins.load_plugins(
                default_script_dirs(self.ac.microscope.bc),
                log=self.ac.log,
                layout=layout):
            tab = plugin.create(self.ac, parent=self)
            self.plugin_tabs.append((plugin, tab))
            if plugin.placement == gui_plugins.MAIN:
                self.ac.tabs[plugin.title] = tab
                if plugin.expert_only:
                    self.expert_tabs.add(tab)
                if plugin.group:
                    self.tab_groups[tab] = plugin.group
                    if plugin.group not in self.group_widgets:
                        self.group_widgets[plugin.group] = TabGroup(self)

        # Shell features (menus, ...) operating on built in tabs
        # None if the layout doesn't have them
        self.mainTab = self.get_tab("Main")
        self.panoramaTab = self.get_tab("Panorama")
        self.imagerTab = self.get_tab("Imager")
        self.minimapTab = self.get_tab("Minimap")
        self.snapshotsTab = self.get_tab("Snapshots")
        self.machineTab = self.get_tab("GRBL")
        self.batchTab = self.get_tab("Batch")
        self.scriptingTab = self.get_tab("Scripting")
        self.objectivesTab = self.get_tab("objectives")

        # Instrument name => ScriptingTab
        self.instrumentTabs = {}
        for entry in self.instrument_db.instances.values():
            if entry["enabled"]:
                self.instrument_tab_add(entry)

        self.argus_options_window = ArgusOptionsWindow(self)

    def builtin_tab_names(self):
        """Including the groups"""
        instrument_tabs = list(self.instrumentTabs.values())
        return [
            name for name, tab in self.ac.tabs.items()
            if tab not in instrument_tabs
        ] + [name for name in self.group_widgets if name not in self.ac.tabs]

    def instrument_tab_add(self, entry, live=False):
        """
        Create an instrument tab from an InstrumentDB entry
        live: the GUI is already running (otherwise startup does the init)
        """
        config = dict(entry)
        config["plugin_path"] = self.instrument_db.resolve_path(entry) or ""
        tab = ScriptingTab(ac=self.ac,
                           aname="instrument:" + entry["name"],
                           parent=self,
                           instrument_config=config)
        self.instrumentTabs[entry["name"]] = tab
        if not entry["visible"]:
            # Not in a layout => must hide or it draws over the main window
            tab.hide()
        else:
            # Insert after any other instrument tabs, before the Advanced group
            tabs = list(self.ac.tabs.items())
            index = len(tabs)
            for i, (_name, other) in enumerate(tabs):
                if self.tab_groups.get(other) == gui_plugins.GROUP_ADVANCED:
                    index = i
                    break
            tab_name = entry["tab_name"]
            # Saved before a built in tab got this name
            if tab_name in self.builtin_tab_names():
                tab_name += " (instrument)"
            tabs.insert(index, (tab_name, tab))
            self.ac.tabs = dict(tabs)
        if live:
            # Not initUI(): that also re-runs ArgusCommon.initUI()
            tab._initUI()
            if entry["visible"]:
                self.place_tabs()
            tab._post_ui_init()
        return tab

    def instrument_tab_remove(self, name):
        """
        Plugin should already be stopped
        """
        tab = self.instrumentTabs.pop(name)
        tab.teardown()
        index = self.tab_widget.indexOf(tab)
        if index >= 0:
            self.tab_widget.removeTab(index)
        self.ac.tabs = {k: v for k, v in self.ac.tabs.items() if v is not tab}
        del self.awidgets["instrument:" + name]
        tab.deleteLater()

    def createMenuBar(self):
        self.exitAction = QAction("Exit", self)
        self.helpContentAction = QAction("Help Content", self)
        self.aboutAction = QAction("About", self)

        menuBar = self.menuBar()

        # File menu
        fileMenu = QMenu("File", self)
        menuBar.addMenu(fileMenu)
        self.fileMenu = fileMenu
        # Option
        self.clearLog = QAction("Clear log", fileMenu)
        fileMenu.addAction(self.clearLog)
        self.clearLog.triggered.connect(self.clearLogTriggered)
        self.expertView = QAction("Expert view", fileMenu, checkable=True)
        expert_names = [
            name for name, tab in self.ac.tabs.items()
            if tab in self.expert_tabs
        ]
        if len(expert_names) > 1:
            expert_names[-2:] = [" and ".join(expert_names[-2:])]
        self.expertView.setToolTip(
            "Show %s tabs, RTSP server and advanced options" %
            ", ".join(expert_names))
        fileMenu.addAction(self.expertView)
        self.expertView.setChecked(config.bc.dev_mode())
        self.expertView.triggered.connect(self.expertViewTriggered)
        # Applied by _cache_load() once all widgets exist
        # Extended options
        self.displayArgusOptions = QAction("Advanced options", fileMenu)
        fileMenu.addAction(self.displayArgusOptions)
        self.displayArgusOptions.triggered.connect(
            self.displayArgusOptionsTriggered)
        # Exit
        fileMenu.addAction(self.exitAction)

        # Video menu
        videoMenu = menuBar.addMenu("Video")
        self.videoMenu = videoMenu
        # action
        self.zoomPlus = QAction("ROI zoom +", self)
        videoMenu.addAction(self.zoomPlus)
        self.zoomPlus.triggered.connect(self.zoom_plus)
        # action
        self.zoomMinus = QAction("ROI zoom -", self)
        videoMenu.addAction(self.zoomMinus)
        self.zoomMinus.triggered.connect(self.zoom_minus)
        # action
        self.fullShow = QAction("Full show", self)
        videoMenu.addAction(self.fullShow)
        self.fullShow.triggered.connect(self.full_show)
        self.manageObjectives = QAction("Manage objectives…", self)
        videoMenu.addAction(self.manageObjectives)
        self.manageObjectives.triggered.connect(self.manageObjectivesTriggered)
        self.snapshotPipelineWindow = None
        videoMenu.addSeparator()
        self.snapshotPipeline = videoMenu.addAction("Snapshot pipeline…")
        self.snapshotPipeline.triggered.connect(self.showSnapshotPipeline)
        # Expert view only
        self.enableRtspServer = QAction("RTSP Server", self, checkable=True)
        videoMenu.addAction(self.enableRtspServer)
        self.enableRtspServer.triggered.connect(self.enableRtspServerTriggered)
        self.createCaptureFormatMenu(videoMenu)
        self.createCameraStreamMenu(videoMenu)

        motionMenu = menuBar.addMenu("Motion")
        self.motionMenu = motionMenu
        # Some people prefer perspective of moving camera, some prefer moving stage
        self.invertKJXY = QAction("Invert keyboard/joystick XY",
                                  motionMenu,
                                  checkable=True)
        motionMenu.addAction(self.invertKJXY)
        self.invertKJXY.triggered.connect(self.invertKJXYTriggered)

        # Tab specific items (ex: Panorama limit display)
        for _plugin, tab in self.plugin_tabs:
            tab.create_menus(self)

        # Help menu
        helpMenu = menuBar.addMenu("Help")
        helpMenu.addAction(self.helpContentAction)
        self.diagnosticInfoAction = QAction("Diagnostic info (brief)", self)
        self.diagnosticInfoAction.triggered.connect(
            lambda: self.diagnostic_info(verbose=False))
        helpMenu.addAction(self.diagnosticInfoAction)
        self.diagnosticInfoVerboseAction = QAction(
            "Diagnostic info (verbose)", self)
        self.diagnosticInfoVerboseAction.triggered.connect(
            lambda: self.diagnostic_info(verbose=True))
        helpMenu.addAction(self.diagnosticInfoVerboseAction)
        helpMenu.addAction(self.aboutAction)

        self.exitAction.triggered.connect(self.close)
        self.helpContentAction.triggered.connect(self.helpContent)
        self.aboutAction.triggered.connect(self.about)

    def createCaptureFormatMenu(self, videoMenu):
        """
        Video => Capture format
        Select the pixel format negotiated with the camera (8 bit RGB, 16 bit, raw)
        Overrides microscope.j5 imager.format and persists per camera S/N
        Only shown if the source supports more than one format
        """
        from uscope.imager import pixel_format

        self.captureFormatMenu = None
        self.captureFormatActions = {}
        formats = self.ac.vidpip.supported_formats()
        if not formats or len(formats) < 2:
            return

        self.captureFormatMenu = videoMenu.addMenu("Capture format")
        self.captureFormatGroup = QActionGroup(self)
        self.captureFormatGroup.setExclusive(True)
        for fmt in formats:
            action = QAction(pixel_format.label(fmt), self, checkable=True)
            action.setData(fmt)
            self.captureFormatGroup.addAction(action)
            self.captureFormatMenu.addAction(action)
            self.captureFormatActions[fmt] = action
        self.captureFormatGroup.triggered.connect(
            self.captureFormatTriggered)
        self.captureFormatMenu.addSeparator()
        self.captureFormatDefault = QAction("Use microscope default", self)
        self.captureFormatMenu.addAction(self.captureFormatDefault)
        self.captureFormatDefault.triggered.connect(
            self.captureFormatDefaultTriggered)

        self.ac.captureFormatChanged.connect(self.captureFormatChanged)

    def captureFormatPostUiInit(self):
        """
        Camera is now running: reflect what it actually supports
        """
        if not self.captureFormatMenu:
            return
        supported = self.ac.imager.supported_capture_formats()
        for fmt, action in self.captureFormatActions.items():
            action.setEnabled(fmt in supported)
        self.captureFormatChanged(self.ac.imager.get_capture_format())

    def captureFormatChanged(self, fmt):
        if not self.captureFormatMenu:
            return
        for afmt, action in self.captureFormatActions.items():
            action.setChecked(afmt == fmt)

    def captureFormatTriggered(self, action):
        fmt = action.data()
        try:
            self.ac.apply_capture_format_override(fmt)
        except (ValueError, RuntimeError) as e:
            self.ac.log(f"Failed to set capture format {fmt}: {e}")
            # Snap menu back to reality
            self.captureFormatChanged(self.ac.imager.get_capture_format())

    def captureFormatDefaultTriggered(self):
        try:
            self.ac.apply_capture_format_override(None)
        except (ValueError, RuntimeError) as e:
            self.ac.log(f"Failed to restore default capture format: {e}")
        self.captureFormatChanged(self.ac.imager.get_capture_format())

    def createCameraStreamMenu(self, videoMenu):
        """
        Video => Camera stream
        Uncompressed (YUYV) or MJPEG for v4l2 cameras that offer both
        Overrides microscope.j5 imager.v4l2_encoding and persists per microscope S/N
        """
        from uscope.imager.plugins.gst_v4l2src import encoding

        self.cameraStreamMenu = None
        self.cameraStreamActions = {}
        selector = self.ac.encoding_selector()
        if selector is None or not selector.can_select():
            return

        self.cameraStreamMenu = videoMenu.addMenu("Camera stream")
        self.cameraStreamMenu.setToolTipsVisible(True)
        group = QActionGroup(self)
        group.setExclusive(True)
        for enc in encoding.ENCODINGS:
            action = QAction(encoding.label(enc), self, checkable=True)
            action.setData(enc)
            group.addAction(action)
            self.cameraStreamMenu.addAction(action)
            self.cameraStreamActions[enc] = action
        group.triggered.connect(
            lambda action: self.setCameraStream(action.data()))
        self.cameraStreamMenu.addSeparator()
        default = QAction("Use microscope default", self)
        default.setToolTip(
            "microscope.j5 imager.v4l2_encoding, else uncompressed if offered")
        self.cameraStreamMenu.addAction(default)
        default.triggered.connect(lambda: self.setCameraStream(None))
        self.ac.imageGeometryChanged.connect(self.cameraStreamChanged)
        self.cameraStreamChanged()

    def cameraStreamChanged(self):
        """
        Reflect the stream in use. Encodings the camera doesn't offer at the
        current resolution are disabled
        """
        if not self.cameraStreamMenu:
            return
        selector = self.ac.encoding_selector()
        active = selector.active()
        available = selector.available()
        raw_w, raw_h = self.ac.usc.imager.raw_wh()
        for enc, action in self.cameraStreamActions.items():
            action.setChecked(enc == active)
            action.setEnabled(enc in available)
            action.setToolTip("" if enc in available else
                              "Not offered at %u x %u" % (raw_w, raw_h))

    def setCameraStream(self, enc):
        try:
            self.ac.set_camera_encoding(enc)
        except Exception as e:
            self.ac.log(f"Failed to set camera stream: {e}")
        # Also snaps back on failure
        self.cameraStreamChanged()

    def zoom_plus(self):
        self.ac.vidpip.zoomable_plus()

    def zoom_minus(self):
        self.ac.vidpip.zoomable_minus()

    def full_show(self):
        if self.fullscreen_widget:
            return
        # need to coordinate moving this to the right window
        # for now just let it float
        # self.ac.vidpip.player.set_state(Gst.State.PAUSED)
        widget = self.ac.vidpip.add_full_widget()
        if widget is None:
            return
        self.fullscreen_widget = FullscreenVideo(widget, self.confirm_close)
        self.fullscreen_widget.show()
        self.ac.vidpip.full_restart_pipeline()
        self.fullscreen_widget.closing.connect(self.shutdown)


    """
    def full_hide(self):
        if not self.fullscreen_widget:
            return
        self.ac.vidpip.remove_full_widget()
        self.fullscreen_widget.close()
    """

    def helpContent(self):
        pass

    def about(self):
        pass

    def diagnostic_info(self, verbose=False):
        """
        Some things take a while and/or need to be sequenced
        Gather up all GUI state we can and pass off to another thread to actually print
        """

        self.ac.log("")
        self.ac.log("")
        self.ac.log("")
        self.ac.log("Gathering diagnostic info")
        # This has a lot of misc info
        try:
            scan_config = self.ac.scan.planner.active_planner_widget(
            ).get_current_planner_hconfig()
        except Exception:
            scan_config = {}
            self.ac.log("Exception getting planner config")

        imager_state = {}
        imager_state["sn"] = self.ac.microscope.imager.get_sn()
        imager_state["prop_cache"] = self.ac.imager_properties.get_prop_cache()

        j = {
            "argus_cachej": copy.deepcopy(self.cachej),
            "scan_config": scan_config,
            "imager_state": imager_state,
            "verbose": verbose,
        }
        self.ac.task_thread.diagnostic_info(j)

    def _initUI(self):
        self.setWindowTitle("pyuscope main")
        self.setWindowIcon(QIcon(config.GUI.icon_files["logo"]))
        self.fullscreen_widget = None

        layout = QHBoxLayout()

        self.video_widget = self.ac.vidpip.get_widget("zoomable")
        self.video_widget.setParent(self)
        policy = QSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.video_widget.setSizePolicy(policy)

        def left():
            layout = QVBoxLayout()

            self.top_widget = TopWidget(ac=self.ac, aname="top", parent=self)
            self.ac.top_widget = self.top_widget
            layout.addWidget(self.top_widget)

            # Filled by place_tabs()
            self.tab_widget = QTabWidget()
            layout.addWidget(self.tab_widget)

            return layout

        layout.addLayout(left())
        layout.addWidget(self.video_widget)

        self.central_widget = QWidget()
        self.central_widget.setLayout(layout)
        self.setCentralWidget(self.central_widget)
        self.createMenuBar()
        self.place_tabs()

    def initUI(self):
        super().initUI()
        # No tab in this layout placed it: would draw over the main window
        if self.snapshot_widget.parentWidget() is self:
            self.snapshot_widget.hide()

    def showSnapshotPipeline(self):
        if self.snapshotPipelineWindow is None:
            from uscope.gui.snapshot_pipeline import SnapshotPipelineDialog
            self.snapshotPipelineWindow = SnapshotPipelineDialog(self)
        window = self.snapshotPipelineWindow
        window.showNormal()
        window.refresh()
        window.raise_()
        window.activateWindow()

    def _poll_misc(self):
        window = self.snapshotPipelineWindow
        if not self.shutting_down and window is not None and window.isVisible():
            window.refresh()

    def post_ui_init(self):
        # Start services
        # This will microscope.configure() which is needed by later tabs
        self.ac.post_ui_init()

        # Tabs
        for tab in self.awidgets.values():
            tab.post_ui_init()

        self.captureFormatPostUiInit()

        self.poll_timer = QTimer()
        self.poll_timer.setSingleShot(False)
        self.poll_timer.timeout.connect(self.poll_misc)
        self.poll_timer.start(200)

        #if self.ac.microscope.joystick:
        #    self.addTab(JoystickTab(ac=self.ac, parent=self))

    def keyPressEvent(self, event):
        k = event.key()
        if k == Qt.Key_Escape:
            self.ac.motion_thread.stop()
        # KiCAD zoom in / out => F1 / F2
        elif k == Qt.Key_F1:
            self.ac.vidpip.zoomable_plus()
        elif k == Qt.Key_F2:
            self.ac.vidpip.zoomable_minus()
        elif k == Qt.Key_F3:
            self.ac.vidpip.zoomable_high_toggle()
        elif event.key() == Qt.Key_F11:
            if self.isMaximized():
                self.showNormal()
            else:
                self.showMaximized()
                self.showFullScreen()
        else:
            event.ignore()
            return
        event.accept()

    def invertKJXYTriggered(self):
        motion_widget = self.top_widget.motion_widget
        if self.invertKJXY.isChecked():
            motion_widget.set_kj_xy_scalar(-1.0)
        else:
            motion_widget.set_kj_xy_scalar(+1.0)

    def clearLogTriggered(self):
        self.ac.log_widget.clear()


    def displayArgusOptionsTriggered(self):
        self.argus_options_window.show()

    def manageObjectivesTriggered(self):
        window = self.argus_options_window
        window.tabs.setCurrentWidget(self.objectivesTab)
        window.show()
        window.raise_()

    def enableRtspServerTriggered(self):
        self.ac.vidpip.enable_rtsp_server(
            bool(self.enableRtspServer.isChecked()))


def parse_args():
    import argparse

    parser = argparse.ArgumentParser(description='')
    parser.add_argument('--microscope', help="Which microscope config to use")
    parser.add_argument(
        '--layout',
        help=
        "GUI layout: name (ex: full, camera) or comma separated tab names (ex: Main,Imager or Imager,)"
    )
    add_bool_arg(parser, '--verbose', default=None)
    args = parser.parse_args()
    if args.layout and "," in args.layout:
        args.layout = [x.strip() for x in args.layout.split(",") if x.strip()]

    args.verbose and print("Parsing args in thread %s" %
                           (threading.get_ident(), ))

    return vars(args)


def main():
    try:
        app_log.install(config.get_bc().get_data_dir())
        app_log.install_qt_message_handler()
        gstwidget_main(MainWindow, parse_args=parse_args)
    except Exception as e:
        traceback.print_exc()
        error(str(e))


if __name__ == '__main__':
    main()
