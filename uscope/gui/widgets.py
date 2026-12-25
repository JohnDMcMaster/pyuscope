from uscope import config
from uscope.util import utcnow, readj, writej
from collections import OrderedDict
from uscope.imager.autofocus import AutoStacker
from uscope.imagep import stackers
from uscope.gui.common import ArgusShutdown
from uscope.threads import ShutdownPhase
from uscope.imager.imager_util import format_mm_3dec
from uscope.gui.measure_util import point_segment_distance, label_normal, label_rect

from PyQt5 import Qt
from PyQt5.QtGui import *
from PyQt5.QtCore import *
from PyQt5.QtWidgets import *

import time
from copy import deepcopy
import os.path
import math
from enum import Enum
import traceback
import json
import json5


class SnapshotNameLayout(QHBoxLayout):
    """A snapshot name and format, optionally linked to the main snapshot UI."""
    def __init__(self, source=None):
        super().__init__()
        from uscope.snapshot import SNAPSHOT_EXTENSIONS
        self.addWidget(QLabel("File name"))
        self.name = QLineEdit("unknown")
        self.suffix = QComboBox()
        self.suffix.addItems(SNAPSHOT_EXTENSIONS)
        self.suffix.setSizePolicy(QSizePolicy.Minimum, QSizePolicy.Minimum)
        self.addWidget(self.name)
        self.addWidget(self.suffix)
        if source is not None:
            other = source.job_name_le
            formats = source.snapshot_suffix_cb
            self.name.setText(other.text())
            self.suffix.setCurrentIndex(formats.currentIndex())
            self.name.textChanged.connect(other.setText)
            other.textChanged.connect(self.name.setText)
            self.suffix.currentIndexChanged.connect(formats.setCurrentIndex)
            formats.currentIndexChanged.connect(self.suffix.setCurrentIndex)


class AMainWindow(QMainWindow):
    def __init__(self):
        QMainWindow.__init__(self)
        self.awidgets = OrderedDict()
        self.polli = 0
        self.ac = None
        self.shutting_down = False
        self.cachej = {}

    def __del__(self):
        self.shutdown()

    def add_awidget(self, name, awidget):
        assert name not in self.awidgets, name
        assert name
        assert awidget
        self.awidgets[name] = awidget

    def _initUI(self):
        pass

    def initUI(self):
        """
        Called to initialize GUI elements
        """
        self._initUI()
        for awidget in self.awidgets.values():
            awidget.initUI()

    def _post_ui_init(self):
        pass

    def post_ui_init(self):
        """
        Called after all GUI elements are instantiated
        """
        self._post_ui_init()
        for awidget in self.awidgets.values():
            awidget.post_ui_init()

    def _shutdown_request(self, phase):
        pass

    def _shutdown_join(self):
        pass

    def shutdown(self):
        # Concern multiple closing events may fight
        if self.shutting_down:
            return
        self.shutting_down = True

        # FIXME: make this an AWidget
        if self.fullscreen_widget:
            self.fullscreen_widget.close()

        self.cache_save()
        for phase in (ShutdownPhase.INITIAL, ShutdownPhase.FINAL):
            self._shutdown_request(phase=phase)
            for awidget in self.awidgets.values():
                awidget.shutdown_request(phase=phase)
            if self.ac:
                self.ac.shutdown_request(phase=phase)
            # Give some token cleanup time
            # Is there a way we could do this closed loop?
            if phase != ShutdownPhase.FINAL:
                time.sleep(0.2)
        self._shutdown_join()
        for awidget in self.awidgets.values():
            awidget.shutdown_join()
        if self.ac:
            self.ac.shutdown_join()

    def confirm_close(self):
        """
        The user is closing the window: return False to keep it open
        Not called when shutdown() is called directly (ex: fatal error)
        """
        return True

    def closeEvent(self, event):
        if not self.shutting_down and not self.confirm_close():
            event.ignore()
            return
        self.shutdown()
        # Other top level windows (ex: imaging options popup) would
        # otherwise keep the event loop alive with all threads shut down
        QCoreApplication.quit()

    def _cache_save(self, cachej):
        pass

    def _cache_sn_save(self, cachej):
        pass

    def cache_get_set_sn_entry(self, cachej):
        ret = cachej.setdefault("microscopes", {}).setdefault(
            self.ac.microscope.model_serial_string(), {})
        if "model" not in ret:
            ret["model"] = self.ac.microscope.model()
        if "serial" not in ret:
            ret["serial"] = self.ac.microscope.serial()
        return ret

    def cache_save(self):
        """
        Called when saving GUI state to file
        Add your state to JSON object j
        """
        if not self.ac:
            return
        # Recycle old value
        # otherwise we can loose some config
        # ex: carry over joystick config when not plugged in
        cachej = self.cachej

        # Full structure
        self.ac.microscope.cache_save(cachej)
        self._cache_save(cachej)
        for awidget in self.awidgets.values():
            awidget.cache_save(cachej)

        # S/N specific
        cachej_sn = self.cache_get_set_sn_entry(cachej)
        self.ac.cache_sn_save(cachej_sn)
        self._cache_sn_save(cachej_sn)
        for awidget in self.awidgets.values():
            awidget.cache_sn_save(cachej_sn)

        fn = self.ac.aconfig.cache_fn()
        # file getting corrupted on save
        # https://github.com/Labsmore/pyuscope/issues/366
        # Be absolutely sure we have a good file before saving
        fn_tmp = fn + ".tmp"
        with open(fn_tmp, "w") as f:
            json.dump(cachej,
                      f,
                      sort_keys=True,
                      indent=4,
                      separators=(",", ": "))
        os.rename(fn_tmp, fn)

    def _cache_load(self, cachej):
        pass

    def _cache_sn_load(self, cachej):
        pass

    def cache_load(self):
        """
        Called when loading GUI state from file
        Read your state from JSON object j
        """
        fn = self.ac.aconfig.cache_fn()
        cachej = {}
        if os.path.exists(fn):
            try:
                with open(fn, "r") as f:
                    cachej = json5.load(f)
            except Exception as e:
                print("Invalid configuration cache. Ignoring", e)

        # Full
        self.ac.microscope.cache_load(cachej)
        self._cache_load(cachej)
        for awidget in self.awidgets.values():
            awidget.cache_load(cachej)

        # S/N specific
        cachej_sn = self.cache_get_set_sn_entry(cachej)
        self.ac.cache_sn_load(cachej_sn)
        self._cache_sn_load(cachej_sn)
        for awidget in self.awidgets.values():
            awidget.cache_sn_load(cachej_sn)

        self.cachej = cachej

    def _poll_misc(self):
        pass

    def poll_misc(self):
        self.polli += 1

        motion_thread = self.ac.motion_thread
        # deleted during shutdown => can lead to crash during shutdown
        if motion_thread and motion_thread.idle.is_set() and not motion_thread.qsize():
            motion_thread.update_pos_cache()

        # FIXME: maybe better to do this with events
        # Loose the log window on shutdown...should log to file?
        try:
            self.ac.poll_misc()
        except ArgusShutdown:
            print(traceback.format_exc())
            self.shutdown()
            QCoreApplication.exit(1)
            return

        self._poll_misc()
        for awidget in self.awidgets.values():
            awidget.poll_misc()

        # Save ocassionally / once 3 seconds
        if self.polli % 15 == 0:
            self.cache_save()

    def _update_pconfig(self, pconfig):
        pass

    def update_pconfig(self, pconfig):
        self._update_pconfig(pconfig)
        for awidget in self.awidgets.values():
            awidget.update_pconfig(pconfig)


