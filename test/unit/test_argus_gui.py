#!/usr/bin/env -S uv run
"""Argus MainWindow constructed offscreen on mock-grbl: tab set and shutdown"""

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

_TMP = tempfile.mkdtemp(prefix="pyuscope-argus-gui-")
os.environ["PYUSCOPE_DATA_DIR"] = _TMP
# Not ~/.pyuscope: may have a stitch server, tests must never upload
os.environ["PYUSCOPE_CONFIG"] = os.path.join(
    os.environ["PYUSCOPE_DATA_DIR"], "none.j5")
os.environ["PYUSCOPE_MICROSCOPE"] = "mock-grbl"
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# No xystitch server: no xystitch tab
os.environ["XYREMOTE_CONFIG"] = os.path.join(_TMP, "xyremote.json")
os.environ.pop("XYREMOTE_URL", None)

import matplotlib

matplotlib.use("Agg")

from PyQt5.QtWidgets import (QApplication, QFileDialog, QInputDialog,
                             QMessageBox, QSizePolicy)

from uscope.gui import video_sink

video_sink.setup_qt_platform()
app = QApplication.instance() or QApplication([])

from uscope import config as uconfig
from uscope import stitch
from uscope import stitch_queue
from uscope.app.argus.main import MainWindow
from uscope.planner import xy3p

ROOT = os.path.realpath(os.path.join(os.path.dirname(__file__), "..", ".."))

MAIN_TABS = [
    "Main",
    "Snapshots",
    "Measure",
    "Minimap",
    "Panorama",
    "Imager",
]
PLANNER_TABS = ["XY3P", "XY2P", "Die", "Wafer"]
PANORAMA_TABS = PLANNER_TABS + ["Stitching"]
PANORAMA_EXPERT_TABS = ["Batch"]
ADVANCED_TABS = ["Calibrate", "GRBL", "Objective eval", "Scripting"]


