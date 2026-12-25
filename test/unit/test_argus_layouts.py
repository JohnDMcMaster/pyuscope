#!/usr/bin/env -S uv run
"""
Argus GUI layouts (uscope/gui/plugins.py LAYOUTS): MainWindow on mock-grbl
with only some tabs. Tabs left out must not be needed by the rest
"""

import os
import tempfile
import time
import unittest
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="pyuscope-argus-layouts-")
os.environ["PYUSCOPE_DATA_DIR"] = _TMP
# Not ~/.pyuscope: may have a stitch server, tests must never upload
os.environ["PYUSCOPE_CONFIG"] = os.path.join(
    os.environ["PYUSCOPE_DATA_DIR"], "none.j5")
os.environ["PYUSCOPE_MICROSCOPE"] = "mock-grbl"
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import matplotlib

matplotlib.use("Agg")

from PyQt5.QtWidgets import QApplication

from uscope.gui import video_sink

video_sink.setup_qt_platform()
app = QApplication.instance() or QApplication([])

from uscope import config as uconfig
from uscope.gui import plugins as gui_plugins
from uscope.app.argus.main import MainWindow

OPTIONS_PAGES = ["General", "Objectives", "Optics", "Calibration", "Instruments"]


def wait_until(cond, timeout=30):
    deadline = time.time() + timeout
    while not cond():
        if time.time() > deadline:
            raise AssertionError("timed out")
        app.processEvents()
        time.sleep(0.05)


class TestResolveLayout(unittest.TestCase):

    def test_names(self):
        layouts = dict(gui_plugins.LAYOUTS)
        self.assertIsNone(gui_plugins.resolve_layout(None, layouts))
        self.assertIsNone(gui_plugins.resolve_layout("full", layouts))
        self.assertEqual(gui_plugins.resolve_layout("camera", layouts),
                         gui_plugins.LAYOUTS["camera"])
        self.assertEqual(gui_plugins.resolve_layout(["Main"], layouts),
                         ["Main"])
        with self.assertRaises(ValueError):
            gui_plugins.resolve_layout("nonexistent", layouts)
        with self.assertRaises(ValueError):
            gui_plugins.resolve_layout([1, 2], layouts)

    def test_load_order(self):
        """Layout order is display order, options pages always loaded"""
        logs = []
        plugins = gui_plugins.load_plugins(log=logs.append,
                                           layout=["Imager", "Main", "Bogus"])
        main = [p.name for p in plugins if p.placement == gui_plugins.MAIN]
        options = [
            p.title for p in plugins if p.placement == gui_plugins.OPTIONS
        ]
        self.assertEqual(main, ["Imager", "Main"])
        self.assertEqual(options, OPTIONS_PAGES[1:])
        self.assertTrue(any("Bogus" in l for l in logs), logs)


    def test_group_order(self):
        """A group's tabs stay together, where its first one is listed"""

        def order(plugins, tab_names=None):
            key = gui_plugins.main_tab_key(plugins, tab_names)
            return [p.name for p in sorted(plugins, key=key)]

        P = gui_plugins.GuiPlugin
        plugins = [
            P("a", tab="", order=10),
            P("g2", tab="", order=200, group="New"),
            P("scripting", tab="", order=100, group="Advanced"),
            P("b", tab="", order=30),
            P("g1", tab="", order=20, group="New"),
            P("c", tab="", order=110),
        ]
        self.assertEqual(order(plugins),
                         ["a", "g1", "g2", "b", "c", "scripting"])
        self.assertEqual(
            order(plugins, ["scripting", "g2", "a", "g1", "c", "b"]),
            ["scripting", "g2", "g1", "a", "c", "b"])

    def test_xystitch_group(self):
        """Next to Stitching when a stitch server is configured"""
        with mock.patch("uscope.xystitch.remote_configured",
                        return_value=True):
            plugins = gui_plugins.load_plugins(log=lambda _msg: None)
        self.assertEqual([p.title for p in plugins if p.group == "Panorama"],
                         ["Panorama", "Stitching", "xystitch", "Batch"])