# TODO: register events in lieu of callbacks
class AWidget(QWidget):
    def __init__(self, ac, aname=None, parent=None):
        """
        Low level objects should be instantiated here
        """
        super().__init__(parent=parent)
        self.ac = ac
        self.awidgets = OrderedDict()
        if aname is not None:
            parent.add_awidget(aname, self)

    def add_awidget(self, name, awidget):
        assert name not in self.awidgets, name
        assert name
        assert awidget
        self.awidgets[name] = awidget

    def _initUI(self):
        pass

    def initUI(self):
        """
        Called to initialize GUI elements
        """
        self.ac.initUI()
        self._initUI()
        for awidget in self.awidgets.values():
            awidget.initUI()

    def _post_ui_init(self):
        pass

    def post_ui_init(self):
        """
        Called after all GUI elements are instantiated
        """
        self._post_ui_init()
        for awidget in self.awidgets.values():
            awidget.post_ui_init()

    def _shutdown_request(self, phase):
        pass

    def shutdown_request(self, phase):
        """
        Called when GUI is shutting down
        """
        self._shutdown_request(phase=phase)
        for awidget in self.awidgets.values():
            awidget.shutdown_request(phase=phase)

    def _shutdown_join(self):
        pass

    def shutdown_join(self):
        self._shutdown_join()
        for awidget in self.awidgets.values():
            awidget.shutdown_join()

    def _cache_save(self, cachej):
        pass

    def cache_save(self, cachej):
        """
        Called when saving GUI state to file
        Add your state to JSON object j
        """
        self._cache_save(cachej)
        for awidget in self.awidgets.values():
            awidget.cache_save(cachej)

    def _cache_load(self, cachej):
        pass

    def cache_load(self, cachej):
        """
        Called when loading GUI state from file
        Read your state from JSON object j
        """
        self._cache_load(cachej)
        for awidget in self.awidgets.values():
            awidget.cache_load(cachej)

    def _cache_sn_save(self, cachej):
        pass

    def cache_sn_save(self, cachej):
        """
        Called when saving GUI state to file
        Add your state to JSON object j
        """
        self._cache_sn_save(cachej)
        for awidget in self.awidgets.values():
            awidget.cache_sn_save(cachej)

    def _cache_sn_load(self, cachej):
        pass

    def cache_sn_load(self, cachej):
        """
        Called when loading GUI state from file
        Read your state from JSON object j
        """
        self._cache_sn_load(cachej)
        for awidget in self.awidgets.values():
            awidget.cache_sn_load(cachej)

    def _poll_misc(self):
        pass

    def poll_misc(self):
        self._poll_misc()
        for awidget in self.awidgets.values():
            awidget.poll_misc()

    def _update_pconfig(self, pconfig):
        pass

    def update_pconfig(self, pconfig):
        self._update_pconfig(pconfig)
        for awidget in self.awidgets.values():
            awidget.update_pconfig(pconfig)


class ArgusTab(AWidget):
    """
    A main window tab or Advanced options page (see uscope/gui/plugins.py)

    A grouped tab may have several pages, each with its own label in the
    group's tab bar (ex: Panorama's XY3P, XY2P, Die). The tab stays one
    widget showing one of them, so it can have parts common to all
    """
    # Page label, emitted whenever (and however) the page changes
    groupPageChanged = pyqtSignal(str)

    def group_pages(self):
        """Page labels, fixed after __init__(). Empty: one, the tab's title"""
        return []

    def current_group_page(self):
        return None

    def show_group_page(self, page):
        pass

    def create_menus(self, mw):
        """
        Add actions to the main window menus: mw.fileMenu, mw.videoMenu,
        mw.motionMenu. Called once after the shell's own items
        """
        pass

    def set_expert_view(self, expert):
        """File => Expert view toggled (also called once at startup)"""
        pass


class TabGroup(QWidget):
    """
    Top level tab made of several ArgusTabs: like a QTabWidget, except that
    a tab with group_pages() has a label for each of them
    """
    def __init__(self, parent=None):
        super().__init__(parent=parent)
        # Per label: (title, tab, page or None)
        self.entries = []
        self.connected = set()
        self.bar = QTabBar()
        self.bar.setExpanding(False)
        self.bar.setDrawBase(False)
        self.stack = QStackedWidget()
        self.stack.setFrameStyle(QFrame.StyledPanel | QFrame.Plain)
        layout = QVBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.bar)
        layout.addWidget(self.stack, 1)
        self.setLayout(layout)
        self.bar.currentChanged.connect(self.bar_changed)

    def set_tabs(self, tabs):
        """tabs: [(title, tab)]. The selected one stays selected"""
        old = self.bar.currentIndex()
        selected = self.entries[old][1:] if old >= 0 else None
        entries = []
        for title, tab in tabs:
            if tab not in self.connected:
                self.connected.add(tab)
                tab.groupPageChanged.connect(
                    lambda _page, tab=tab: self.page_changed(tab))
            if self.stack.indexOf(tab) < 0:
                self.stack.addWidget(tab)
            pages = tab.group_pages()
            entries += [(page, tab, page)
                        for page in pages] or [(title, tab, None)]
        shown = [tab for _title, tab in tabs]
        for index in reversed(range(self.stack.count())):
            if self.stack.widget(index) not in shown:
                self.stack.removeWidget(self.stack.widget(index))

        self.bar.blockSignals(True)
        while self.bar.count():
            self.bar.removeTab(self.bar.count() - 1)
        self.entries = entries
        for title, _tab, _page in entries:
            self.bar.addTab(title)
        index = min(max(old, 0), len(entries) - 1)
        for i, entry in enumerate(entries):
            if entry[1:] == selected:
                index = i
        self.bar.setCurrentIndex(index)
        self.bar.blockSignals(False)
        self.bar_changed(index)

    def bar_changed(self, index):
        if index < 0:
            return
        _title, tab, page = self.entries[index]
        if page is not None:
            tab.show_group_page(page)
        self.stack.setCurrentWidget(tab)

    def page_changed(self, tab):
        # Otherwise its page is selected when the tab is next shown
        if self.currentWidget() is tab:
            self.setCurrentWidget(tab)

    def setCurrentWidget(self, tab):
        """Show tab, on the page it is at"""
        page = tab.current_group_page()
        for index, entry in enumerate(self.entries):
            if entry[1] is tab and entry[2] == page:
                self.bar.setCurrentIndex(index)

    def currentWidget(self):
        return self.stack.currentWidget()

    def indexOf(self, tab):
        return self.stack.indexOf(tab)

    def count(self):
        return self.bar.count()

    def tabText(self, index):
        return self.bar.tabText(index)


'''
# TODO: try using this to simplify some UI elements
# https://stackoverflow.com/questions/52615115/how-to-create-collapsible-box-in-pyqt
class CollapsibleBox(QWidget):
    def __init__(self, title="", parent=None):
        super(CollapsibleBox, self).__init__(parent)

        self.toggle_button = QToolButton(
            text=title, checkable=True, checked=False
        )
        self.toggle_button.setStyleSheet("QToolButton { border: none; }")
        self.toggle_button.setToolButtonStyle(
            Qt.ToolButtonTextBesideIcon
        )
        self.toggle_button.setArrowType(Qt.RightArrow)
        self.toggle_button.pressed.connect(self.on_pressed)

        self.toggle_animation = QParallelAnimationGroup(self)

        self.content_area = QScrollArea(
            maximumHeight=0, minimumHeight=0
        )
        self.content_area.setSizePolicy(
            QSizePolicy.Expanding, QSizePolicy.Fixed
        )
        self.content_area.setFrameShape(QFrame.NoFrame)

        lay = QVBoxLayout(self)
        lay.setSpacing(0)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.toggle_button)
        lay.addWidget(self.content_area)

        self.toggle_animation.addAnimation(
            QPropertyAnimation(self, b"minimumHeight")
        )
        self.toggle_animation.addAnimation(
            QPropertyAnimation(self, b"maximumHeight")
        )
        self.toggle_animation.addAnimation(
            QPropertyAnimation(self.content_area, b"maximumHeight")
        )

    @pyqtSlot()
    def on_pressed(self):
        checked = self.toggle_button.isChecked()
        self.toggle_button.setArrowType(
            Qt.DownArrow if not checked else Qt.RightArrow
        )
        self.toggle_animation.setDirection(
            QAbstractAnimation.Forward
            if not checked
            else QAbstractAnimation.Backward
        )
        self.toggle_animation.start()

    def setContentLayout(self, layout):
        lay = self.content_area.layout()
        del lay
        self.content_area.setLayout(layout)
        collapsed_height = (
            self.sizeHint().height() - self.content_area.maximumHeight()
        )
        content_height = layout.sizeHint().height()
        for i in range(self.toggle_animation.animationCount()):
            animation = self.toggle_animation.animationAt(i)
            animation.setDuration(500)
            animation.setStartValue(collapsed_height)
            animation.setEndValue(collapsed_height + content_height)

        content_animation = self.toggle_animation.animationAt(
            self.toggle_animation.animationCount() - 1
        )
        content_animation.setDuration(500)
        content_animation.setStartValue(0)
        content_animation.setEndValue(content_height)
'''
"""
Select objective and show FoV
"""