class TestArgusGui(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        uconfig.usc = None
        # A connected VLR must not change the default tab list or receive
        # hardware commands from this mock microscope test.
        from uscope.gui_plugins.ring_light import GUI_PLUGINS
        with patch.object(GUI_PLUGINS[0], "present", return_value=False):
            cls.mw = MainWindow(microscope="mock-grbl")

    @classmethod
    def tearDownClass(cls):
        cls.mw.shutdown()

    def shown_tabs(self, group=None):
        tw = self.mw.group_widgets[group] if group else self.mw.tab_widget
        return [tw.tabText(i) for i in range(tw.count())]

    def set_expert(self, expert):
        self.mw.expertView.setChecked(expert)
        self.mw.expertViewTriggered()

    def test_tab_order(self):
        self.assertEqual(
            list(self.mw.ac.tabs), MAIN_TABS[:5] + ["Stitching"] +
            PANORAMA_EXPERT_TABS + ["Imager"] + ADVANCED_TABS)

    def test_expert_view(self):
        for _i in range(2):
            self.set_expert(False)
            self.assertEqual(self.shown_tabs(), MAIN_TABS)
            self.assertEqual(self.shown_tabs("Panorama"), PANORAMA_TABS)
            self.assertEqual(self.shown_tabs("Advanced"), [])
            for name in ("Batch", "GRBL"):
                self.assertFalse(self.mw.get_tab(name).isVisible(), name)
            self.set_expert(True)
            self.assertEqual(self.shown_tabs(), MAIN_TABS + ["Advanced"])
            self.assertEqual(self.shown_tabs("Panorama"),
                             PANORAMA_TABS + PANORAMA_EXPERT_TABS)
            self.assertEqual(self.shown_tabs("Advanced"), ADVANCED_TABS)

    def test_expert_view_keeps_selection(self):
        mw = self.mw
        self.set_expert(True)
        mw.show_tab("Stitching")
        for expert in (False, True):
            self.set_expert(expert)
            self.assertIs(mw.tab_widget.currentWidget(),
                          mw.group_widgets["Panorama"])
            self.assertTrue(mw.get_tab("Stitching").isVisible())

    def test_planner_pages(self):
        """XY3P, XY2P, Die: one tab, a label each in the Panorama group"""
        mw = self.mw
        panorama = mw.panoramaTab
        group = mw.group_widgets["Panorama"]
        scan_widget = panorama.scan_widget

        def label():
            return group.tabText(group.bar.currentIndex())

        try:
            mw.show_tab("Panorama")
            for index, (page, widget) in enumerate(
                    panorama.planner_pages.items()):
                group.bar.setCurrentIndex(index)
                self.assertEqual(label(), page)
                self.assertTrue(widget.isVisible())
                self.assertEqual(scan_widget.scan_name_le.isVisible(),
                                 page not in ("Die", "Wafer"))
                self.assertEqual(scan_widget.controls_w.isVisible(),
                                 page not in ("Die", "Wafer"))
                self.assertEqual(panorama.die_mode(), page == "Die")
            # Scan button above the fold: only as tall as the shown page
            for widget in panorama.planner_pages.values():
                self.assertEqual(
                    widget.sizePolicy().verticalPolicy() ==
                    QSizePolicy.Ignored, widget
                    is not panorama.wafer_setup_widget)

            corners = {
                "ll": {"x": 1.0, "y": 2.0, "z": 0.0},
                "ul": {"x": 1.0, "y": 3.0, "z": 0.0},
                "lr": {"x": 2.0, "y": 2.0, "z": 0.0},
            }
            panorama.set_xy3p_corners(corners)
            self.assertEqual(label(), "XY3P")
            panorama.set_xy2p_corners({
                "ll": {"x": 1.0, "y": 2.0},
                "ur": {"x": 2.0, "y": 3.0}
            })
            self.assertEqual(label(), "XY2P")

            # Doesn't take the user away from another tab
            mw.show_tab("Stitching")
            self.assertFalse(scan_widget.isVisible())
            panorama.set_xy3p_corners(corners)
            self.assertEqual(label(), "Stitching")
            self.assertIs(panorama.active_planner_widget(),
                          panorama.planner_widget_xy3p)
            mw.show_tab("Panorama")
            self.assertEqual(label(), "XY3P")

            cachej = {}
            panorama.show_group_page("Die")
            panorama._cache_save(cachej)
            panorama.show_group_page("XY3P")
            panorama._cache_load(cachej)
            self.assertEqual(label(), "Die")
            for expert in (False, True):
                self.set_expert(expert)
                self.assertEqual(label(), "Die")
        finally:
            panorama.show_group_page("XY3P")

    def test_show_tab(self):
        mw = self.mw
        for name in ("Panorama", "Calibrate", "Main", "Scripting", "Batch",
                     "ObjectiveEval"):
            self.set_expert(False)
            tab = mw.show_tab(name)
            self.assertIs(tab, mw.get_tab(name))
            self.assertTrue(tab.isVisible(), name)
        self.assertTrue(mw.expertView.isChecked())
        self.assertIsNone(mw.show_tab("nonexistent"))
        self.assertIs(mw.panoramaTab, mw.get_tab("Panorama"))

    def test_instrument_tab(self):
        """Top level, before Advanced, also when that is hidden"""
        mw = self.mw
        entry = {
            "name": "grouptest",
            "tab_name": "Stitching",
            "visible": True,
            "enabled": True,
            "plugin_path": os.path.join(ROOT, "uscope", "script", "test",
                                        "instrument_simple.py"),
        }
        self.assertIn("Advanced", mw.builtin_tab_names())
        for expert in (False, True):
            self.set_expert(expert)
            with patch.object(mw.instrument_db, "resolve_path",
                              return_value=entry["plugin_path"]):
                tab = mw.instrument_tab_add(entry, live=True)
            try:
                # Doesn't replace the built in one
                want = MAIN_TABS + ["Stitching (instrument)"]
                self.assertEqual(self.shown_tabs(),
                                 want + (["Advanced"] if expert else []))
                self.assertIs(mw.show_tab("instrument:grouptest"), tab)
                self.assertTrue(tab.isVisible())
            finally:
                mw.instrument_tab_remove("grouptest")
            self.assertEqual(self.shown_tabs(),
                             MAIN_TABS + (["Advanced"] if expert else []))
        self.assertIn("Stitching", mw.ac.tabs)

    def make_scan(self, name, ippj, processed=True, root=None):
        d = os.path.join(root or self.mw.ac.bc.get_scan_dir(), name)
        os.makedirs(d)
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        with open(os.path.join(d, "uscan.json"), "w") as f:
            json.dump({"status": "complete", "pconfig": {"ipp": ippj}}, f)
        if processed:
            open(os.path.join(d, "processing.json"), "w").close()
        return d

    def stitch_rows(self, check, timeout=20):
        """Wait until the tab's {(scan, engine): state} fulfill check()"""
        tab = self.mw.get_tab("Stitching")
        tend = time.time() + timeout
        while True:
            app.processEvents()
            rows = {(job["name"], job["engine"]): job["state"]
                    for job in tab.jobs}
            if check(rows):
                return rows
            self.assertLess(time.time(), tend, rows)
            time.sleep(0.02)

    def select_stitch(self, *keys):
        tab = self.mw.get_tab("Stitching")
        tab.table.clearSelection()
        mode = tab.table.selectionMode()
        tab.table.setSelectionMode(tab.table.MultiSelection)
        for row, job in enumerate(tab.jobs):
            if (job["name"], job["engine"]) in keys:
                tab.table.selectRow(row)
        tab.table.setSelectionMode(mode)
        self.assertEqual(len(tab.selected_jobs()), len(keys))

    def test_stacker_choice(self):
        from uscope.gui.widgets import StackingWidget
        from uscope.imagep import stackers
        shine = "stack-shinestacker"
        stacking = {"images_pm": "2", "distance_pm": "0.01", "mode_index": 1}

        def make(why):
            with patch.dict(stackers.STACKERS,
                            {shine: ("ShineStacker", lambda: why)}):
                return StackingWidget(ac=self.mw.ac)

        # Under Imager => Stacking, not Panorama
        self.assertIsNotNone(self.mw.get_tab("Imager").stacking_widget)
        self.assertFalse(
            hasattr(self.mw.get_tab("Panorama").scan_widget, "stacker_cb"))
        # Not installed: can't be selected, the tooltip says why
        widget = make("not installed, see x")
        widget._cache_load({"stacking": dict(stacking, plugin=shine)})
        self.assertEqual(widget.stack_plugin(), "stack-enfuse")
        self.assertIn("not installed, see x", widget.stacker_cb.toolTip())
        # Installed: selected, goes into snapshots / scans, is remembered
        widget = make(None)
        self.assertEqual(widget.stack_plugin(), "stack-enfuse")
        widget._cache_load({"stacking": dict(stacking, plugin=shine)})
        pconfig = {}
        widget._update_pconfig(pconfig)
        self.assertEqual(pconfig["points-stacker"]["plugin"], shine)
        self.assertEqual(widget.stacker_pconfig()["plugin"], shine)
        self.assertEqual(stackers.scan_stacker({}, {"pconfig": pconfig}),
                         shine)
        cachej = {}
        widget._cache_save(cachej)
        self.assertEqual(cachej["stacking"]["plugin"], shine)
        # Chosen under Panorama before
        widget = make(None)
        widget._cache_load({
            "stacking": stacking,
            "imaging": {
                "stack_plugin": shine
            }
        })
        self.assertEqual(widget.stack_plugin(), shine)

    def test_stitching_tab(self):
        a = self.make_scan("a", {"fiji_stitch": True, "xystitch": "local"})
        b = self.make_scan("b", {"fiji_stitch": True})
        self.make_scan("unmarked", {"fiji_stitch": False})
        now = stitch.now()
        output = os.path.join(a, "fiji", "stitched.tif")
        os.makedirs(os.path.dirname(output))
        open(output, "w").close()
        stitch.record(a, "fiji", "done", started=now, ended=now,
                      output=output)
        stitch.record(b, "fiji", "failed", started=now, ended=now,
                      error="out of\nmemory")
        tab = self.mw.show_tab("Stitching")
        self.assertEqual(
            self.stitch_rows(lambda rows: len(rows) == 3), {
                ("a", "fiji"): "done",
                ("a", "xystitch-local"): "requested",
                ("b", "fiji"): "failed",
            })
        text = {}
        for row, job in enumerate(tab.jobs):
            text[job["name"], job["engine"]] = [
                tab.table.item(row, col).text()
                for col in range(tab.table.columnCount())
            ]
        self.assertEqual(text["a", "xystitch-local"],
                         ["a", "xystitch", "Not stitched", ""])
        self.assertEqual(text["a", "fiji"][2], "Done")
        self.assertEqual(text["b", "fiji"][2], "Failed")
        aborted = dict(tab.jobs[0], aborted=True)
        self.assertEqual(
            tab.row_text(aborted)[:3],
            (aborted["name"], stitch.ENGINES[aborted["engine"]].title,
             tab.STATES[aborted["state"]] + "\nAborted scan"))

        buttons = tab.job_buttons
        with open(os.path.join(a, stitch.LOG_FN), "w") as f:
            f.write("line 1\n")
        self.select_stitch(("a", "fiji"))
        self.assertTrue(buttons["Open result"].isEnabled())
        self.assertFalse(buttons["Remove from queue"].isEnabled())
        buttons["Show log"].click()
        self.assertIn("line 1", tab.log_te.toPlainText())
        with open(os.path.join(a, stitch.LOG_FN), "a") as f:
            f.write("line 2\n")
        tab.last_refresh = 0
        tab._poll_misc()
        self.assertIn("line 2", tab.log_te.toPlainText())
        # Follows the job, not the row
        tab.set_jobs(list(reversed(tab.jobs)))
        self.assertEqual(tab.selected_job()["engine"], "fiji")
        self.assertEqual(tab.selected_job()["name"], "a")

    def test_stitch_log_resize(self):
        tab = self.mw.show_tab("Stitching")
        app.processEvents()
        table_height = tab.table.height()
        log_height = tab.log_te.height()
        handle = tab.splitter.handle(1)
        self.assertTrue(handle.isVisible())
        tab.splitter.moveSplitter(handle.y() - 80, 1)
        app.processEvents()
        self.assertGreater(tab.log_te.height(), log_height)
        self.assertLess(tab.table.height(), table_height)
        self.assertTrue(tab.stitch_pb.isVisible())

    def test_stitch_verbose_log(self):
        scan = self.make_scan("verbose", {"xystitch": "local"})
        stitch.record(scan, "xystitch-local", "running", started=stitch.now())
        with open(os.path.join(scan, stitch.LOG_FN), "w") as f:
            f.write("launching xy-job")
        tab = self.mw.show_tab("Stitching")
        self.stitch_rows(lambda rows: ("verbose", "xystitch-local") in rows)
        self.select_stitch(("verbose", "xystitch-local"))
        tab.job_buttons["Show log"].click()
        self.assertIn("launching", tab.log_te.toPlainText())
        detail = os.path.join(scan, "xystitch", "log", "stitch.log")
        os.makedirs(os.path.dirname(detail))
        with open(os.path.join(scan, "xystitch", "job.json"), "w") as f:
            f.write("{}")
        with open(detail, "w") as f:
            f.write("matching image pair\n" * 4000 + "complete 45/283\n")
        tab.update_log()
        self.assertIn("complete 45/283", tab.log_te.toPlainText())
        self.assertLessEqual(len(tab.log_te.toPlainText()), tab.LOG_TAIL)
        with patch("uscope.gui.stitching_tab.QDesktopServices") as desktop:
            tab.job_buttons["Open full log"].click()
            self.assertEqual(desktop.openUrl.call_args.args[0].toLocalFile(), detail)
        scroll = tab.log_te.verticalScrollBar()
        scroll.setValue(0)
        with open(detail, "a") as f:
            f.write("complete 46/283\n")
        tab.update_log()
        self.assertNotIn("complete 46/283", tab.log_te.toPlainText())
        scroll.setValue(scroll.maximum())
        tab.update_log()
        self.assertIn("complete 46/283", tab.log_te.toPlainText())

    def test_stitching_tab_launch(self):
        """Local stitches of processed scans are queued right away"""
        ac = self.mw.ac
        tab = self.mw.show_tab("Stitching")
        self.make_scan("a", {"fiji_stitch": True, "xystitch": "local"})
        b = self.make_scan("b", {"fiji_stitch": True})
        os.makedirs(os.path.join(b, "fiji"))
        tab.refresh()
        self.stitch_rows(lambda rows: len(rows) == 3)
        engines = stitch.ENGINES
        with patch.object(ac.local_stitch_thread, "run_one",
                          side_effect=lambda *_args: time.sleep(0.05)), \
             patch.object(engines["fiji"], "unavailable",
                          return_value=None), \
             patch.object(engines["xystitch-local"], "unavailable",
                          return_value=None), \
             patch.object(QMessageBox, "question") as question, \
             patch.object(QMessageBox, "warning") as warning:
            self.select_stitch(("a", "fiji"), ("a", "xystitch-local"))
            tab.stitch_pb.click()
            question.assert_not_called()
            warning.assert_not_called()
            self.stitch_rows(lambda rows: rows["a", "fiji"] == rows[
                "a", "xystitch-local"] == "queued")
            self.assertIn("2 queued", tab.summary_label.text())
            # Already queued
            self.select_stitch(("a", "fiji"))
            tab.stitch_pb.click()
            self.assertIn("a (Fiji): a stitch of this scan is",
                          warning.call_args[0][2])
            warning.reset_mock()

            # Would replace a result
            question.return_value = QMessageBox.Cancel
            self.select_stitch(("b", "fiji"))
            tab.stitch_pb.click()
            self.assertIn(os.path.join(b, "fiji"), question.call_args[0][2])
            self.assertFalse(stitch.active(b))
            # With another engine than it was marked for
            question.reset_mock()
            tab.engine_cb.setCurrentIndex(
                tab.engine_cb.findData("xystitch-local"))
            tab.stitch_pb.click()
            tab.engine_cb.setCurrentIndex(0)
            question.assert_not_called()
            self.stitch_rows(
                lambda rows: rows.get(("b", "xystitch-local")) == "queued")

            self.select_stitch(("a", "fiji"), ("a", "xystitch-local"),
                               ("b", "xystitch-local"))
            tab.job_buttons["Remove from queue"].click()
            self.stitch_rows(lambda rows: "queued" not in rows.values())
        self.assertEqual(
            stitch_queue.queue_jobs(ac.local_stitch_thread.queue_dir), [])

    def test_stitching_tab_other(self):
        """Unprocessed, remote: not in the GUI. Any scan directory"""
        ac = self.mw.ac
        tab = self.mw.show_tab("Stitching")
        c = self.make_scan("c", {"fiji_stitch": True}, processed=False)
        elsewhere = self.make_scan("elsewhere", {}, root=_TMP)
        with patch.object(ac.stitcher_thread, "stitch_scan_add") as add, \
             patch.object(stitch.ENGINES["fiji"], "unavailable",
                          return_value=None), \
             patch.object(stitch.ENGINES["xystitch-remote"], "unavailable",
                          return_value=None), \
             patch.object(QFileDialog, "getExistingDirectory") as pick, \
             patch.object(QInputDialog, "getItem") as item:
            pick.return_value = c
            tab.stitch_scan_pb.click()
            item.assert_not_called()
            add.assert_called_once_with(c, ["fiji"])
            self.stitch_rows(lambda rows: rows.get(("c", "fiji")) == "pending")

            add.reset_mock()
            pick.return_value = elsewhere
            item.return_value = ("xystitch remote", False)
            tab.stitch_scan_pb.click()
            add.assert_not_called()
            item.return_value = ("xystitch remote", True)
            tab.stitch_scan_pb.click()
            add.assert_called_once_with(elsewhere, ["xystitch-remote"])
            self.stitch_rows(lambda rows: rows.get(
                ("elsewhere", "xystitch-remote")) == "pending")

    def test_scan_marked(self):
        """Post-processing off: not marked for stitching"""
        scan_widget = self.mw.panoramaTab.scan_widget
        was_checked = scan_widget.stitch_gb.isChecked()
        try:
            for checked in (True, False):
                scan_widget.stitch_gb.setChecked(checked)
                pconfig = {}
                scan_widget._update_pconfig(pconfig)
                self.assertEqual(pconfig["ipp"]["post_process"], checked)
        finally:
            scan_widget.stitch_gb.setChecked(was_checked)

    def test_get_tab(self):
        for name in ("Main", "Panorama", "Calibrate", "ObjectiveEval",
                     "objectives", "optics", "calibration", "instruments"):
            self.assertIsNotNone(self.mw.get_tab(name), name)
        self.assertIsNone(self.mw.get_tab("nonexistent"))

    def test_white_balance_actions(self):
        page = self.mw.get_tab("Calibrate").pages["white_balance"]
        self.assertEqual([b.text() for b in page.run_pbs],
                         ["Evaluate", "Evaluate + tune"])
        with patch.object(page, "_run") as run:
            for button, tune in zip(page.run_pbs, (False, True)):
                button.click()
                run.assert_called_with(tune=tune)
                self.assertEqual(page.options(tune)["white_balance"]
                                 ["auto_exposure"], tune)
        self.assertIsNotNone(page.apply_pb)

    def test_white_balance_rejected(self):
        from unittest.mock import Mock
        from uscope.cal.base import Result
        from uscope.cal.store import CalEntry

        cal = self.mw.get_tab("Calibrate")
        page = cal.pages["white_balance"]
        job = Mock()
        job.succeeded.return_value = True
        job.cal_session.datasets = {}
        entry = CalEntry(key="imager.white_balance",
                         value={"gains": [4.94, 1.0, 0.35]})
        result = Result("white_balance", ok=False, entries=[entry],
                        message="extreme gain ratio")
        job.cal_session.results = {result.name: result}
        with patch.object(page, "plugin", job):
            cal.set_running(page)
            page._done()
            self.assertIn("White balance failed", page.status.text())
            self.assertIn(result.message, page.status.text())
            self.assertIn("Nothing to apply", page.status.text())
            self.assertFalse(page.apply_pb.isEnabled())
            self.assertEqual(page.tabs.currentIndex(), page.TAB_LOG)
            result.ok = True
            result.extra["warning"] = "Strong color cast"
            cal.set_running(page)
            page._done()
            self.assertIn("Apply results", page.status.text())
            self.assertIn("Strong color cast", page.status.text())
            self.assertTrue(page.apply_pb.isEnabled())
            self.assertEqual(page.tabs.currentIndex(), page.TAB_TABLES)
            job.cal_session.apply_one.assert_not_called()
        page.unapplied = False
        page.update_buttons()

    def test_imager_tabs(self):
        tabs = self.mw.imagerTab.capture_tabs
        self.assertEqual(self.shown_tabs("Imager"),
                         ["Controls", "HDR", "Stacking", "Misc"])
        self.assertIs(tabs.widget(0), self.mw.ac.control_scroll)

    def test_corrupt_frame_counter(self):
        ac = self.mw.ac
        controls = ac.control_scroll
        label = controls.corrupt_frames_label
        plugin = ac.vidpip.imager_aplugin
        with patch.object(plugin, "frame_counts", (0, 20), create=True):
            controls.refresh_frame_counts()
            self.assertTrue(label.isHidden())
            plugin.frame_counts = (1, 21)
            controls.refresh_frame_counts()
            self.assertFalse(label.isHidden())
            self.assertEqual(label.text(), "Corrupt frames 1 of 21")
            plugin.frame_counts = (1, 25)
            controls.refresh_frame_counts()
            self.assertEqual(label.text(), "Corrupt frames 1 of 25")
        controls.refresh_frame_counts()
        self.assertTrue(label.isHidden())

    def test_software_gain(self):
        from uscope.cal.store import CalEntry
        ac = self.mw.ac
        controls = ac.control_scroll
        store = ac.microscope.cal_store
        key = "imager.software_gain"
        original = store.find_exact(key)
        wb = controls.live_wb_cb.isChecked()
        try:
            with patch.object(ac.usc.imager, "white_balance_gains",
                              return_value=[2, 1, .5]):
                controls.live_wb_cb.setChecked(False)
                self.assertEqual(controls.gain_spin.minimum(), 1.)
                self.assertEqual(controls.gain_spin.maximum(), 10.)
                controls.gain_spin.setValue(2.5)
                self.assertEqual(ac.usc.imager.software_gain(), 2.5)
                self.assertEqual(ac.vidpip.live_wb_gains, [2.5]*3)
                controls.live_wb_cb.setChecked(True)
                self.assertEqual(ac.vidpip.live_wb_gains, [5, 2.5, 1.25])
                slider = controls.gain_slider
                slider.slider.setSliderDown(True)
                slider.setValue(10000)
                self.assertEqual(ac.vidpip.live_wb_gains, [20, 10, 5])
                self.assertEqual(ac.usc.imager.software_gain(), 2.5)
                slider.slider.setSliderDown(False)
                self.assertEqual(ac.usc.imager.software_gain(), 10.)
                store.set(CalEntry(key=key, value=1.5))
                self.assertEqual(controls.gain_spin.value(), 1.5)
                controls.gain_reset.click()
                self.assertEqual(ac.usc.imager.software_gain(), 1.)
                self.assertEqual(ac.vidpip.live_wb_gains, [2, 1, .5])
                controls.live_wb_cb.setChecked(False)
                self.assertIsNone(ac.vidpip.live_wb_gains)
        finally:
            controls.live_wb_cb.setChecked(wb)
            if original is None:
                store.delete(key)
            else:
                store.set(original)

    def test_capture_modifiers(self):
        ac = self.mw.ac
        self.assertEqual(sorted(ac.capture_modifiers),
                         ["hdr", "stabilization", "stacker"])
        self.assertIsNone(ac.capture_modifier_pconfig("hdr"))

    def test_snapshot_pipeline(self):
        from unittest.mock import patch
        from PyQt5.QtCore import QEvent, QPoint, Qt
        from PyQt5.QtGui import QMouseEvent
        from PyQt5.QtTest import QTest
        mw = self.mw
        self.assertIn(mw.snapshotPipeline, mw.videoMenu.actions())
        widget = mw.snapshot_widget
        bar = widget.add_scalebar_cb
        original = bar.isChecked()
        self.addCleanup(bar.setChecked, original)
        bar.setChecked(False)
        with patch.object(widget, "snapshot_fn", side_effect=AssertionError), \
                patch.object(mw.ac.imager, "get_by_mode",
                             side_effect=AssertionError):
            mw.snapshotPipeline.trigger()
            d = mw.snapshotPipelineWindow
            self.addCleanup(d.close)
            app.processEvents()
            self.assertTrue(d.isVisible())
            self.assertFalse(d.isModal())
            self.assertIsNotNone(d.plan, d.heading.text())
            self.assertNotIn("request:annotate-scalebar", d.strip.buttons)
            before = d.output.text()
            bar.setChecked(True)
            mw._poll_misc()
            self.assertNotEqual(d.output.text(), before)
            d.inactive.setChecked(True)
            d.resize(480, d.height())
            app.processEvents()
            b = d.strip.buttons["crop"]
            b.click()
            self.assertEqual(d.selected, "crop")
            QTest.keyClick(b, Qt.Key_End)
            self.assertEqual(d.selected, "save")
            scroll = d.strip.horizontalScrollBar()
            self.assertGreater(scroll.value(), 0)
            # Dragging a stage pans without selecting it.
            last = d.strip.buttons["save"]
            x = scroll.value()
            start = last.rect().center()
            end = start + QPoint(30, 0)
            QTest.mousePress(last, Qt.LeftButton, pos=start)
            app.sendEvent(last, QMouseEvent(QEvent.MouseMove, end,
                                            last.mapToGlobal(end),
                                            Qt.NoButton, Qt.LeftButton,
                                            Qt.NoModifier))
            QTest.mouseRelease(last, Qt.LeftButton, pos=end)
            self.assertLess(scroll.value(), x)
            mw._poll_misc()
            self.assertIs(b, d.strip.buttons["crop"])
            d.close()
            with patch.object(d, "refresh") as refresh:
                mw._poll_misc()
                refresh.assert_not_called()
            mw.snapshotPipeline.trigger()
            self.assertIs(mw.snapshotPipelineWindow, d)
            self.assertTrue(d.isVisible())
            with patch.object(widget, "snapshot_options", side_effect=ValueError("bad settings")):
                mw._poll_misc()
                self.assertIsNone(d.plan)
                self.assertTrue(d.strip.isHidden())
            mw._poll_misc()
            self.assertIsNotNone(d.plan)
            self.assertTrue(d.strip.isVisible())

    def test_busy_sources(self):
        ac = self.mw.ac
        self.assertTrue(ac.is_idle())
        imaging = self.mw.snapshot_widget
        imaging.taking_snapshot = True
        try:
            self.assertFalse(ac.is_idle())
        finally:
            imaging.taking_snapshot = False
        self.assertTrue(ac.is_idle())

    def test_scan_and_script_ownership(self):
        from unittest.mock import patch
        ac = self.mw.ac
        with patch.object(ac.scan_runner, "is_running", return_value=True):
            self.assertFalse(ac.is_idle())
            with self.assertRaisesRegex(RuntimeError, "scan"):
                ac.reserve_script(self)
        with ac.reserve_script(self) as script:
            self.assertFalse(ac.is_idle())
            self.assertTrue(ac.is_idle(parent=script))
            with patch.object(ac.scan_runner, "run") as run:
                ac.scan.run([{"pconfig": {}}], parent=script)
                run.assert_called_once()
                ac.scan._queue_done([])
        self.assertFalse(ac.is_idle(parent=script))
        self.assertTrue(ac.is_idle())

    def test_missing_planner(self):
        from unittest.mock import patch
        ac = self.mw.ac
        with patch.object(ac.scan, "planner", None):
            with self.assertRaisesRegex(RuntimeError, "planner unavailable"):
                ac.set_planner_xy3p_corners({})

    def test_scan_done_stitch(self):
        ac = self.mw.ac
        self.assertTrue(ac.stitcher_thread.isRunning())
        scan_widget = self.mw.panoramaTab.scan_widget
        calls = []
        orig = ac.stitch_add
        ac.stitch_add = lambda directory, ippj: calls.append((directory, ippj))
        stitch_gb = scan_widget.stitch_gb
        was_checked = stitch_gb.isChecked()
        try:
            stitch_gb.setChecked(True)
            hconfig = {
                "dry": False,
                "out_dir": "/tmp/scan",
                "pconfig": {
                    "ipp": {
                        "fiji_stitch": True
                    }
                },
            }
            ac.scan._scan_done(hconfig, {"result": "ok"})
            ac.scan._scan_done(dict(hconfig, dry=True), {"result": "ok"})
            ac.scan._scan_done(hconfig, {"result": "failed"})
            stitch_gb.setChecked(False)
            ac.scan._scan_done(hconfig, {"result": "ok"})
        finally:
            ac.stitch_add = orig
            stitch_gb.setChecked(was_checked)
        self.assertEqual(calls, [("/tmp/scan", {"fiji_stitch": True})])

    def test_local_stitch_status(self):
        ac = self.mw.ac
        self.assertTrue(ac.local_stitch_thread.is_alive())
        self.assertEqual(ac.stitcher_thread.stitch_queue_dir,
                         os.path.join(_TMP, "stitch"))
        label = self.mw.panoramaTab.scan_widget.local_stitch_l
        self.assertTrue(label.isHidden())
        ac.localStitchChanged.emit("Stitching a (Fiji), 0 min")
        self.assertFalse(label.isHidden())
        self.assertIn("a (Fiji)", label.text())
        ac.localStitchChanged.emit("")
        self.assertTrue(label.isHidden())

    def test_stitch_add_outstanding(self):
        from unittest.mock import patch
        ac = self.mw.ac
        with patch.object(ac.stitcher_thread, "imagep_add") as add:
            d = self.make_scan("outstanding", {})
            ippj = {"fiji_stitch": True}
            ac.stitch_add(d, ippj)
            add.assert_called_once()
            # Waiting for the processing
            self.assertEqual(stitch.scan_status(d)["fiji"]["state"],
                             "pending")
            ac.stitch_add(d, ippj)
            add.assert_called_once()
            stitch.clear_pending(d)
            ac.stitch_add(d, ippj)
            self.assertEqual(add.call_count, 2)

    def try_close(self, unfinished, answer=None, window=None, keep=False):
        """Returns (closed, shut down, dialog text or None)"""
        from unittest.mock import patch
        from PyQt5.QtWidgets import QMessageBox
        texts = []

        def respond(dialog):
            texts.append(dialog.text())
            self.assertEqual(dialog.defaultButton(), dialog.button(QMessageBox.Cancel))
            if unfinished[0]:
                self.assertFalse(dialog.checkBox().isChecked())
                dialog.checkBox().setChecked(keep)
            else:
                self.assertIsNone(dialog.checkBox())
            return answer

        with patch.object(self.mw.ac.local_stitch_thread, "unfinished",
                          return_value=unfinished), \
             patch.object(QMessageBox, "exec_", respond), \
             patch.object(self.mw, "shutdown") as shutdown:
            try:
                closed = (window or self.mw).close()
            finally:
                self.mw.show()
        text = texts[0] if texts else None
        return closed, shutdown.called, text

    def test_close_confirmation(self):
        from PyQt5.QtWidgets import QMessageBox
        a, b, c = [{"name": name} for name in "abc"]
        self.assertEqual(self.try_close((None, [])), (True, True, None))

        closed, shutdown, text = self.try_close((a, [b, c]),
                                                QMessageBox.Cancel)
        self.assertFalse(closed)
        self.assertFalse(shutdown)
        self.assertTrue(self.mw.isVisible())
        self.assertIn("1 local stitch in progress (a)", text)
        self.assertIn("2 local stitches queued", text)
        self.assertIn("will stop and retry when Argus restarts", text)
        self.assertIn("utils/stitch_queue.py drain", text)

        closed, shutdown, text = self.try_close((None, [b]), QMessageBox.Yes)
        self.assertTrue(closed)
        self.assertTrue(shutdown)
        self.assertNotIn("in progress", text)
        self.assertIn("1 local stitch queued", text)

    def test_close_keep_stitching(self):
        job = {"name": "a"}
        with patch.object(self.mw.ac.local_stitch_thread, "keep_on_exit") as keep:
            self.assertFalse(self.try_close((job, []), QMessageBox.Cancel,
                                            keep=True)[0])
            self.assertTrue(self.try_close((job, []), QMessageBox.Yes)[0])
            keep.assert_not_called()
            self.assertTrue(self.try_close((job, []), QMessageBox.Yes,
                                           keep=True)[0])
            keep.assert_called_once_with(job)

    def test_close_confirmation_fullscreen(self):
        """Closing the full screen video closes Argus"""
        from PyQt5.QtWidgets import QMessageBox, QWidget
        from uscope.app.argus.main import FullscreenVideo
        window = FullscreenVideo(QWidget(), self.mw.confirm_close)
        closing = []
        window.closing.connect(lambda: closing.append(True))
        unfinished = ({"name": "a"}, [])
        self.assertFalse(
            self.try_close(unfinished, QMessageBox.Cancel, window)[0])
        self.assertEqual(closing, [])
        self.assertTrue(
            self.try_close(unfinished, QMessageBox.Yes, window)[0])
        self.assertEqual(closing, [True])

    def test_xystitch_option(self):
        scan_widget = self.mw.panoramaTab.scan_widget
        self.assertIsNone(scan_widget.ippj()["xystitch"])
        model = scan_widget.xystitch_cb.model()
        # No server configured
        self.assertFalse(model.item(2).isEnabled())
        scan_widget.set_xystitch_mode("remote")
        self.assertIsNone(scan_widget.xystitch_mode())
        cachej = {}
        scan_widget._cache_save(cachej)
        self.assertIsNone(cachej["imaging"]["xystitch"])

    def test_scan_run(self):
        ac = self.mw.ac
        imaging = self.mw.snapshot_widget
        scan_widget = self.mw.panoramaTab.scan_widget
        motion = self.mw.mainTab.motion_widget
        # Direct motion controls are grayed out while scanning
        motion_controls = [
            self.mw.top_widget.autofocus_pb, motion.move_abs_le,
            motion.move_rel_le, motion.reference_moveto_pb
        ] + ([motion.mdi_le] if motion.mdi_le is not None else [])
        running = []
        ac.scan.runningChanged.connect(running.append)
        # Tiny scan: corners one FoV apart
        planner = self.mw.panoramaTab.planner_widget_xy2p
        planner.set_corners({
            "ll": {
                "x": 0.0,
                "y": 0.0
            },
            "ur": {
                "x": 0.1,
                "y": 0.1
            },
        })
        stitch_gb = scan_widget.stitch_gb
        was_checked = stitch_gb.isChecked()
        stitch_gb.setChecked(False)
        try:
            hconfig = planner.get_current_planner_hconfig()
            self.assertIsNotNone(hconfig)
            ac.scan.run([hconfig])
            self.assertEqual(running, [True])
            self.assertEqual(scan_widget.go_pause_pb.text(), "Pause")
            self.assertFalse(imaging.snapshot_pb.isEnabled())
            for widget in motion_controls:
                self.assertFalse(widget.isEnabled(), widget)
            deadline = time.time() + 60
            while ac.scan.is_running() or len(running) < 2:
                self.assertLess(time.time(), deadline, "scan timed out")
                app.processEvents()
                time.sleep(0.05)
        finally:
            stitch_gb.setChecked(was_checked)
            ac.scan.runningChanged.disconnect(running.append)
        self.assertEqual(running, [True, False])
        self.assertEqual(scan_widget.go_pause_pb.text(), "Scan")
        self.assertTrue(imaging.snapshot_pb.isEnabled())
        for widget in motion_controls:
            self.assertTrue(widget.isEnabled(), widget)

    def test_auto_queue(self):
        import json
        from unittest import mock
        from uscope.gui.widgets import BatchImageTab
        ac = self.mw.ac
        with mock.patch.object(ac.scan, "abort_on_failure"), \
                mock.patch.object(BatchImageTab, "batch_cache_load"), \
                mock.patch.object(BatchImageTab, "batch_cache_save"), \
                mock.patch.object(ac.motion_thread, "get_pos_cache",
                                  return_value=dict(x=10., y=20., z=0.)):
            batch = BatchImageTab(ac)
            batch._initUI()
            batch.add_auto("die")
            batch.add_auto("wafer")
            saved = json.loads(json.dumps(batch.scan_configs))
            batch.del_all()
            batch.loadj(saved)
            jobs = [job["auto_setup"] for job in batch.scan_configs]
            self.assertEqual([job["kind"] for job in jobs], ["die", "wafer"])
            self.assertEqual(jobs[1]["start"]["x"], 10.)
            self.assertEqual(jobs[1]["values"]["diameter"], "Auto (curvature)")

    def test_wafer_find_scan(self):
        from unittest import mock
        panorama = self.mw.panoramaTab
        widget = panorama.wafer_setup_widget
        plugin = widget.die_setup.runner.plugin
        wafer = dict(x=2., y=2., radius=1., margin=.1)

        def find():
            plugin.summary = {"wafer": wafer}
            plugin.exposure_lock = 173
            plugin.planner_set_xy3p_corners({
                "ll": dict(x=1., y=1., z=0.),
                "ul": dict(x=1., y=3., z=0.),
                "lr": dict(x=3., y=1., z=0.),
            })

        with mock.patch.object(plugin, "run_test", find), \
                mock.patch.object(widget.scan_widget, "confirm_scan", return_value=True), \
                mock.patch.object(self.mw.ac.scan, "run") as run:
            widget.find_scan_clicked()
            deadline = time.time() + 10
            while widget.running or widget.stop_pb.isEnabled():
                self.assertLess(time.time(), deadline)
                app.processEvents()
                time.sleep(.02)
            run.assert_called_once()
            pc = run.call_args.args[0][0]["pconfig"]
            self.assertEqual(pc["points-xy3p"]["wafer"], wafer)
            self.assertEqual(pc["imager"]["lock_exposure"], 173)
            self.assertTrue(widget.scan_found_pb.isEnabled())

    def test_die_setup(self):
        """
        Panorama Die tab front end of uscope.die_setup: script mocked
        """
        from unittest import mock
        ac = self.mw.ac
        widget = self.mw.panoramaTab.die_setup_widget
        plugin = widget.die_setup.runner.plugin
        release = threading.Event()
        entered = threading.Event()

        def run_test():
            entered.set()
            while not release.wait(0.05):
                plugin.check_running()
            plugin.summary = {"width": 2.0, "height": 2.0, "rotation": 0.0}
            plugin.planner_set_xy3p_corners({
                "ll": {"x": 1.0, "y": 1.0, "z": 0.0},
                "ul": {"x": 1.0, "y": 3.0, "z": 0.0},
                "lr": {"x": 3.0, "y": 1.0, "z": 0.0},
            })

        def wait_done():
            deadline = time.time() + 30
            while widget.running or widget.stop_pb.isEnabled():
                self.assertLess(time.time(), deadline, "die setup hung")
                app.processEvents()
                time.sleep(0.05)

        imaging = self.mw.snapshot_widget
        plugin.run_test = run_test
        try:
            # GUI only activity (busy source) refuses the start
            imaging.taking_snapshot = True
            try:
                widget.find_clicked()
            finally:
                imaging.taking_snapshot = False
            self.assertFalse(widget.running)
            self.assertIn("not started", widget.status_l.text())

            widget.find_clicked()
            self.assertTrue(entered.wait(10))
            self.assertTrue(widget.running)
            self.assertFalse(widget.find_pb.isEnabled())
            self.assertFalse(ac.is_idle())
            self.assertFalse(widget.corners_ready())
            release.set()
            wait_done()
            self.assertTrue(ac.is_idle())
            self.assertIn("XY3P corners set", widget.status_l.text())
            self.assertTrue(widget.corners_ready())
            self.assertFalse(
                widget.die_setup.corners_ready("not the active objective"))
            got = self.mw.panoramaTab.planner_widget_xy3p.peek_corners()
            self.assertEqual(got["ul"], (1.0, 3.0))
            self.assertEqual(widget.freshness()[0], "ok")
            self.assertIn("Find die: done", widget.freshness_l.text())
            xy3p = self.mw.panoramaTab.planner_widget_xy3p
            xy3p.set_corners({"lr": {"x": 3.5, "y": 1.0}})
            self.assertEqual(widget.freshness()[0], "bad")
            xy3p.set_corners({"lr": {"x": 3.0, "y": 1.0}})
            self.assertEqual(widget.freshness()[0], "ok")

            release.clear()
            entered.clear()
            widget.find_clicked()
            self.assertTrue(entered.wait(10))
            with mock.patch("uscope.gui.die_setup.QMessageBox") as mb:
                widget.stop_clicked()
                wait_done()
                mb.warning.assert_called_once()
            self.assertIn("failed: Aborted", widget.status_l.text())
            self.assertEqual(widget.freshness()[0], "bad")
            self.assertFalse(widget.corners_ready())
            self.assertTrue(widget.find_pb.isEnabled())
        finally:
            release.set()
            plugin.__dict__.pop("run_test", None)

    def test_die_find_scan(self):
        """
        Find + Scan: scan confirmed up front, started once Find die is done
        and has released the microscope. Script mocked
        """
        from unittest import mock
        from uscope.gui import imaging as imaging_mod
        ac = self.mw.ac
        panorama = self.mw.panoramaTab
        widget = panorama.die_setup_widget
        plugin = widget.die_setup.runner.plugin
        release = threading.Event()
        entered = threading.Event()
        fail = []

        def run_test():
            entered.set()
            while not release.wait(0.05):
                plugin.check_running()
            if fail:
                plugin.fail("No die")
            plugin.summary = {"width": 2.0, "height": 2.0, "rotation": 0.0}
            plugin.exposure_lock = 173
            plugin.planner_set_xy3p_corners({
                "ll": {"x": 1.0, "y": 1.0, "z": 0.0},
                "ul": {"x": 1.0, "y": 3.0, "z": 0.0},
                "lr": {"x": 3.0, "y": 1.0, "z": 0.0},
            })

        def wait_done():
            deadline = time.time() + 30
            while widget.running or widget.stop_pb.isEnabled():
                self.assertLess(time.time(), deadline, "die setup hung")
                app.processEvents()
                time.sleep(0.05)

        texts = []
        answer = []

        def fake_box(_parent, _title, text, *_args):
            texts.append(text)
            return answer[0]

        scans = []

        def go_current_pconfig(planner=None, **_kwargs):
            # Find die's reservation is released by now
            scans.append((planner, ac.is_idle(), widget.running))

        plugin.run_test = run_test
        panorama.planner_widget_tabs.setCurrentWidget(widget)
        try:
            with mock.patch.object(imaging_mod.QMessageBox, "question",
                                   fake_box), mock.patch.object(
                                       imaging_mod.QMessageBox, "warning",
                                       fake_box), mock.patch.object(
                                           panorama, "go_current_pconfig",
                                           go_current_pconfig):
                # Cancelled: Find die doesn't run either
                answer[:] = [imaging_mod.QMessageBox.Cancel]
                widget.find_scan_clicked()
                self.assertEqual(len(texts), 1)
                self.assertIn("Find die runs first", texts[0])
                self.assertIn("Autofocus corners: done by Find die", texts[0])
                self.assertFalse(widget.running)

                # Confirmed before Find die starts, no second prompt
                answer[:] = [imaging_mod.QMessageBox.Yes]
                widget.find_scan_clicked()
                self.assertTrue(entered.wait(10))
                self.assertEqual(len(texts), 2)
                self.assertTrue(widget.running)
                self.assertFalse(widget.find_scan_pb.isEnabled())
                # Scans the found XY3P corners whatever tab is shown
                panorama.planner_widget_tabs.setCurrentWidget(
                    panorama.planner_widget_xy2p)
                release.set()
                wait_done()
                self.assertEqual(len(texts), 2)
                self.assertEqual(scans,
                                 [(panorama.planner_widget_xy3p, True, False)])
                self.assertIn("scanning", widget.status_l.text())
                self.assertTrue(widget.find_scan_pb.isEnabled())
                # The XY3P tab is shown once the scan starts, once
                panorama.planner_widget_tabs.setCurrentWidget(widget)
                ac.scan.runningChanged.emit(True)
                ac.scan.runningChanged.emit(False)
                self.assertIs(panorama.planner_widget_tabs.currentWidget(),
                              panorama.planner_widget_xy3p)
                panorama.planner_widget_tabs.setCurrentWidget(widget)
                ac.scan.runningChanged.emit(True)
                ac.scan.runningChanged.emit(False)
                self.assertIs(panorama.planner_widget_tabs.currentWidget(),
                              widget)

                # XY3P tab scans of the found corners lock Find die's exposure
                panorama.planner_widget_tabs.setCurrentWidget(
                    panorama.planner_widget_xy3p)
                self.assertEqual(panorama.exposure_lock(), 173)
                answer[:] = [imaging_mod.QMessageBox.Cancel]
                panorama.scan_widget.confirm_scan(die_mode=False)
                self.assertIn("Exposure: 173, fixed by Find die", texts[-1])
                runs = []
                with mock.patch.object(
                        ac.scan, "run",
                        lambda hconfigs, **_kw: runs.append(hconfigs)):
                    type(panorama).go_current_pconfig(panorama)
                self.assertEqual(
                    runs[0][0]["pconfig"]["imager"]["lock_exposure"], 173)
                panorama.planner_widget_tabs.setCurrentWidget(
                    panorama.planner_widget_xy2p)
                self.assertIsNone(panorama.exposure_lock())
                answer[:] = [imaging_mod.QMessageBox.Yes]

                # Find die fails: no scan, the error is shown
                scans.clear()
                release.clear()
                entered.clear()
                fail.append(True)
                panorama.planner_widget_tabs.setCurrentWidget(widget)
                widget.find_scan_clicked()
                self.assertTrue(entered.wait(10))
                with mock.patch("uscope.gui.die_setup.QMessageBox") as mb:
                    release.set()
                    wait_done()
                    mb.warning.assert_called_once()
                self.assertEqual(scans, [])
                self.assertIsNone(panorama.exposure_lock(die_mode=True))
                self.assertIn("failed: No die", widget.status_l.text())
                self.assertFalse(widget.scan_after)
        finally:
            release.set()
            plugin.__dict__.pop("run_test", None)
            panorama.planner_widget_tabs.setCurrentWidget(
                panorama.planner_widget_xy3p)

    def test_scan_eta(self):
        """ETA label right of the scan progress bar"""
        from uscope.gui import imaging as imaging_mod
        now = time.mktime((2026, 12, 21, 13, 0, 0, 0, 0, -1))
        self.assertEqual(imaging_mod.format_eta(5025.4, now=now),
                         "ETA 14:23 (1:23:45 left)")
        self.assertEqual(imaging_mod.format_eta(None), "ETA: estimating")
        scan_widget = self.mw.panoramaTab.scan_widget
        ac = self.mw.ac
        progress = {"remaining_time": 90.0}
        orig = ac.scan_runner.progress_ts
        ac.scan_runner.progress_ts = lambda: progress
        try:
            scan_widget.scan_progress({
                "type": "begin",
                "images_to_capture": 10
            })
            self.assertEqual(scan_widget.eta_l.text(), "ETA: estimating")
            scan_widget.scan_progress({"type": "image", "images_captured": 1})
            self.assertIn("(0:01:30 left)", scan_widget.eta_l.text())
            scan_widget.scan_running_changed(False)
            self.assertEqual(scan_widget.eta_l.text(), "")
        finally:
            ac.scan_runner.progress_ts = orig
            scan_widget.progress_bar.setValue(0)

    def test_cache_roundtrip(self):
        """Snapshot and scan widgets share cachej["imaging"]"""
        imaging = self.mw.snapshot_widget
        scan_widget = self.mw.panoramaTab.scan_widget
        imaging.job_name_le.setText("snapname")
        scan_widget.scan_name_le.setText("scanname")
        scan_widget.html_cb.setChecked(True)
        imaging.add_scalebar_cb.setChecked(True)
        cachej = {}
        imaging.cache_save(cachej)
        self.mw.panoramaTab.cache_save(cachej)
        j = cachej["imaging"]
        self.assertEqual(j["file_name"], "snapname")
        self.assertEqual(j["scan_file_name"], "scanname")
        self.assertTrue(j["html"])
        self.assertTrue(j["add_scalebar"])
        imaging.job_name_le.setText("")
        scan_widget.scan_name_le.setText("")
        imaging.cache_load(cachej)
        self.mw.panoramaTab.cache_load(cachej)
        self.assertEqual(imaging.job_name_le.text(), "snapname")
        self.assertEqual(scan_widget.scan_name_le.text(), "scanname")

    def test_die_tab_scan_widget(self):
        """
        Die tab: only the scan's file name, above the Find die buttons, not
        its options / Scan
        """
        panorama = self.mw.panoramaTab
        tabs = panorama.planner_widget_tabs
        orig = tabs.currentWidget()
        scan_widget = panorama.scan_widget
        die = panorama.die_setup_widget
        orig_name = scan_widget.scan_name_le.text()
        self.mw.show_tab("Panorama")
        try:
            tabs.setCurrentWidget(die)
            # Local stitch status
            self.assertFalse(scan_widget.isHidden())
            self.assertTrue(scan_widget.name_w.isHidden())
            self.assertTrue(scan_widget.controls_w.isHidden())
            app.processEvents()
            self.assertTrue(die.scan_name_le.isVisible())
            self.assertGreater(die.scan_name_le.y(), die.input.y())
            self.assertLess(die.scan_name_le.y(), die.find_pb.y())

            # Same name, whichever is edited
            die.scan_name_le.setText("diename")
            self.assertEqual(scan_widget.scan_name_le.text(), "diename")
            self.assertEqual(
                panorama.active_planner_widget().get_current_planner_hconfig()
                ["out_dir_config"]["user_basename"], "diename")
            die.scan_name_le.setCursorPosition(3)
            die.scan_name_le.insert("X")
            self.assertEqual(scan_widget.scan_name_le.text(), "dieXname")
            self.assertEqual(die.scan_name_le.cursorPosition(), 4)
            tabs.setCurrentWidget(panorama.planner_widget_xy3p)
            self.assertFalse(scan_widget.name_w.isHidden())
            self.assertFalse(scan_widget.controls_w.isHidden())
            scan_widget.scan_name_le.setText("xyname")
            self.assertEqual(die.scan_name_le.text(), "xyname")
        finally:
            scan_widget.scan_name_le.setText(orig_name)
            tabs.setCurrentWidget(orig)

    def test_die_setup_cache(self):
        """Die setup always starts sampling exposure, without debug images"""
        widget = self.mw.panoramaTab.die_setup_widget
        exposure = widget.input.iws["Exposure"].widget
        debug = widget.input.iws["Save debug images"].widget
        step = widget.input.iws["Edge step (fraction of view)"].widget
        orig_step = step.text()
        try:
            self.assertEqual(debug.currentText(), "No")
            exposure.setCurrentText("Keep current")
            debug.setCurrentText("Yes")
            step.setText("0.5")
            cachej = {}
            widget._cache_save(cachej)
            self.assertNotIn("exposure", cachej["die_setup"])
            self.assertNotIn("save_debug", cachej["die_setup"])
            cachej["die_setup"]["exposure"] = "Keep current"
            cachej["die_setup"]["save_debug"] = "Yes"
            exposure.setCurrentText("Sample")
            debug.setCurrentText("No")
            step.setText(orig_step)
            widget._cache_load(cachej)
            self.assertEqual(exposure.currentText(), "Sample")
            self.assertEqual(debug.currentText(), "No")
            self.assertEqual(step.text(), "0.5")
        finally:
            exposure.setCurrentText("Sample")
            debug.setCurrentText("No")
            step.setText(orig_step)

    def test_scan_settings_summary(self):
        ac = self.mw.ac
        self.assertIn(self.mw.imagerTab.scan_settings_summary,
                      ac.scan.settings_summaries)
        self.assertEqual(self.mw.imagerTab.scan_settings_summary(), [])
        ippj = ac.scan.post_process_ippj()
        self.assertIn("fiji_stitch", ippj)

    def test_start_scan_dialog(self):
        from uscope.gui import imaging as imaging_mod
        scan_widget = self.mw.panoramaTab.scan_widget
        self.mw.panoramaTab.planner_widget_tabs.setCurrentWidget(
            self.mw.panoramaTab.planner_widget_xy2p)
        texts = []

        def fake_box(_parent, _title, text, *_args):
            texts.append(text)
            return imaging_mod.QMessageBox.Cancel

        orig = (imaging_mod.QMessageBox.question,
                imaging_mod.QMessageBox.warning)
        imaging_mod.QMessageBox.question = fake_box
        imaging_mod.QMessageBox.warning = fake_box
        self.mw.ac.scan.settings_summaries.append(lambda: ["Summary line"])
        try:
            scan_widget.go_pause_clicked()
        finally:
            (imaging_mod.QMessageBox.question,
             imaging_mod.QMessageBox.warning) = orig
            self.mw.ac.scan.settings_summaries.pop()
        self.assertEqual(len(texts), 1)
        self.assertIn("Autofocus corners", texts[0])
        self.assertIn("\nSummary line", texts[0])
        self.assertFalse(self.mw.ac.scan.is_running())

    def test_snapshot_widget(self):
        ac = self.mw.ac
        snapshot_widget = self.mw.snapshot_widget
        self.assertIs(ac.snapshot_widget, snapshot_widget)
        # Placed by the Snapshots tab
        self.assertTrue(
            self.mw.snapshotsTab.isAncestorOf(snapshot_widget))
        self.assertFalse(ac.is_taking_snapshot())
        self.assertIn(ac.image_save_extension(), (".jpg", ".tif"))
        status = {}
        ac.subsystem.system_status_ts(status, {})
        self.assertEqual(status["scripting"], {"running": False})
        self.assertFalse(status["taking_snapshot"])

    def test_take_snapshot(self):
        from PIL import Image
        from uscope.gui.snapshot_plan import build_plan, dimensions
        ac = self.mw.ac
        expected = build_plan(ac)
        captured = []
        ac.snapshotCaptured.connect(captured.append)
        try:
            ac.microscope.take_snapshot()
            deadline = time.time() + 30
            while not captured or ac.is_taking_snapshot():
                self.assertLess(time.time(), deadline, "snapshot timed out")
                app.processEvents()
                time.sleep(0.05)
        finally:
            ac.snapshotCaptured.disconnect(captured.append)
        # Exactly one snapshot per request
        app.processEvents()
        self.assertEqual(len(captured), 1)
        fn = captured[0]["captured_image"].meta["save_filename"]
        self.assertTrue(os.path.exists(fn), fn)
        with Image.open(fn) as im:
            self.assertIn(dimensions(im.size), expected.output)

    def test_planner_role(self):
        ac = self.mw.ac
        self.assertIs(ac.scan.planner, self.mw.panoramaTab)
        corners = {
            "ll": {"x": 1.0, "y": 2.0, "z": 0.0},
            "ul": {"x": 1.0, "y": 3.0, "z": 0.0},
            "lr": {"x": 2.0, "y": 2.0, "z": 0.0},
        }
        ac.set_planner_xy3p_corners(corners)
        app.processEvents()
        got = self.mw.panoramaTab.planner_widget_xy3p.peek_corners()
        self.assertEqual(dict(got), {
            "ll": (1.0, 2.0),
            "ul": (1.0, 3.0),
            "lr": (2.0, 2.0)
        })

    def test_xy3p_hconfig(self):
        """XY3P scans use the Qt free corner expansion (uscope.planner.xy3p)"""
        ac = self.mw.ac
        planner = self.mw.panoramaTab.planner_widget_xy3p
        corners = {
            "ll": {"x": 1.0, "y": 2.0, "z": 0.0},
            "ul": {"x": 1.0, "y": 3.0, "z": 0.0},
            "lr": {"x": 2.0, "y": 2.0, "z": 0.0},
        }
        planner.set_corners(corners)
        hconfig = planner.get_current_planner_hconfig()
        pconfig = hconfig["pconfig"]
        x_view = ac.objective_config()["x_view"]
        self.assertEqual(pconfig["points-xy3p"]["corners"],
                         xy3p.planner_corners(ac.usc, corners, x_view))
        _x_view, y_view = xy3p.view_wh(ac.usc, x_view)
        self.assertAlmostEqual(pconfig["points-xy3p"]["corners"]["ll"]["y"],
                               2.0 - y_view / 2)
        self.assertEqual(pconfig["app"]["app"], "argus")
        # Main window widgets contributed (ex: Imager tab)
        self.assertIn("properties", pconfig["imager"])

    def test_afgo(self):
        """Autofocus corners then go, with autofocus and go stubbed out"""
        ac = self.mw.ac
        panorama = self.mw.panoramaTab
        planner = panorama.planner_widget_xy3p
        corners = {
            "ll": {"x": 0.0, "y": 0.0, "z": 0.0},
            "ul": {"x": 0.0, "y": 0.2, "z": 0.0},
            "lr": {"x": 0.2, "y": 0.0, "z": 0.0},
        }
        planner.set_corners(corners)
        visited = []
        went = []

        def auto_focus(objective_config, block):
            pos = ac.motion_thread.get_pos_cache()
            visited.append((pos["x"], pos["y"]))
            ac.motion_thread.move_absolute({"z": 0.01 * len(visited)},
                                           block=True)
            ac.motion_thread.command("update_pos_cache", block=True)

        ac.image_processing_thread.auto_focus = auto_focus
        busy = []

        def go(parent, done):
            # The scan starts under the corner autofocus reservation
            busy.append(ac.operations.busy_reason())
            ac.operations.check(parent=parent)
            busy.append(ac.motion_thread._jog_enabled)
            went.append(parent)
            done.set()

        panorama.emit_go_current_pconfig = go
        try:
            panorama.scan_widget.afgo(planner)
            # Corner autofocus owns the stage: other starts and jogs refused
            self.assertFalse(ac.is_idle())
            with self.assertRaisesRegex(RuntimeError, "scan"):
                ac.reserve_script(self)
            deadline = time.time() + 30
            while not went or ac.operations.busy_reason():
                self.assertLess(time.time(), deadline, "afgo timed out")
                app.processEvents()
                time.sleep(0.01)
        finally:
            del ac.image_processing_thread.auto_focus
            del panorama.emit_go_current_pconfig
        self.assertEqual(busy, ["A scan is starting", False])
        # No scan started (stubbed): jogging is back
        self.assertTrue(ac.motion_thread._jog_enabled)
        self.assertEqual(visited, [(corners[name]["x"], corners[name]["y"])
                                   for name in xy3p.AF_CORNER_NAMES])
        for i, name in enumerate(xy3p.AF_CORNER_NAMES):
            pos = planner.get_corner_widget_pos(name)
            self.assertAlmostEqual(pos["z"], 0.01 * (i + 1))

    def test_afgo_busy(self):
        ac = self.mw.ac
        panorama = self.mw.panoramaTab
        with ac.reserve_script(self):
            panorama.scan_widget.afgo(panorama.planner_widget_xy3p)
            self.assertTrue(ac.motion_thread._jog_enabled)
        self.assertTrue(ac.is_idle())

    def test_afgo_stop(self):
        """A stop during corner autofocus releases the reservation"""
        from uscope.microscope import MicroscopeStop
        ac = self.mw.ac
        panorama = self.mw.panoramaTab

        def auto_focus(objective_config, block):
            raise MicroscopeStop()

        ac.image_processing_thread.auto_focus = auto_focus
        try:
            panorama.scan_widget.afgo(panorama.planner_widget_xy3p)
            deadline = time.time() + 30
            while ac.operations.busy_reason():
                self.assertLess(time.time(), deadline, "afgo timed out")
                app.processEvents()
                time.sleep(0.01)
        finally:
            del ac.image_processing_thread.auto_focus
        self.assertTrue(ac.motion_thread._jog_enabled)

    def test_corner_moveto_busy(self):
        from unittest.mock import patch
        ac = self.mw.ac
        planner = self.mw.panoramaTab.planner_widget_xy3p
        planner.set_corners({"ll": {"x": 0.1, "y": 0.1, "z": 0.0}})
        with patch.object(ac.motion_thread, "move_absolute") as move:
            with ac.reserve_script(self):
                planner.corner_widgets["ll"]["pb_go"].click()
            move.assert_not_called()
            planner.corner_widgets["ll"]["pb_go"].click()
            move.assert_called_once()

    def test_script_image_while_reserved(self):
        """A script's own captures aren't refused by its reservation"""
        from uscope.scripting import ScriptingPlugin, ScriptHost
        ac = self.mw.ac
        got = []

        class Plugin(ScriptingPlugin):

            def run_test(self):
                got.append(ac.operations.busy_reason())
                got.append(self.image(wait_imaging_ok=False).size)

        plugin = Plugin(session=ac, host=ScriptHost())
        plugin.start()
        plugin.join(timeout=30)
        self.assertTrue(plugin.succeeded(), plugin.result_message)
        self.assertEqual(got[0], "Plugin is running")
        self.assertEqual(len(got[1]), 2)
        self.assertTrue(ac.is_idle())

    def menu_texts(self, menu):
        return [a.text() for a in menu.actions() if a.text()]

    def test_menus(self):
        mw = self.mw
        self.assertIn("Advanced objective", self.menu_texts(mw.videoMenu))
        self.assertEqual(self.menu_texts(mw.motionMenu), [
            "Invert keyboard/joystick XY", "Advanced movement", "Limit display"
        ])
        # Was broken: called a method only the top motion widget has
        mw.invertKJXY.setChecked(True)
        mw.invertKJXYTriggered()
        self.assertEqual(mw.top_widget.motion_widget.kj_xy_scalar, -1.0)
        mw.invertKJXY.setChecked(False)
        mw.invertKJXYTriggered()
        self.assertEqual(mw.top_widget.motion_widget.kj_xy_scalar, 1.0)

    def test_expert_hooks(self):
        mw = self.mw
        main = mw.mainTab
        imager = mw.imagerTab
        main.advanced_objective_action.setChecked(True)
        try:
            mw.expertView.setChecked(False)
            mw.expertViewTriggered()
            self.assertFalse(main.advanced_objective_action.isVisible())
            self.assertTrue(imager.advanced_widget.isHidden())
            mw.expertView.setChecked(True)
            mw.expertViewTriggered()
            self.assertTrue(main.advanced_objective_action.isVisible())
            self.assertFalse(imager.advanced_widget.isHidden())
            cachej = {}
            main.cache_save(cachej)
            mw.panoramaTab.cache_save(cachej)
            self.assertTrue(
                cachej["main_window"]["display_advanced_objective"])
            self.assertIn("display_limits", cachej["main_window"])
        finally:
            main.advanced_objective_action.setChecked(False)
            main.update_advanced()

    def test_log(self):
        ac = self.mw.ac
        text = ac.log_widget.toPlainText()
        self.assertTrue(text.startswith("pyuscope starting"), text[:200])
        # Logged by ArgusCommon before any tab exists
        self.assertIn("VIDSRC: Using Gstreamer source", text)
        ac.log("test_log message")
        self.assertIn("test_log message", ac.log_widget.toPlainText())

    def test_options_pages(self):
        tabs = self.mw.argus_options_window.tabs
        names = [tabs.tabText(i) for i in range(tabs.count())]
        self.assertEqual(
            names,
            ["General", "Objectives", "Optics", "Calibration", "Instruments"])


if __name__ == "__main__":
    unittest.main()