class LayoutTest(unittest.TestCase):
    LAYOUT = None

    @classmethod
    def setUpClass(cls):
        uconfig.usc = None
        from uscope.gui_plugins.ring_light import GUI_PLUGINS
        with mock.patch.object(GUI_PLUGINS[0], "present", return_value=False):
            cls.mw = MainWindow(microscope="mock-grbl", layout=cls.LAYOUT)

    @classmethod
    def tearDownClass(cls):
        cls.mw.shutdown()
        # Its threads would crash the interpreter as it exits
        assert not cls.mw.ac.vidpip.player.get_state(0).state.value_nick == (
            "playing"), "video pipeline still running"

    def shown_tabs(self):
        tw = self.mw.tab_widget
        return [tw.tabText(i) for i in range(tw.count())]

    def group_tabs(self, group):
        tw = self.mw.group_widgets[group]
        return [tw.tabText(i) for i in range(tw.count())]

    def take_snapshot(self):
        ac = self.mw.ac
        captured = []
        ac.snapshotCaptured.connect(captured.append)
        try:
            ac.microscope.take_snapshot()
            wait_until(lambda: captured and not ac.is_taking_snapshot())
        finally:
            ac.snapshotCaptured.disconnect(captured.append)
        return captured[0]

    def check_common(self):
        mw = self.mw
        ac = mw.ac
        tabs = mw.argus_options_window.tabs
        self.assertEqual([tabs.tabText(i) for i in range(tabs.count())],
                         OPTIONS_PAGES)
        self.assertTrue(ac.is_idle())
        status = {}
        ac.subsystem.system_status_ts(status, {})
        self.assertFalse(status["taking_snapshot"])
        # Expert view toggles without the missing tabs
        for expert in (False, True):
            mw.expertView.setChecked(expert)
            mw.expertViewTriggered()
        # Poll timer (200 ms) for every remaining tab
        polli = mw.polli
        wait_until(lambda: mw.polli >= polli + 5)
        cachej = {}
        mw.cachej = cachej
        mw.cache_save()
        mw.cache_load()
        fn = self.take_snapshot()["captured_image"].meta["save_filename"]
        self.assertTrue(os.path.exists(fn), fn)


class TestRingLayout(unittest.TestCase):

    def test_camera_ring(self):
        from uscope.gui_plugins.ring_light import GUI_PLUGINS
        from uscope.gui_plugins.ring_light.tab import RingLightTab
        uconfig.usc = None
        with mock.patch.object(GUI_PLUGINS[0], "present", return_value=True), \
                mock.patch.object(RingLightTab, "_connect"):
            mw = MainWindow(microscope="mock-grbl", layout="camera")
        self.addCleanup(mw.shutdown)
        group = mw.group_widgets["Imager"]
        self.assertEqual([group.tabText(i) for i in range(group.count())],
                         ["Controls", "HDR", "Stacking", "Misc", "Ring light"])
        self.assertEqual(mw.tab_widget.indexOf(mw.get_tab("RingLight")), -1)
        mw.show_tab("RingLight")
        self.assertIs(mw.tab_widget.currentWidget(), group)
        self.assertIs(group.currentWidget(), mw.get_tab("RingLight"))
        ring = mw.get_tab("RingLight")
        snap = mw.snapshot_widget
        snap.job_name_le.setText("die_A")
        self.assertEqual(ring.job_name_le.text(), "die_A")
        ring.job_name_le.setText("wafer_3")
        self.assertEqual(snap.job_name_le.text(), "wafer_3")
        ring.snapshot_suffix_cb.setCurrentIndex(1)
        self.assertEqual(snap.save_extension(), ".tif")
        snap.snapshot_suffix_cb.setCurrentIndex(0)
        self.assertEqual(ring.snapshot_suffix_cb.currentText(), ".jpg")
        group.bar.setCurrentIndex(1)
        self.assertIs(group.currentWidget(), mw.imagerTab)
        self.assertEqual(mw.imagerTab.current_group_page(), "HDR")