class BatchImageTab(ArgusTab):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.pconfig_sources = []
        self.ac.scan.abort_on_failure = self.abort_on_failure

    def _initUI(self):
        self.layout = QVBoxLayout()

        hint = QLabel(
            "Auto jobs return to the current stage position and find the sample "
            "when the job runs. Center a lower-left die corner or a curved wafer "
            "edge first. Set the file name and options on Die or Wafer.")
        hint.setWordWrap(True)
        self.layout.addWidget(hint)
        row = QHBoxLayout()
        for kind in ("die", "wafer"):
            button = QPushButton("Add auto " + kind)
            button.clicked.connect(lambda _, k=kind: self.add_auto(k))
            row.addWidget(button)
        self.layout.addLayout(row)

        self.add_pb = QPushButton("Add current scan")
        self.layout.addWidget(self.add_pb)
        self.add_pb.clicked.connect(self.add_clicked)

        self.del_pb = QPushButton("Delete selected scan")
        self.layout.addWidget(self.del_pb)
        self.del_pb.clicked.connect(self.del_clicked)

        self.del_all_pb = QPushButton("Delete all scans")
        self.layout.addWidget(self.del_all_pb)
        self.del_all_pb.clicked.connect(self.del_all_clicked)

        self.run_all_pb = QPushButton("Run all scans")
        self.layout.addWidget(self.run_all_pb)
        self.run_all_pb.clicked.connect(self.run_all_clicked)

        self.abort_cb = QCheckBox("Abort on first failure")
        self.layout.addWidget(self.abort_cb)

        # FIXME: allow editing scan parameters
        """
        self.layout.addWidget(QLabel("Output directory"))
        self.output_dir = QLineEdit()
        self.output_dir.setReadOnly(True)
        """

        # Which tab to get config from
        # In advanced setups multiple algorithms are possible
        #label = QLabel("Planner config source")
        #self.layout.addWidget(label)
        #self.pconfig_source_cb = QComboBox()
        #self.layout.addWidget(self.pconfig_source_cb)
        #label.setVisible(False)
        #self.pconfig_source_cb.setVisible(False)

        def load_save_layout():
            layout = QHBoxLayout()

            self.load_config_pb = QPushButton("Load config")
            self.load_config_pb.clicked.connect(self.load_pb_clicked)
            layout.addWidget(self.load_config_pb)

            self.save_config_pb = QPushButton("Save config")
            self.save_config_pb.clicked.connect(self.save_pb_clicked)
            layout.addWidget(self.save_config_pb)

            return layout

        self.layout.addLayout(load_save_layout())

        self.pconfig_cb = QComboBox()
        self.layout.addWidget(self.pconfig_cb)
        self.pconfig_cb.currentIndexChanged.connect(self.update_state)

        self.display = QTextEdit()
        self.display.setReadOnly(True)
        self.layout.addWidget(self.display)
        self.display.setVisible(self.ac.bc.dev_mode())

        self.setLayout(self.layout)

        self.scan_configs = []
        self.scani = 0

        self.batch_cache_load()

    def abort_on_failure(self):
        return self.abort_cb.isChecked()

    def add_pconfig_source(self, widget, name):
        self.pconfig_sources.append(widget)
        #self.pconfig_source_cb.addItem(name)

    def update_state(self):
        if not len(self.scan_configs):
            self.display.setText("None")
        else:
            index = self.pconfig_cb.currentIndex()
            scan_config = self.scan_configs[index]
            s = json.dumps(scan_config,
                           sort_keys=True,
                           indent=4,
                           separators=(",", ": "))
            self.display.setPlainText(s)
        self.batch_cache_save()

    def get_scan_config(self):
        #source = self.pconfig_sources[self.pconfig_source_cb.currentIndex()]
        source = self.pconfig_sources[
            0] if self.pconfig_sources else self.ac.scan.planner
        if source is None:
            return None
        return source.active_planner_widget().get_current_planner_hconfig()

    def add_cb(self, scan_config):
        self.scani += 1
        auto = scan_config.get("auto_setup")
        label = os.path.basename(scan_config["out_dir_config"]["user_basename"])
        if auto:
            start = auto["start"]
            label = ("Auto %s · %s · X %.3f Y %.3f · %s" %
                     (auto["kind"], label, start["x"], start["y"], auto["objective"]))
        self.pconfig_cb.addItem(f"Job # {self.scani}: " + label)

    def add_auto(self, kind):
        from uscope.planner.planner_util import microscope_to_planner_config
        panorama = self.ac.scan.planner
        if panorama is None or not self.ac.is_idle():
            self.ac.log("Batch: load Panorama and wait for the stage to stop")
            return
        setup = {"die": panorama.die_setup_widget,
                 "wafer": panorama.wafer_setup_widget}[kind]
        try:
            values = setup.die_setup.make_input(setup.input.getValues())
            start = dict(self.ac.motion_thread.get_pos_cache())
            axes = set("xyz" if self.ac.microscope.has_z() else "xy")
            if set(start) != axes:
                raise ValueError("Stage position unavailable")
            self.ac.motion.check_valid_position(start)
            out = panorama.planner_widget_xy3p.get_out_dir_j()
            if not out:
                return
            objective = self.ac.objective_config()
            pc = microscope_to_planner_config(self.ac.microscope,
                                              objective=objective)
            self.ac.mw.update_pconfig(pc)
            pc["app"] = dict(app="argus", objective=objective,
                             microscope=self.ac.microscope.name)
        except (ValueError, TypeError) as exc:
            self.ac.log("Cannot add auto %s: %s" % (kind, exc))
            return
        request = dict(kind=kind, values=values, start=start,
                       objective=self.ac.get_active_objective())
        self.append_job(dict(auto_setup=request, pconfig=pc, out_dir_config=out))

    def append_job(self, scan_config):
        self.scan_configs.append(deepcopy(scan_config))
        self.add_cb(scan_config)
        self.pconfig_cb.setCurrentIndex(len(self.scan_configs) - 1)
        self.update_state()

    def add_clicked(self):
        planner = self.ac.scan.planner
        if planner and planner.active_setup():
            self.add_auto(planner.active_setup().kind)
            return
        scan_config = self.get_scan_config()
        if scan_config is None:
            self.ac.log("Batch: failed to get scan config")
            return
        self.append_job(scan_config)

    def del_clicked(self):
        ret = QMessageBox.question(self, "Delete scan",
                                   "Delete selected batch job?",
                                   QMessageBox.Yes | QMessageBox.Cancel,
                                   QMessageBox.Cancel)
        if ret != QMessageBox.Yes:
            return

        if len(self.scan_configs):
            index = self.pconfig_cb.currentIndex()
            del self.scan_configs[index]
            self.pconfig_cb.removeItem(index)
        self.update_state()

    def del_all(self):
        for _i in range(len(self.scan_configs)):
            del self.scan_configs[0]
            self.pconfig_cb.removeItem(0)
        self.scani = 0
        self.update_state()

    def del_all_clicked(self):
        ret = QMessageBox.question(self, "Delete all",
                                   "Delete all batch jobs?",
                                   QMessageBox.Yes | QMessageBox.Cancel,
                                   QMessageBox.Cancel)
        if ret != QMessageBox.Yes:
            return
        self.del_all()

    def run_all_clicked(self):
        if not self.scan_configs:
            return
        message = "Start %d scans?" % len(self.scan_configs)
        if any("auto_setup" in job for job in self.scan_configs):
            message += ("\nAutomatic jobs move to saved XYZ positions and search "
                        "for edges. Check the objective, stage coordinates and clearance.")
        ret = QMessageBox.question(self, "Start scans?", message,
                                   QMessageBox.Yes | QMessageBox.Cancel,
                                   QMessageBox.Cancel)
        if ret != QMessageBox.Yes:
            return

        self.ac.scan.run(deepcopy(self.scan_configs))

    def load_pb_clicked(self):
        directory = self.ac.bc.batch_data_dir()
        filename = QFileDialog.getOpenFileName(None,
                                               "Select input batch config",
                                               directory,
                                               "Batch config (*.json *.j5)")
        if not filename:
            return
        filename = str(filename[0])
        if not filename:
            return
        try:
            j = readj(filename)
            self.del_all()
            self.loadj(j)
        except Exception as e:
            self.ac.log(f"Failed to load script config: {type(e)}: {e}")
            traceback.print_exc()

    def save_pb_clicked(self):
        directory = self.ac.bc.batch_data_dir()
        default_filename = utcnow().isoformat().replace(
            'T', '_').replace(':', '-').split('.')[0] + ".batch.json"
        directory = os.path.join(directory, default_filename)
        filename = QFileDialog.getSaveFileName(None,
                                               "Select output batch config",
                                               directory,
                                               "Batch config (*.json *.j5)")
        if not filename:
            return
        filename = str(filename[0])
        writej(filename, self.scan_configs)

    def batch_cache_save(self):
        s = json.dumps(self.scan_configs,
                       sort_keys=True,
                       indent=4,
                       separators=(",", ": "))
        with open(self.ac.aconfig.batch_cache_fn(), "w") as f:
            f.write(s)

    def loadj(self, j):
        self.scan_configs = list(j)
        for scan_config in self.scan_configs:
            self.add_cb(scan_config)
        self.update_state()

    def batch_cache_load(self):
        fn = self.ac.aconfig.batch_cache_fn()
        if not os.path.exists(fn):
            return
        with open(fn, "r") as f:
            j = json5.load(f)
        self.loadj(j)


