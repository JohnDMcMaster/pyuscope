#!/usr/bin/env -S uv run
"""Argus MainWindow constructed offscreen on mock-grbl: tab set and shutdown"""

import os
import tempfile
import threading
import time
import unittest

_TMP = tempfile.mkdtemp(prefix="pyuscope-argus-gui-")
os.environ["PYUSCOPE_DATA_DIR"] = _TMP
os.environ["PYUSCOPE_MICROSCOPE"] = "mock-grbl"
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# No xystitch server: no xystitch tab
os.environ["XYREMOTE_CONFIG"] = os.path.join(_TMP, "xyremote.json")
os.environ.pop("XYREMOTE_URL", None)

import matplotlib

matplotlib.use("Agg")

from PyQt5.QtWidgets import QApplication

from uscope.gui import video_sink

video_sink.setup_qt_platform()
app = QApplication.instance() or QApplication([])

from uscope import config as uconfig
from uscope.app.argus.main import MainWindow
from uscope.planner import xy3p

MAIN_TABS = [
    "Main",
    "Snapshots",
    "Measure",
    "Minimap",
    "Panorama",
    "Imager",
]
EXPERT_TABS = [
    "GRBL",
    "Calibrate",
    "Objective eval",
    "Batch",
    "Scripting",
    "CloudStitch",
]


class TestArgusGui(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        uconfig.usc = None
        cls.mw = MainWindow(microscope="mock-grbl")

    @classmethod
    def tearDownClass(cls):
        cls.mw.shutdown()

    def shown_tabs(self):
        tw = self.mw.tab_widget
        return [tw.tabText(i) for i in range(tw.count())]

    def test_tab_order(self):
        self.assertEqual(list(self.mw.ac.tabs), MAIN_TABS + EXPERT_TABS)

    def test_expert_view(self):
        self.mw.expertView.setChecked(False)
        self.mw.expertViewTriggered()
        self.assertEqual(self.shown_tabs(), MAIN_TABS)
        self.mw.expertView.setChecked(True)
        self.mw.expertViewTriggered()
        self.assertEqual(self.shown_tabs(), MAIN_TABS + EXPERT_TABS)

    def test_get_tab(self):
        for name in ("Main", "Panorama", "Calibrate", "ObjectiveEval",
                     "objectives", "optics", "calibration", "instruments"):
            self.assertIsNotNone(self.mw.get_tab(name), name)
        self.assertIsNone(self.mw.get_tab("nonexistent"))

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

    def test_scan_settings_summary(self):
        ac = self.mw.ac
        self.assertIn(self.mw.imagerTab.scan_settings_summary,
                      ac.scan.settings_summaries)
        self.assertEqual(self.mw.imagerTab.scan_settings_summary(), [])
        ippj = ac.scan.post_process_ippj()
        self.assertIn("cloud_stitch", ippj)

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
            self.assertLess(
                imager.capture_tabs.indexOf(imager.advanced_widget), 0)
            mw.expertView.setChecked(True)
            mw.expertViewTriggered()
            self.assertTrue(main.advanced_objective_action.isVisible())
            self.assertGreaterEqual(
                imager.capture_tabs.indexOf(imager.advanced_widget), 0)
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