class TestCameraLayout(LayoutTest):
    LAYOUT = "camera"

    def test_tabs(self):
        expected = [name for name in gui_plugins.LAYOUTS["camera"]
                    if name != "RingLight"]
        self.assertEqual(list(self.mw.ac.tabs), expected)
        for name in ("Panorama", "Minimap", "Batch", "GRBL"):
            self.assertIsNone(self.mw.get_tab(name), name)
        self.assertIsNone(self.mw.ac.scan.planner)
        self.assertEqual(list(self.mw.group_widgets), ["Imager", "Advanced"])
        self.mw.expertView.setChecked(True)
        self.mw.expertViewTriggered()
        self.assertEqual(self.shown_tabs(),
                         ["Main", "Snapshots", "Measure", "Imager", "Advanced"])
        self.assertEqual(self.group_tabs("Advanced"),
                         ["Calibrate", "Scripting"])
        self.mw.expertView.setChecked(False)
        self.mw.expertViewTriggered()
        self.assertEqual(self.shown_tabs(),
                         ["Main", "Snapshots", "Measure", "Imager"])

    def test_common(self):
        self.check_common()

    def test_menus(self):
        texts = [a.text() for a in self.mw.motionMenu.actions()]
        self.assertNotIn("Limit display", texts)
        self.assertIn("Advanced movement", texts)

    def test_snapshot_widget_placed(self):
        self.assertTrue(self.mw.get_tab("Snapshots").isAncestorOf(
            self.mw.snapshot_widget))


EXAMPLES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                            "..", "examples")


class TestProbeStationLayout(LayoutTest):
    """External example package: examples/gui_plugins/probe_station"""
    LAYOUT = "probe_station"

    @classmethod
    def setUpClass(cls):
        bc = uconfig.get_bc()
        cls.old_script_dirs = bc.j.get("script_dirs")
        bc.j["script_dirs"] = {"examples": EXAMPLES_DIR}
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        bc = uconfig.get_bc()
        if cls.old_script_dirs is None:
            bc.j.pop("script_dirs", None)
        else:
            bc.j["script_dirs"] = cls.old_script_dirs

    def test_tabs(self):
        self.assertEqual(
            list(self.mw.ac.tabs),
            ["Main", "Probe sites", "Snapshots", "Measure", "Scripting"])
        self.assertIsNone(self.mw.get_tab("Panorama"))

    def test_common(self):
        self.check_common()

    def test_sites(self):
        mw = self.mw
        ac = mw.ac
        tab = mw.get_tab("Probe sites")
        tab.sites = []
        ac.motion_thread.move_absolute({"x": 1.0, "y": 2.0}, block=True)
        ac.motion_thread.update_pos_cache()
        wait_until(lambda: abs(ac.motion_thread.get_pos_cache()["x"] - 1.0) <
                   1e-3)
        tab.name_le.setText("pad A")
        tab.add_pb.click()
        self.assertEqual(tab.table.rowCount(), 1)
        self.assertEqual(tab.sites[0]["name"], "pad A")

        ac.motion_thread.move_absolute({"x": 3.0, "y": 4.0}, block=True)
        tab.go_to(0)
        ac.motion_thread.update_pos_cache()
        wait_until(lambda: abs(ac.motion_thread.get_pos_cache()["x"] - 1.0) <
                   1e-3 and abs(ac.motion_thread.get_pos_cache()["y"] - 2.0)
                   < 1e-3)

        cachej = {}
        tab.cache_sn_save(cachej)
        tab.sites = []
        tab.cache_sn_load(cachej)
        self.assertEqual(tab.sites[0]["name"], "pad A")
        self.assertEqual(tab.table.item(0, 0).text(), "pad A")

        texts = [a.text() for a in mw.motionMenu.actions()]
        self.assertIn("Save probe site", texts)


class TestPanoramaLayout(LayoutTest):
    """Planner pages without the rest of the group"""
    LAYOUT = ["Panorama", "Main"]

    def test_tabs(self):
        self.assertEqual(self.shown_tabs(), ["Panorama", "Main"])
        self.assertEqual(self.group_tabs("Panorama"), ["XY3P", "XY2P", "Die", "Wafer"])

    def test_common(self):
        self.check_common()


class TestMinimalLayout(LayoutTest):
    """No Main tab: log, objective and motion widgets aren't shown"""
    LAYOUT = ["Imager"]

    def test_tabs(self):
        self.assertEqual(list(self.mw.ac.tabs), ["Imager"])
        self.assertIsNone(self.mw.mainTab)

    def test_common(self):
        self.check_common()
        # Log still works without a tab showing it
        self.mw.ac.log("minimal layout log")
        self.assertIn("minimal layout log",
                      self.mw.ac.log_widget.toPlainText())

    def test_snapshot_widget_hidden(self):
        self.assertIs(self.mw.snapshot_widget.parentWidget(), self.mw)
        self.assertTrue(self.mw.snapshot_widget.isHidden())


if __name__ == "__main__":
    unittest.main()