class StackingWidget(AWidget):
    """
    Focus stacking options (requires Z)
    """
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._stacker_pconfig = None

        layout = QGridLayout()
        row = 0
        """
        Some quick tests around 20x indicated +/- 0.010 w/ 2 um steps is good
        """

        layout.addWidget(QLabel("Mode"), row, 0)
        self.stack_cb = QComboBox()
        layout.addWidget(self.stack_cb, row, 1)
        self.stack_cb.addItem("A: None")
        self.stack_cb.addItem("B: Manual")
        self.stack_cb.addItem("C: die normal")
        self.stack_cb.addItem("D: die double distance")
        self.stack_cb.addItem("E: die double steps")
        row += 1

        layout.addWidget(QLabel("Stack drift correction?"), row, 0)
        self.stack_drift_cb = QCheckBox()
        layout.addWidget(self.stack_drift_cb, row, 1)
        row += 1

        layout.addWidget(QLabel("+/- each side distance"), row, 0)
        self.stacker_distance_le = QLineEdit("")
        layout.addWidget(self.stacker_distance_le, row, 1)
        row += 1

        # Set to non-0 to activate
        layout.addWidget(QLabel("+/- each side snapshots (+1 center)"), row,
                         0)
        self.stacker_number_le = QLineEdit("")
        layout.addWidget(self.stacker_number_le, row, 1)
        row += 1

        label = QLabel("Stack with")
        layout.addWidget(label, row, 0)
        self.stacker_cb = QComboBox()
        tip = "Merges the images of each focus stack, snapshots and scans"
        for i, plugin in enumerate(stackers.STACKERS):
            self.stacker_cb.addItem(stackers.title(plugin), plugin)
            why = stackers.unavailable(plugin)
            if why:
                self.stacker_cb.model().item(i).setEnabled(False)
                self.stacker_cb.setItemData(i, why, Qt.ToolTipRole)
                tip += f"\n{stackers.title(plugin)}: {why}"
        label.setToolTip(tip)
        self.stacker_cb.setToolTip(tip)
        self.set_stack_plugin(self.ac.usc.ipp.stack_plugin())
        layout.addWidget(self.stacker_cb, row, 1)
        row += 1

        layout.setRowStretch(row, 1)
        self.setLayout(layout)

    def stack_plugin(self):
        return self.stacker_cb.currentData()

    def set_stack_plugin(self, plugin):
        index = self.stacker_cb.findData(plugin)
        # Not available (anymore): keep the current one
        if index >= 0 and self.stacker_cb.model().item(index).isEnabled():
            self.stacker_cb.setCurrentIndex(index)

    def update_pconfig_stack(self, pconfig):
        images_pm = int(str(self.stacker_number_le.text()))
        distance_pm = float(self.stacker_distance_le.text())
        if not images_pm or distance_pm == 0.0:
            self._stacker_pconfig = None
            return
        # +/- but always add the center plane
        images_per_stack = 1 + 2 * images_pm
        stacker_pconfig = {
            #"relative": "center",
            "number": images_per_stack,
            "distance": 2 * distance_pm,
            # Read back by post-processing from uscan.json, see stackers.py
            "plugin": self.stack_plugin(),
        }
        pconfig["points-stacker"] = stacker_pconfig
        self._stacker_pconfig = stacker_pconfig
        if self.stack_drift_cb.isChecked():
            pconfig["stacker-drift"] = {}

    def stacker_pconfig(self):
        return self._stacker_pconfig

    def _update_pconfig(self, pconfig):
        self.update_pconfig_stack(pconfig)

    def image_stacking_enabled(self):
        images_pm = int(str(self.stacker_number_le.text()))
        distance_pm = float(self.stacker_distance_le.text())
        return bool(images_pm and distance_pm != 0.0)

    def image_stacking_pm_n(self):
        return int(str(self.stacker_number_le.text()))

    def drift_correction_enabled(self):
        return self.stack_drift_cb.isChecked()

    def _post_ui_init(self):
        self.ac.objectiveChanged.connect(self.update_stack_mode)
        self.stack_cb.currentIndexChanged.connect(self.update_stack_mode)
        self.update_stack_mode()

    def _cache_save(self, cachej):
        cachej["stacking"] = {
            "images_pm": self.stacker_number_le.text(),
            "distance_pm": self.stacker_distance_le.text(),
            "mode_index": self.stack_cb.currentIndex(),
            "drift_correction": self.stack_drift_cb.isChecked(),
            "plugin": self.stack_plugin(),
        }

    def _cache_load(self, cachej):
        # Was under the Advanced tab
        stacking = cachej.get("stacking") or cachej.get("advanced", {}).get(
            "stacking", {})
        self.stacker_number_le.setText(stacking.get("images_pm", "0"))
        self.stacker_distance_le.setText(stacking.get("distance_pm", "0.0"))
        self.stack_cb.setCurrentIndex(stacking.get("mode_index", 0))
        self.stack_drift_cb.setChecked(stacking.get("drift_correction", 0))
        # Was Panorama => Post-processing => Stack with
        self.set_stack_plugin(
            stacking.get("plugin",
                         cachej.get("imaging", {}).get("stack_plugin")))

    def update_stack_mode(self, *args):
        mode = self.stack_cb.currentIndex()

        # Manual
        if mode == 1:
            self.stacker_distance_le.setEnabled(True)
            self.stacker_number_le.setEnabled(True)
        # Either disable or auto set
        else:
            self.stacker_distance_le.setEnabled(False)
            self.stacker_number_le.setEnabled(False)

        def setup_die_step(distance_mult, step_mult):
            stacker = AutoStacker(microscope=self.ac.microscope)
            objective_config = self.ac.objective_config()
            assert objective_config
            params = stacker.calc_die_parameters(objective_config,
                                                 distance_mult, step_mult)
            self.stacker_distance_le.setText("%0.6f" % params["pm_distance"])
            self.stacker_number_le.setText("%u" % params["pm_steps"])

        # Disabled
        if mode == 0:
            self.stacker_distance_le.setText("0.0")
            self.stacker_number_le.setText("0")
        # Manual
        elif mode == 1:
            pass
        # Normal
        elif mode == 2:
            setup_die_step(1, 1)
        # Double distance
        elif mode == 3:
            # Keep step size constant => add more steps
            setup_die_step(2, 2)
        # Double step
        elif mode == 4:
            setup_die_step(1, 2)
        else:
            assert 0, "unknown mode"

    def _poll_misc(self):
        # Update cache for snapshot configuration
        try:
            self.update_pconfig_stack({})
        except ValueError:
            pass


class StabilizationWidget(AWidget):
    """
    Average several frames per capture to reduce noise / vibration
    """
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self._stabilization_pconfig = None
        layout = QGridLayout()
        row = 0

        layout.addWidget(QLabel("Image stabilization"), row, 0)
        self.image_stabilization_cb = QComboBox()
        self.image_stabilization_cb_map = {
            0: 1,
            1: 3,
            2: 9,
            3: 27,
            4: 100,
            5: 1000,
        }
        self.image_stabilization_cb.addItem("1 (off)")
        self.image_stabilization_cb.addItem("3")
        self.image_stabilization_cb.addItem("9")
        self.image_stabilization_cb.addItem("27")
        self.image_stabilization_cb.addItem("100")
        self.image_stabilization_cb.addItem("1000")
        layout.addWidget(self.image_stabilization_cb, row, 1)
        row += 1

        layout.setRowStretch(row, 1)
        self.setLayout(layout)

    def image_stabilization_pconfig(self):
        return self._stabilization_pconfig

    def get_image_stablization(self):
        return self.image_stabilization_cb_map[
            self.image_stabilization_cb.currentIndex()]

    def _update_pconfig(self, pconfig):
        image_stabilization = self.get_image_stablization()
        stabilization_pconfig = None
        if image_stabilization > 1:
            stabilization_pconfig = {
                "n": image_stabilization,
            }
            pconfig["image-stabilization"] = stabilization_pconfig
        self._stabilization_pconfig = stabilization_pconfig

    def image_stablization_enabled(self):
        return self.get_image_stablization() > 1

    def _cache_save(self, cachej):
        cachej["stabilization"] = {
            "image_stabilization": self.image_stabilization_cb.currentIndex(),
        }

    def _cache_load(self, cachej):
        # Was under the (removed) Advanced tab
        j = cachej.get("stabilization") or cachej.get("advanced", {})
        self.image_stabilization_cb.setCurrentIndex(
            j.get("image_stabilization", 0))

    def _poll_misc(self):
        # Update caches for snapshot configuration
        try:
            tmp_pconfig = {}
            self._update_pconfig(tmp_pconfig)
        except ValueError:
            pass


class JoystickListener(QPushButton):
    """
    Widget that maintains state of joystick enabled/disabled.
    """
    def __init__(self, label, parent=None):
        super().__init__(label, parent=parent)
        self.parent = parent
        self.setCheckable(True)
        self.setIcon(QIcon(config.GUI.icon_files["gamepad"]))
        # should be enabled by default?
        # if in bad position could crash system
        # probably better to make enabling explicit
        self.setChecked(False)
        # pressed captures our toggle => creates loop
        self.clicked.connect(self.was_pressed)

    def was_pressed(self):
        # It's already toggled when we get here
        if self.isChecked():
            self.parent.ac.joystick_thread.enable()
        else:
            self.parent.ac.joystick_thread.disable()


class JogListener(QPushButton):
    """
    Widget that listens for WSAD keys for linear stage movement
    """
    # Native styles (ex: gtk2) ignore QPalette.Button
    # A border must be set or the native bevel is still drawn on top,
    # leaving only the edges colored
    FOCUS_STYLESHEET = """
        QPushButton {
            color: black;
            background-color: yellow;
            border: 2px solid #b08800;
            border-radius: 4px;
            padding: 2px;
        }
        QPushButton:hover {
            background-color: #ffff66;
        }
        QPushButton:pressed {
            background-color: #e0c000;
        }
    """

    def __init__(self, label, parent=None):
        super().__init__(label, parent=parent)
        self.parent = parent
        self.setIcon(QIcon(config.GUI.icon_files["jog"]))

    def keyPressEvent(self, event):
        self.parent.keyPressEventCaptured(event)

    def keyReleaseEvent(self, event):
        self.parent.keyReleaseEventCaptured(event)

    def focusInEvent(self, event):
        """
        Clearly indicate movement starting
        """
        super().focusInEvent(event)
        # Styled size hint differs from native: don't let layout jump
        self.unfocused_minimum_size = self.minimumSize()
        self.setMinimumSize(self.size())
        self.setStyleSheet(self.FOCUS_STYLESHEET)

    def focusOutEvent(self, event):
        """
        Clearly indicate movement stopping
        """
        super().focusOutEvent(event)
        # Back to native look
        self.setStyleSheet("")
        self.setMinimumSize(
            getattr(self, "unfocused_minimum_size", QSize(0, 0)))


class HLinearSlider100(QSlider):
    def __init__(self, default, parent=None):
        super().__init__(Qt.Horizontal, parent=parent)
        self.setMinimum(1)
        self.setMaximum(100)
        self.setValue(default)
        self.setTickPosition(QSlider.TicksBelow)
        self.setTickInterval(10)
        self.setFocusPolicy(Qt.NoFocus)


"""
Slider is displayed as log scale ticks 1, 10, 100
    Represents percent of max velocity to use
Internal state is 1 to 100 linear (fraction moved across)
However, actual moves need to get scaled by the
"""


class JogSlider(QWidget):
    def __init__(self, ac, parent=None):
        super().__init__(parent=parent)

        self.ac = ac

        # log scaled to slider
        self.jog_cur = None

        self.jog_min = 0.1
        self.jog_max = 100
        self.slider_min = 1
        self.slider_max = 100
        # As fraction of slider max value
        self.slider_adjust_factor = 0.1

        self.layout = QVBoxLayout()

        def labels():
            self.label_layout = QHBoxLayout()
            self.update_label_layout(False)
            return self.label_layout

        self.layout.addLayout(labels())

        self.slider = QSlider(Qt.Horizontal)
        self.slider.setMinimum(self.slider_min)
        self.slider.setMaximum(self.slider_max)
        self.slider.setValue(self.slider_max // 2)
        self.slider.setTickPosition(QSlider.TicksBelow)
        self.slider.setTickInterval(33)
        # Send keyboard events to CNC navigation instead
        self.slider.setFocusPolicy(Qt.NoFocus)
        self.layout.addWidget(self.slider)

        self.setLayout(self.layout)

    def update_label_layout(self, fine):
        # Clear layout
        for i in reversed(range(self.label_layout.count())):
            self.label_layout.itemAt(i).widget().setParent(None)

        if fine:
            labels = ("0.1", "1", "10")
        else:
            labels = ("0.1", "1", "10", "100")
        for _labeli, s in enumerate(labels):
            label = QLabel(s)
            """
            2023-10-25: centered on all looks best
            if labeli == 0:
                label.setAlignment(Qt.AlignLeft)
            elif labeli == len(labels) - 1:
                label.setAlignment(Qt.AlignRight)
            else:
                label.setAlignment(Qt.AlignCenter)
            """
            label.setAlignment(Qt.AlignCenter)
            self.label_layout.addWidget(label)

    def get_jog_percentage(self):
        verbose = 0
        slider_val = float(self.slider.value())
        v = math.log(slider_val, 10)
        log_delta = math.log(self.slider_max, 10) - math.log(
            self.slider_min, 10)
        verbose and print('delta', log_delta, math.log(self.jog_max, 10),
                          math.log(self.jog_min, 10))
        # Scale in log space
        log_scalar = (math.log(self.jog_max, 10) -
                      math.log(self.jog_min, 10)) / log_delta
        v = math.log(self.jog_min, 10) + v * log_scalar
        # Convert back to linear space
        v = 10**v
        ret = max(min(v, self.jog_max), self.jog_min)
        verbose and print("jog: slider %u => jog %u (was %u)" %
                          (slider_val, ret, v))
        return ret

    def get_jog_fraction(self):
        """
        Return a proportion of how to scale the jog (0 to 1.0)
        No fine scaling applied
        """
        return self.get_jog_percentage() / self.jog_max

    def increase_key(self):
        slider_val = int(
            min(
                self.slider_max,
                float(self.slider.value()) +
                self.slider_max * self.slider_adjust_factor))
        self.slider.setValue(slider_val)

    def decrease_key(self):
        slider_val = int(
            max(
                self.slider_min,
                float(self.slider.value()) -
                self.slider_max * self.slider_adjust_factor))
        self.slider.setValue(slider_val)

    def jog_slider_raw(self):
        return int(self.slider.value())

    def set_jog_slider_raw(self, v):
        self.slider.setValue(int(v))

    def set_jog_slider(self, val):
        # val is expected to be between 0.0 to 1.0
        val_min = 0
        val_max = 1.0
        if val == 0:
            self.slider.setValue(self.slider_min)
            return
        old_range = val_max - val_min
        new_range = self.slider_max - self.slider_min
        new_value = ((
            (val - val_min) * new_range) / old_range) + self.slider_min
        self.slider.setValue(int(new_value))


class TopMotionWidget(AWidget):
    def __init__(self, ac, aname=None, parent=None):
        super().__init__(ac, aname=aname, parent=parent)

        self.fine_move = False
        # Used to switch back and forth + save
        self.slider_last_coarse = None
        self.slider_last_fine = None

        self.axis_map = {
            # Upper left origin
            Qt.Key_A: ("x", -1),
            Qt.Key_D: ("x", 1),
            Qt.Key_S: ("y", -1),
            Qt.Key_W: ("y", 1),
        }
        if self.ac.microscope.has_z():
            self.axis_map.update({
                Qt.Key_Q: ("z", -1),
                Qt.Key_E: ("z", 1),
            })
        # Poll time misses quick presses
        # https://github.com/Labsmore/pyuscope/issues/300
        self.jog_last_presses = {}

        self.last_send = time.time()
        # Can be used to invert keyboard, joystick XY inputs
        self.kj_xy_scalar = 1.0
        # self.max_velocities = None

        self.keys_up = {}

    def statistics_getj(self, statj):
        j = statj.setdefault("argus", {})
        j["keyboard_slow_jogs"] = self.jog_controller.slow_jogs

    # Used to invert XY for user preference
    def set_kj_xy_scalar(self, val):
        self.kj_xy_scalar = val

    def _initUI(self):
        self.joystick_listener = None
        if self.ac.joystick_thread:
            self.joystick_listener = JoystickListener("  Joystick Control",
                                                      self)

        layout = QHBoxLayout()

        self.listener = JogListener("XXX", self)
        self.update_jog_text()
        layout.addWidget(self.listener)
        if self.joystick_listener:
            layout.addWidget(self.joystick_listener)
        self.slider = JogSlider(ac=self.ac)
        layout.addWidget(self.slider)

        self.setLayout(layout)

    def _post_ui_init(self):
        # self.max_velocities = self.ac.motion_thread.motion.get_max_velocities()
        self.jog_controller = self.ac.motion_thread.get_jog_controller(0.2)
        self.ac.microscope.statistics.add_getj(self.statistics_getj)

    def update_slider_cache(self):
        if self.fine_move:
            self.slider_last_fine = self.slider.jog_slider_raw()
        else:
            self.slider_last_coarse = self.slider.jog_slider_raw()

    def update_slider_from_last(self):
        if not self.fine_move and self.slider_last_coarse is not None:
            self.slider.set_jog_slider_raw(self.slider_last_coarse)
        if self.fine_move and self.slider_last_fine is not None:
            self.slider.set_jog_slider_raw(self.slider_last_fine)

    def toggle_fine(self):
        self.update_slider_cache()
        self.fine_move = not self.fine_move
        self.slider.update_label_layout(self.fine_move)
        self.update_jog_text()
        self.update_slider_from_last()

    def update_jog_text(self):
        if self.fine_move:
            label = "Jog\n(fine)"
        else:
            label = "Jog\n(coarse)"
        self.listener.setText(label)

    def _cache_save(self, cachej):
        # not listening to slide events...
        self.update_slider_cache()
        j = {}
        j["fine_move"] = self.fine_move
        j["slider_last_fine"] = self.slider_last_fine
        j["slider_last_coarse"] = self.slider_last_coarse
        cachej["top-motion"] = j

    def _cache_load(self, cachej):
        j = cachej.get("top-motion", {})

        self.fine_move = j.get("fine_move", False)
        self.slider_last_fine = j.get("slider_last_fine")
        self.slider_last_coarse = j.get("slider_last_coarse")
        self.update_jog_text()
        self.update_slider_from_last()

    def keyPressEventCaptured(self, event):
        k = event.key()
        # Ignore duplicates, want only real presses
        # if 0 and event.isAutoRepeat():
        #     return

        self.keys_up[k] = True
        self.jog_last_presses[k] = True
        if k == Qt.Key_F:
            self.toggle_fine()
        elif k == Qt.Key_Z:
            self.slider.decrease_key()
        elif k == Qt.Key_C:
            self.slider.increase_key()
        else:
            event.ignore()
            return
            # print("unknown key %s" % (k, ))
        event.accept()

    def keyReleaseEventCaptured(self, event):
        # Don't move around with moving around text boxes, etc
        # if not self.video_container.hasFocus():
        #    return
        k = event.key()
        self.keys_up[k] = False

        # Hmm larger GUI doesn't get these if this handler is active
        if k == Qt.Key_Escape:
            self.ac.motion_thread.stop()

        # Ignore duplicates, want only real presses
        if event.isAutoRepeat():
            return

    def update_jogging(self):
        joystick = self.ac.microscope.joystick
        if joystick:
            slider_val = self.slider.get_jog_fraction()
            joystick.config.set_volatile_scalars({
                "x":
                self.kj_xy_scalar * slider_val,
                "y":
                self.kj_xy_scalar * slider_val,
                "z":
                self.kj_xy_scalar * slider_val,
            })

        # Check keyboard jogging state
        jogs = dict([(axis, 0.0)
                     for axis in self.ac.motion_thread.motion.axes()])
        for k, (axis, keyboard_sign) in self.axis_map.items():
            # not all systems have z
            if axis not in jogs:
                continue

            if not (self.keys_up.get(k, False)
                    or self.jog_last_presses.get(k, False)):
                continue

            fine_scalar = 1.0
            # FIXME: now that using real machine units need to revisit this
            if self.fine_move:
                fine_scalar = 0.1
            jog_val = keyboard_sign * self.kj_xy_scalar * fine_scalar * self.slider.get_jog_fraction(
            )
            jogs[axis] = jog_val

        self.jog_controller.update(jogs)
        self.jog_last_presses = {}

    def _poll_misc(self):
        self.update_jogging()


class TopWidget(AWidget):
    def _initUI(self):
        layout = QHBoxLayout()

        self.stop_pb = QPushButton("STOP")
        self.stop_pb.setStyleSheet(
            "QPushButton { background-color: #a8504c; color: white; "
            "font-weight: bold; }"
            "QPushButton:pressed { background-color: #86403c; }")
        self.stop_pb.clicked.connect(self.stop_pushed)
        layout.addWidget(self.stop_pb)

        self.motion_widget = TopMotionWidget(ac=self.ac,
                                             aname="motion",
                                             parent=self)
        layout.addWidget(self.motion_widget)

        def right_layout():
            layout = QVBoxLayout()

            self.pos_label = QLabel("")
            layout.addWidget(self.pos_label)

            self.autofocus_pb = QPushButton("Autofocus")
            self.autofocus_pb.clicked.connect(self.autofocus_pushed)
            layout.addWidget(self.autofocus_pb)

            return layout

        layout.addLayout(right_layout())

        self.machine_status_pb = MachineStatusButton(ac=self.ac, parent=self)
        layout.addWidget(self.machine_status_pb)

        self.setLayout(layout)
        self.ac.scan.runningChanged.connect(self.scan_running_changed)

    def scan_running_changed(self, running):
        self.autofocus_pb.setEnabled(not running)

    def _post_ui_init(self):
        # Motion widget buttons don't exist until its initUI()
        size = self.machine_status_pb.sizeHint()
        buttons = [self.stop_pb, self.motion_widget.listener]
        if self.motion_widget.joystick_listener:
            buttons.append(self.motion_widget.joystick_listener)
        for button in buttons:
            button.setMinimumSize(size)

    def stop_pushed(self):
        self.ac.log("System stop requested")
        self.ac.microscope.stop()

    def autofocus_pushed(self):
        self.ac.image_processing_thread.auto_focus(self.ac.objective_config())

    def _poll_misc(self):
        last_pos = self.ac.motion_thread.get_pos_cache()
        if last_pos is not None:
            self.update_pos(last_pos)
        self.machine_status_pb.poll()

    def update_pos(self, pos):
        got = self.ac.usc.motion.format_positions(pos)
        self.pos_label.setText(got)

    '''
    def _cache_save(self, cachej):
        j = {}
        cachej["top"] = j

    def _cache_load(self, cachej):
        j = cachej.get("top", {})
    '''


class MachineStatusButton(QPushButton):
    """
    Green while motion is OK, red on a motion alarm (ex: limit switch hit)
    Details go to the log. Click while red to recover (re-home / unlock)
    Call poll() periodically from the GUI thread
    """
    recoverDone = pyqtSignal(object)

    def __init__(self, ac, parent=None):
        super().__init__(parent)
        self.ac = ac
        self.alarm = None
        self.clicked.connect(self.recover_clicked)
        # Motion thread => GUI thread
        self.recoverDone.connect(self.recover_done)
        self.set_ok()

    def set_ok(self):
        self.setText("Machine\nOK")
        self.setStyleSheet("QPushButton { background-color: #5a8a5e; "
                           "color: white; font-weight: bold; }")
        self.setToolTip("Motion controller OK")

    def set_alarm(self, alarm):
        if alarm["recovering"]:
            self.setText("Machine\n" + alarm["recover"] + "...")
        else:
            self.setText("Machine\nALARM")
        self.setStyleSheet("QPushButton { background-color: #c00000; "
                           "color: white; font-weight: bold; }")
        self.setToolTip(
            f"{alarm['message']}\nClick to {alarm['recover'].lower()}")

    def log_alarm(self, alarm):
        self.ac.log("")
        self.ac.log("Machine status: ALARM")
        self.ac.log("  " + alarm["message"])
        if alarm["limit_pins"]:
            self.ac.log(f"  Limit switch input active: {alarm['limit_pins']}")
        self.ac.log("  Motion is disabled. Fix the cause (ex: move the stage "
                    "off the limit switch by hand)")
        self.ac.log(f"  Then click the Machine status button to "
                    f"{alarm['recover'].lower()}")

    def poll(self):
        motion_thread = self.ac.motion_thread
        alarm = motion_thread.alarm() if motion_thread else None
        if alarm == self.alarm:
            return
        last = self.alarm
        self.alarm = alarm
        if alarm is None:
            self.set_ok()
            if last is not None:
                self.ac.log("Machine status: OK")
            return
        self.set_alarm(alarm)
        if last is None or last["message"] != alarm["message"] or (
                alarm["limit_pins"]
                and alarm["limit_pins"] != last["limit_pins"]):
            self.log_alarm(alarm)
        elif last["limit_pins"] and not alarm["limit_pins"]:
            self.ac.log(f"Machine status: limit switch released. Click the "
                        f"Machine status button to "
                        f"{alarm['recover'].lower()}")

    def recover_clicked(self):
        if self.alarm is None:
            self.ac.log("Machine status: OK")
            return
        if self.alarm["recovering"]:
            return
        name = self.alarm["recover"]
        # Homing moves the stage. Unlock doesn't
        if name != "Unlock":
            ret = QMessageBox.warning(
                self.window(), name,
                "Home the stage? Ensure system is clear of fingers, "
                "cables, etc before proceeding",
                QMessageBox.Ok | QMessageBox.Cancel, QMessageBox.Cancel)
            if ret != QMessageBox.Ok:
                return
        self.ac.log(f"Motion alarm: {name} requested")
        self.ac.motion_thread.alarm_recover(
            callback=lambda _command, _args, ret: self.recoverDone.emit(ret))
        self.poll()

    def recover_done(self, ret):
        name = self.alarm["recover"] if self.alarm else "Recovery"
        if isinstance(ret, BaseException):
            self.ac.log(f"Machine status: {name} failed: {ret}")
        elif name == "Unlock":
            self.ac.log("Machine status: unlocked. Position may be off since "
                        "the stage was stopped abruptly")
        self.poll()


class ImageViewerDialog(QDialog):
    """
    Non-modal window to display a PIL image
    Must be created on the GUI thread
    """
    def __init__(self, im, title="Image", parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setAttribute(Qt.WA_DeleteOnClose)

        im = im.convert("RGBA")
        # QImage does not copy the buffer, so keep it alive
        self._data = im.tobytes("raw", "RGBA")
        qim = QImage(self._data, im.size[0], im.size[1], im.size[0] * 4,
                     QImage.Format_RGBA8888)

        label = QLabel()
        label.setPixmap(QPixmap.fromImage(qim))
        scroll = QScrollArea()
        scroll.setWidget(label)

        layout = QVBoxLayout(self)
        layout.addWidget(scroll)
        self.setLayout(layout)
        self.resize(min(im.size[0] + 40, 1200), min(im.size[1] + 40, 900))


class AnnotateImage(QLabel):
    """
    A custom class which overrides the painting method to allow annotations
    on the base image
    """

    Modes = Enum('Modes', ['SELECT', 'RULER'])
    # Screen pixels
    SELECT_RADIUS = 6
    DRAG_THRESHOLD = 5
    TICK_LEN = 6

    def __init__(self, filename=None):
        super().__init__()
        self.filename = filename
        self.mode = self.Modes.SELECT
        # Points are in image pixel coordinates so they are independent of zoom
        self.measurements = []
        self.point_a = None
        self.press_pos = None
        self.cursor_pos = None
        self.selected_index = -1
        self._pixel_conversion = 1.0
        self.line_color = QColor(255, 220, 0)
        self.selected_color = QColor(60, 255, 60)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.ClickFocus)

    @property
    def pixel_conversion(self):
        return self._pixel_conversion

    @pixel_conversion.setter
    def pixel_conversion(self, value):
        self._pixel_conversion = value
        self.update()  # Repaint when conversion updated

    def image_scale(self):
        """
        Widget pixels per image pixel
        """
        pixmap = self.pixmap()
        if pixmap is None or pixmap.isNull() or pixmap.width() == 0:
            return 1.0
        return self.width() / pixmap.width()

    def to_image(self, pos):
        return QPointF(pos) / self.image_scale()

    def to_widget(self, point):
        return point * self.image_scale()

    def add_measurement(self, value):
        self.measurements.append(value)

    def measurement_text(self, a, b):
        distance = math.hypot(a.x() - b.x(), a.y() - b.y())
        distance_um = self.pixel_conversion * distance
        return format_mm_3dec(distance_um / 1000)

    # Check if the current pos selects a target
    def select(self, pos):
        pos = (pos.x(), pos.y())
        self.selected_index = -1
        best = self.SELECT_RADIUS
        for n, m in enumerate(self.measurements):
            if m[0] == "Line":
                start = self.to_widget(m[1])
                end = self.to_widget(m[2])
                distance = point_segment_distance(pos, (start.x(), start.y()),
                                                  (end.x(), end.y()))
                if distance <= best:
                    best = distance
                    self.selected_index = n

        self.update()

    def delete_selected(self):
        if self.selected_index == -1:
            return
        try:
            del self.measurements[self.selected_index]
        except IndexError:
            pass
        self.selected_index = -1
        self.update()

    def cancel_pending(self):
        """
        Drop a half placed ruler or the selection
        Return True if there was something to cancel
        """
        if self.point_a is not None:
            self.point_a = None
            self.update()
            return True
        if self.selected_index != -1:
            self.selected_index = -1
            self.update()
            return True
        return False

    def set_mode(self, value: int):
        self.mode = value
        # Reset vars when mode change
        self.point_a = None
        self.press_pos = None
        self.update()

    def paintEvent(self, e):
        # Make sure to paint the image first
        super().paintEvent(e)

        # Now draw the measurements
        qp = QPainter()
        qp.begin(self)
        qp.setRenderHint(QPainter.Antialiasing)
        font = QFont(self.font())
        font.setBold(True)
        qp.setFont(font)
        fm = QFontMetrics(font)
        visible = self.visibleRegion().boundingRect()
        if visible.isEmpty():
            visible = self.rect()
        outline_color = QColor(0, 0, 0, 180)

        def draw_outlined(color, width, style, draw):
            # Dark outline under the colored stroke keeps it visible on both
            # bright and dark images
            for c, w in ((outline_color, width + 2), (color, width)):
                pen = QPen(c, w, style)
                pen.setCapStyle(Qt.RoundCap)
                qp.setPen(pen)
                draw()

        def draw_point(point, color):
            draw_outlined(
                color, 2, Qt.SolidLine, lambda: qp.drawEllipse(
                    point, self.TICK_LEN / 2, self.TICK_LEN / 2))

        def draw_label(start, end, text, color):
            pad = 3
            size = (fm.horizontalAdvance(text) + 2 * pad,
                    fm.height() + 2 * pad)
            # Keep labels in view while scrolled, but don't pile labels of
            # off screen rulers up along the edge
            bounds_rect = self.rect()
            if visible.contains(((start + end) / 2).toPoint()):
                bounds_rect = visible
            bounds = (bounds_rect.x(), bounds_rect.y(), bounds_rect.width(),
                      bounds_rect.height())
            x, y, w, h = label_rect((start.x(), start.y()), (end.x(), end.y()),
                                    size,
                                    bounds=bounds)
            rect = QRectF(x, y, w, h)
            qp.setPen(QPen(color, 1))
            qp.setBrush(QColor(0, 0, 0, 170))
            qp.drawRoundedRect(rect, 3, 3)
            qp.setBrush(Qt.NoBrush)
            qp.setPen(Qt.white)
            qp.drawText(rect, Qt.AlignCenter, text)

        def draw_labelled_line(a, b, color, style=Qt.SolidLine):
            start = self.to_widget(a)
            end = self.to_widget(b)
            nx, ny = label_normal((start.x(), start.y()), (end.x(), end.y()))
            tick = QPointF(nx, ny) * self.TICK_LEN

            def draw():
                qp.drawLine(start, end)
                qp.drawLine(start - tick, start + tick)
                qp.drawLine(end - tick, end + tick)

            draw_outlined(color, 2, style, draw)
            draw_label(start, end, self.measurement_text(a, b), color)

        for n, m in enumerate(self.measurements):
            color = self.line_color
            if n == self.selected_index:
                color = self.selected_color
            if m[0] == "Line":
                draw_labelled_line(m[1], m[2], color)

        if self.point_a is not None:
            if self.cursor_pos is not None:
                draw_labelled_line(self.point_a,
                                   self.to_image(self.cursor_pos),
                                   self.line_color, Qt.DashLine)
            else:
                draw_point(self.to_widget(self.point_a), self.line_color)

        qp.end()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self.mode == self.Modes.RULER:
            self.press_pos = event.pos()

    def mouseMoveEvent(self, event):
        pos = event.pos()
        self.cursor_pos = pos
        # Press and drag also places a ruler
        if self.point_a is None and self.press_pos is not None and math.hypot(
                pos.x() - self.press_pos.x(),
                pos.y() - self.press_pos.y()) >= self.DRAG_THRESHOLD:
            self.point_a = self.to_image(self.press_pos)
        if self.point_a is not None:
            self.update()

    def leaveEvent(self, event):
        self.cursor_pos = None
        if self.point_a is not None:
            self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.RightButton:
            self.cancel_pending()
            return
        if event.button() != Qt.LeftButton:
            return
        self.press_pos = None

        # Try to find a selectable
        if self.mode == self.Modes.SELECT:
            self.select(event.pos())
            return

        if self.mode == self.Modes.RULER:
            pos = event.pos()
            if self.point_a is None:
                self.point_a = self.to_image(pos)
                self.update()
                return
            start = self.to_widget(self.point_a)
            # Ignore zero length rulers from clicking the first point again
            if math.hypot(pos.x() - start.x(),
                          pos.y() - start.y()) < self.DRAG_THRESHOLD:
                return
            self.add_measurement(["Line", self.point_a, self.to_image(pos)])
            self.point_a = None

        self.update()

    def undo(self):
        if self.point_a is not None:
            self.cancel_pending()
            return
        try:
            self.measurements.pop()
        except IndexError:
            # No more actions to undo
            return
        if self.selected_index >= len(self.measurements):
            self.selected_index = -1
        self.update()

    def clear_all(self):
        self.measurements = []
        self.point_a = None
        self.press_pos = None
        self.selected_index = -1
        self.update()


class MeasureTab(ArgusTab):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        layout = QGridLayout()
        row = 0

        def stack_gb():
            layout = QGridLayout()
            row = 0

            # Opening images is not supported at this time
            # Need metadata (EXIF, etc) support
            if 0:
                hbox = QHBoxLayout()
                self.open_image_pb = QPushButton("Open")
                self.open_image_pb.clicked.connect(self.open)
                hbox.addWidget(self.open_image_pb)
                hbox.addStretch()
                layout.addLayout(hbox, row, 0)
            row += 1
            self.annotate_image = AnnotateImage()
            self.annotate_image.setBackgroundRole(QPalette.Base)
            self.annotate_image.setSizePolicy(QSizePolicy.Ignored,
                                              QSizePolicy.Ignored)
            self.annotate_image.setScaledContents(True)
            self.sa_image = QScrollArea()
            self.sa_image.setBackgroundRole(QPalette.Dark)
            self.sa_image.setAlignment(Qt.AlignCenter)
            self.sa_image.setWidget(self.annotate_image)
            self.sa_image.setVisible(False)
            self.sa_image.viewport().installEventFilter(self)
            layout.addWidget(self.sa_image, row, 0)
            self.no_image_label = QLabel("Take a snapshot to measure it here")
            self.no_image_label.setAlignment(Qt.AlignCenter)
            layout.addWidget(self.no_image_label, row, 0)
            self.pb_grid = QVBoxLayout()
            self.ruler_pb = QPushButton("Ruler")
            self.ruler_pb.setCheckable(True)
            self.ruler_pb.setToolTip(
                "On: click two points (or drag) to measure\n"
                "Off: click a ruler to select it, Del to delete")
            self.ruler_pb.clicked.connect(self.on_ruler)
            self.pb_grid.addWidget(self.ruler_pb)
            self.fit_cb = QCheckBox("Fit to window")
            self.fit_cb.setToolTip(
                "Shrink large images to fit. Uncheck for 1:1 pixels")
            self.fit_cb.setChecked(True)
            self.fit_cb.stateChanged.connect(self.update_zoom)
            self.pb_grid.addWidget(self.fit_cb)
            self.pb_grid.addStretch()
            help_label = QLabel("Ctrl+Z: undo\n"
                                "Esc / right click: cancel\n"
                                "Del: delete selected")
            self.pb_grid.addWidget(help_label)
            self.scale_label = QLabel("")
            self.pb_grid.addWidget(self.scale_label)
            self.undo_pb = QPushButton("Undo")
            self.undo_pb.clicked.connect(self.on_undo)
            self.pb_grid.addWidget(self.undo_pb)
            self.clear_all_pb = QPushButton("Clear All")
            self.clear_all_pb.clicked.connect(self.annotate_image.clear_all)
            self.pb_grid.addWidget(self.clear_all_pb)
            layout.addLayout(self.pb_grid, row, 1)
            layout.setColumnStretch(0, 1)

            gb = QGroupBox("")
            gb.setLayout(layout)
            return gb

        layout.addWidget(stack_gb(), row, 0)
        self.setLayout(layout)

        # Add hotkeys
        self.shortcut = QShortcut(QKeySequence("Ctrl+Z"), self)
        self.shortcut.activated.connect(self.on_undo)
        self.shortcut = QShortcut(QKeySequence("Del"), self)
        self.shortcut.activated.connect(self.annotate_image.delete_selected)
        self.shortcut = QShortcut(QKeySequence("Esc"), self)
        self.shortcut.activated.connect(self.annotate_image.cancel_pending)

        self.ac.snapshotCaptured.connect(self.snapshot_processed)

    @pyqtSlot()
    def on_undo(self):
        self.annotate_image.undo()

    def on_ruler(self, event):
        """
        Toggle ruler mode
        """
        if self.ruler_pb.isChecked():
            self.annotate_image.set_mode(self.annotate_image.Modes.RULER)
            self.ruler_pb.setStyleSheet(
                "color: white; background-color: green;")
        else:
            self.annotate_image.set_mode(self.annotate_image.Modes.SELECT)
            self.ruler_pb.setStyleSheet("")

    def eventFilter(self, obj, event):
        if obj is self.sa_image.viewport() and event.type() == QEvent.Resize:
            self.update_zoom()
        return super().eventFilter(obj, event)

    def update_zoom(self, *args):
        pixmap = self.annotate_image.pixmap()
        if pixmap is None or pixmap.isNull():
            return
        size = pixmap.size()
        viewport = self.sa_image.viewport().size()
        if self.fit_cb.isChecked() and (size.width() > viewport.width()
                                        or size.height() > viewport.height()):
            size = size.scaled(viewport, Qt.KeepAspectRatio)
        self.annotate_image.resize(size)

    '''
    def open(self):
        """
        Open image file
        """
        options = QFileDialog.Options()
        fileName, _ = QFileDialog.getOpenFileName(
            self,
            'QFileDialog.getOpenFileName()',
            '',
            'Images (*.png *.jpeg *.jpg *.bmp)',
            options=options)
        if fileName:
            qim = QImage(fileName)
            if qim.isNull():
                QMessageBox.information(self, "Load Image",
                                        "Cannot load %s." % fileName)
                return
            self.annotate_image.clear_all()
            self.annotate_image.setPixmap(QPixmap.fromImage(qim))
            self.sa_image.setVisible(True)
            self.annotate_image.adjustSize()
            # Open the accompanying .json file if it exists
            try:
                dir_name = os.path.dirname(fileName)
                base_name = os.path.splitext(os.path.basename(fileName))[0]
                f = open(os.path.join(dir_name, base_name + ".json"))
                data = json.load(f)
                self.annotate_image.pixel_conversion = data.get(
                    "pixelConversion", 1.0)
            except Exception as e:
                print("Failed to load .json")
    '''

    def snapshot_processed(self, data):
        """
        Receive a new snapshot image
        """
        image = data.get('image', None)
        if image is None:
            return
        self.annotate_image.pixel_conversion = data["objective_config"][
            "um_per_pixel"]
        # Convert PIL image to QT image
        image = image.convert("RGBA")
        data = image.tobytes("raw", "RGBA")
        qim = QImage(data, image.size[0], image.size[1],
                     QImage.Format_RGBA8888)
        self.annotate_image.clear_all()
        self.annotate_image.setPixmap(QPixmap.fromImage(qim))
        self.no_image_label.setVisible(False)
        self.sa_image.setVisible(True)
        self.update_zoom()
        self.scale_label.setText("%0.4g um / pixel" %
                                 self.annotate_image.pixel_conversion)
        # Need ruler before select mode is useful
        self.ruler_pb.setChecked(True)
        self.on_ruler(None)
