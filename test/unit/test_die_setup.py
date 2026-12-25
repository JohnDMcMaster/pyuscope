#!/usr/bin/env -S uv run
"""
Dry run of uscope/script/die_setup.py against a headless mock microscope
whose camera renders a synthetic die at the stage position
"""

from collections import OrderedDict
import json
import math
import os
import shutil
import tempfile
import threading

# Keep test data out of the working tree
# Must be set before uscope.config is imported
_TMP_ROOT = tempfile.mkdtemp(prefix="pyuscope-test-die-setup-")
# Debug images too
tempfile.tempdir = _TMP_ROOT
os.environ["PYUSCOPE_DATA_DIR"] = os.path.join(_TMP_ROOT, "data")
os.environ["PYUSCOPE_MICROSCOPE"] = "mock-grbl"

import unittest
import unittest.mock

import numpy as np
from PIL import Image

from uscope.imager.imager import CapturedImage, MockImager
from uscope.imager.properties import MockImagerProperties
from uscope.operations import OperationBusy
from uscope.scripting import (HeadlessScriptHost, ScriptRunner,
                              input_defaults)
from uscope.session import HeadlessSession
from uscope.script.die_setup import (METER_TARGET, SEARCH_MOSAIC, SEARCH_WALK,
                                     Runout, bottom_row, choose_exposure,
                                     edge_inset, highlight_level, left_row,
                                     top_row)
from uscope import pushbroom
from uscope.minimap import row_axis, row_pos

from test_die_finder import SyntheticDie
from test_die_finder_real import RealDie

REPO_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", ".."))
SCRIPT = os.path.join(REPO_DIR, "uscope", "script", "die_setup.py")


def tearDownModule():
    shutil.rmtree(_TMP_ROOT, ignore_errors=True)


class DieImager(MockImager):
    """
    Renders self.die at the current stage position
    Auto exposure: exposure follows a position dependent "ideal" value
    """
    def __init__(self, width, height):
        super().__init__(width=width, height=height)
        self.die = None
        self.exposure = 1000
        self.auto_exposure = False
        # None: images don't depend on exposure
        # Else: brightness scale at the auto exposure value, linear in exposure
        self.response = None

    def ideal_exposure(self, pos):
        return int(1000 + 100 * pos["x"])

    def pos(self):
        return self.microscope.motion_thread.get_pos_cache()

    def get(self, **_kwargs):
        pos = self.pos()
        if self.auto_exposure:
            self.exposure = self.ideal_exposure(pos)
        im = self.die.render((pos["x"], pos["y"]))
        if self.response is not None:
            scale = self.response * self.exposure / self.ideal_exposure(pos)
            im = np.clip(im * scale, 0, 255).astype(np.uint8)
        return CapturedImage(image=Image.fromarray(im))

    def _set_properties(self, vals):
        for k, v in vals.items():
            if k == "exposure":
                self.exposure = int(v)
            elif k == "auto_exposure":
                self.auto_exposure = bool(v)
            else:
                super()._set_properties({k: v})

    def _get_properties(self):
        ret = super()._get_properties()
        if self.auto_exposure:
            self.exposure = self.ideal_exposure(self.pos())
        ret["exposure"] = self.exposure
        ret["auto_exposure"] = self.auto_exposure
        return ret


class DieImagerProperties(MockImagerProperties):
    """exposure / auto_exposure of the DieImager"""
    def __init__(self, session):
        super().__init__(session,
                         groups=OrderedDict([("Controls", [
                             {
                                 "prop_name": "exposure",
                                 "type": "int",
                                 "min": 1,
                                 "max": 1000000,
                                 "default": 1000,
                             },
                             {
                                 "prop_name": "auto_exposure",
                                 "type": "bool",
                                 "default": False,
                             },
                         ])]))
        self.setup()

    def _raw_prop_write(self, name, value):
        self.session.imager._set_properties({name: value})

    def _raw_prop_read(self, name):
        return self.session.imager._get_properties()[name]

    def get_exposure_disp_property(self):
        return "exposure"

    def get_auto_exposure_disp_property(self):
        return "auto_exposure"


class TestDieSetup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.imager = DieImager(800, 750)
        cls.session = HeadlessSession(microscope_name="mock-grbl",
                                      imager=cls.imager,
                                      argus_state=False)
        cls.session.imager_properties = DieImagerProperties(cls.session)

    @classmethod
    def tearDownClass(cls):
        cls.session.shutdown()

    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=_TMP_ROOT)
        self.logs = []
        self.host = HeadlessScriptHost(image_dir=os.path.join(
            self.tmp, "images"),
                                       log_fn=self.logs.append)
        self.runner = ScriptRunner(session=self.session, host=self.host)
        self.objective = self.session.objective_config()
        self.x_view = self.objective["x_view"]
        self.mm_per_px = self.x_view / 800

    def setup_die(self, **kwargs):
        die = SyntheticDie(wh=(800, 750), mm_per_px=self.mm_per_px, **kwargs)
        self.imager.die = die
        self.imager.auto_exposure = False
        self.imager.exposure = 1000
        vw, vh = die.view_wh()
        start = die.ll + (0.15 * vw, 0.1 * vh)
        self.session.motion_thread.move_absolute(
            {
                "x": float(start[0]),
                "y": float(start[1])
            }, block=True)
        return die

    def run_script(self, overrides={}, timeout=300, patch=None):
        plugin = self.runner.load(SCRIPT)
        if patch:
            patch(plugin)
        input_ = input_defaults(plugin.input_config())
        # Autofocus on a flat synthetic image is slow and meaningless
        # Mock stage can't pushbroom: see FakeSweeper
        input_.update({
            "autofocus_start": "No",
            "autofocus_corners": "No",
            "refocus_views": 0,
            "search": SEARCH_WALK,
        })
        input_.update(overrides)
        self.runner.run(input_)
        self.assertTrue(self.host.done_event.wait(timeout), "script hung")
        plugin.join(timeout=5)
        return plugin

    def expected_xy3p(self, die, border=0.2):
        vw, vh = die.view_wh()
        c = die.corners()
        u = (c["lr"] - c["ll"]) / np.linalg.norm(c["lr"] - c["ll"])
        v = (c["ul"] - c["ll"]) / np.linalg.norm(c["ul"] - c["ll"])
        bx, by = border * vw, border * vh
        return {
            "ll": c["ll"] - bx * u - by * v + (vw / 2, vh / 2),
            "lr": c["lr"] + bx * u - by * v + (-vw / 2, vh / 2),
            "ul": c["ul"] - bx * u + by * v + (vw / 2, -vh / 2),
        }

    def check_corners(self, die, tol=None):
        if tol is None:
            tol = 0.03 * self.x_view
        got = self.session.xy3p.get_corners()
        self.assertEqual(sorted(got), ["ll", "lr", "ul"], "\n".join(self.logs))
        expected = self.expected_xy3p(die)
        for name in ("ll", "lr", "ul"):
            p = np.array((got[name]["x"], got[name]["y"]))
            err = np.linalg.norm(p - expected[name])
            self.assertLess(err, tol, f"{name}: {p} vs {expected[name]}")
            self.assertIn("z", got[name])

    def test_rotated_die(self):
        self.session.xy3p.clear()
        die = self.setup_die(ll=(20.0, 30.0),
                             width=2.0,
                             height=1.5,
                             rotation=2.5,
                             skew=1.0)
        plugin = self.run_script({"after": "Set corners only"})
        self.assertTrue(plugin.succeeded(),
                        "%s\n%s" % (plugin.result_message, "\n".join(
                            self.logs)))
        self.check_corners(die)
        # Exposure: sampled then locked, auto exposure off
        self.assertFalse(self.imager.auto_exposure)
        self.assertEqual(plugin.exposure_lock, self.imager.exposure)
        self.assertTrue(any("off by" in l for l in self.logs), self.logs)

    def test_real_die(self):
        """
        WLCSP fixture: bumps and circuit grid must not stop the edge walk early
        """
        self.session.xy3p.clear()
        die = RealDie(ll=(20.0, 30.0), wh=(800, 750), mm_per_px=self.mm_per_px)
        self.imager.die = die
        self.imager.auto_exposure = False
        self.imager.exposure = 1000
        start = die.start(0.26, 0.86)
        self.session.motion_thread.move_absolute(
            {
                "x": float(start[0]),
                "y": float(start[1])
            }, block=True)
        plugin = self.run_script({
            "after": "Set corners only",
            "exposure": "Keep current",
            "save_debug": "Yes",
        })
        self.assertTrue(plugin.succeeded(),
                        "%s\n%s" % (plugin.error, "\n".join(self.logs)))
        self.check_corners(die, tol=0.1)
        self.assertAlmostEqual(plugin.summary["width"], die.die_wh[0], delta=0.1)
        files = os.listdir(plugin.debug_dir)
        for fn in ("start.jpg", "view_01.jpg", "corners.json", "log.txt"):
            self.assertIn(fn, files)

    def check_metered(self, level, auto):
        """
        Highlights at level of full scale at the start: ends with auto
        exposure off and them at METER_TARGET
        """
        self.session.xy3p.clear()
        die = self.setup_die(ll=(20.0, 30.0), width=1.2, height=1.0)
        start = self.session.motion_thread.get_pos_cache()
        self.imager.exposure = self.imager.ideal_exposure(start)
        self.imager.response = level / highlight_level(
            Image.fromarray(die.render((start["x"], start["y"]))))
        self.imager.auto_exposure = auto
        try:
            plugin = self.run_script({"after": "Set corners only"})
            im = self.imager.get().image
        finally:
            self.imager.response = None
        self.assertTrue(plugin.succeeded(), "\n".join(self.logs))
        self.assertFalse(self.imager.auto_exposure)
        self.assertEqual(plugin.exposure_lock, self.imager.exposure)
        self.assertAlmostEqual(highlight_level(im), METER_TARGET, delta=0.08)

    def test_exposure_dark(self):
        self.check_metered(0.1, False)

    def test_exposure_clipped_auto(self):
        self.check_metered(1.5, True)

    def test_choose_exposure(self):
        self.assertEqual(choose_exposure([102, 114, 120, 130, 111]), 102)
        # Glint
        self.assertEqual(choose_exposure([10, 100, 110, 120, 130]), 55)

    def test_exposure_restored(self):
        """Failed run: auto exposure back on"""
        self.setup_die(ll=(20.0, 30.0))
        self.imager.die = SyntheticDie(ll=(50.0, 50.0),
                                       wh=(800, 750),
                                       mm_per_px=self.mm_per_px)
        self.imager.auto_exposure = True
        plugin = self.run_script()
        self.assertFalse(plugin.succeeded())
        self.assertTrue(self.imager.auto_exposure)

    def test_corner_focus_seeded(self):
        """
        Tilted die and an autofocus with limited range: each corner autofocus
        must start from the Z of the nearest edge walk autofocus
        """
        self.session.xy3p.clear()
        die = self.setup_die(ll=(20.0, 30.0), width=2.0, height=1.5)
        start = self.session.motion_thread.get_pos_cache()

        def focus_z(x, y):
            return start["z"] + 0.1 * (y - 30.0)

        def patch(plugin):
            def autofocus():
                pos = plugin.position()
                z = focus_z(pos["x"], pos["y"])
                # Can't find focus further than this
                if abs(pos["z"] - z) < 0.06:
                    plugin.move_absolute({"z": z})

            plugin.autofocus = autofocus

        plugin = self.run_script(
            {
                "after": "Set corners only",
                "exposure": "Keep current",
                "autofocus_start": "Yes",
                "autofocus_corners": "Yes",
                "refocus_views": 1,
            },
            patch=patch)
        self.assertTrue(plugin.succeeded(), "\n".join(self.logs))
        self.check_corners(die)
        got = self.session.xy3p.get_corners()
        for name in ("ll", "lr", "ul"):
            self.assertAlmostEqual(got[name]["z"],
                                   focus_z(got[name]["x"], got[name]["y"]),
                                   delta=0.002,
                                   msg=name)

    def test_scan_geometry(self):
        """
        Die setup records view centers, the planner expands them by half a
        view: the scan area is the die plus the border, adjusted once
        Same view size, scale and objective on both sides
        """
        from uscope.imagep.die_finder import scan_corners
        from uscope.planner import xy3p
        self.session.xy3p.clear()
        die = self.setup_die(ll=(20.0, 30.0),
                             width=1.6,
                             height=1.2,
                             rotation=1.5)
        plugin = self.run_script({"after": "Set corners only"})
        self.assertTrue(plugin.succeeded(), "\n".join(self.logs))
        self.check_corners(die)
        objective = self.session.objective_config()
        self.assertEqual(plugin.objective, objective["name"])
        self.assertEqual(plugin.corners, dict(self.session.xy3p.get_corners()))

        # Script view (from the captured image) == planner view (config)
        im = self.imager.get().image
        x_view, y_view = xy3p.view_wh(self.session.usc, objective["x_view"])
        self.assertAlmostEqual(x_view, self.x_view)
        self.assertAlmostEqual(y_view, self.x_view * im.height / im.width)

        pconfig = self.session.xy3p.make_hconfig()["pconfig"]
        self.assertEqual(pconfig["imager"]["x_view"], objective["x_view"])
        self.assertEqual(pconfig["app"]["objective"]["name"],
                         plugin.objective)
        vw, vh = die.view_wh()
        expected = scan_corners(die.corners(), (0.2 * vw, 0.2 * vh))
        got = pconfig["points-xy3p"]["corners"]
        tol = 0.03 * self.x_view
        for name in ("ll", "lr", "ul"):
            p = np.array((got[name]["x"], got[name]["y"]))
            err = np.linalg.norm(p - expected[name])
            self.assertLess(err, tol, f"{name}: {p} vs {expected[name]}")
        plan = self.session.xy3p.plan()
        self.assertAlmostEqual(plan["width"],
                               np.linalg.norm(expected["lr"] -
                                              expected["ll"]),
                               delta=tol + x_view)
        self.assertGreaterEqual(plan["cols"], 2)
        self.assertGreaterEqual(plan["rows"], 2)

    def test_bad_start_view(self):
        """
        No substrate in view: refuse before walking
        """
        self.session.xy3p.clear()
        die = self.setup_die(ll=(20.0, 30.0), width=2.0, height=1.5)
        center = die.ll + (1.0, 0.75)
        self.session.motion_thread.move_absolute(
            {
                "x": float(center[0]),
                "y": float(center[1])
            }, block=True)
        plugin = self.run_script()
        self.assertFalse(plugin.succeeded())
        self.assertIn("lower left corner", plugin.error)
        self.assertEqual(plugin.views, 0)

    def test_no_die(self):
        self.session.xy3p.clear()
        self.setup_die(ll=(20.0, 30.0))
        self.imager.die = SyntheticDie(ll=(50.0, 50.0),
                                       wh=(800, 750),
                                       mm_per_px=self.mm_per_px)
        start = self.session.motion_thread.get_pos_cache()
        plugin = self.run_script()
        self.assertFalse(plugin.succeeded())
        self.assertEqual(dict(self.session.xy3p.get_corners()), {})
        pos = self.session.motion_thread.get_pos_cache()
        self.assertAlmostEqual(pos["x"], start["x"], places=3)
        self.assertAlmostEqual(pos["y"], start["y"], places=3)

    def test_start_scan_declined(self):
        """
        Non-interactive host answers the prompt with the safe choice (No)
        """
        self.session.xy3p.clear()
        die = self.setup_die(ll=(20.0, 30.0), width=1.2, height=1.0)
        plugin = self.run_script({"exposure": "Keep current"})
        self.assertTrue(plugin.succeeded(), "\n".join(self.logs))
        self.check_corners(die)
        self.assertTrue(any("PROMPT Start scan?" in l for l in self.logs))
        self.assertFalse(any("Starting scan" in l for l in self.logs))

    def test_auto_batch(self):
        from uscope.imagep.summary import find_quick_pano_input, write_quick_pano
        from uscope.planner.planner_util import microscope_to_planner_config

        die = self.setup_die(ll=(20.0, 30.0), width=1.2, height=1.0)
        start = dict(self.session.motion_thread.get_pos_cache())
        radius = self.x_view * 4
        yy, xx = np.mgrid[:750, :800]
        xx = (xx - 400) * self.mm_per_px
        yy = (375 - yy) * self.mm_per_px

        def render(pos):
            x, y = pos
            if x < 40:
                return die.render(pos)
            mask = ((x - 60 + xx)**2 + (y - 30 + yy)**2 < radius**2)
            mask &= y - 30 + yy > -.93 * radius
            return np.repeat((mask * 140 + 20).astype(np.uint8)[:, :, None],
                             3, axis=2)

        self.imager.die = unittest.mock.Mock(render=render)

        def job(kind, start, values):
            pc = microscope_to_planner_config(self.session.microscope,
                                               objective=self.objective)
            pc["app"] = dict(app="argus", objective=self.objective)
            return dict(pconfig=pc,
                        out_dir_config=dict(dt_prefix=True, user_basename=kind),
                        auto_setup=dict(kind=kind, start=start, values=values,
                                        objective=self.session.get_active_objective()))

        jobs = [
            job("die", start, dict(autofocus_start="No", autofocus_corners="No",
                                   refocus_views=0, search=SEARCH_WALK,
                                   exposure="Keep current")),
            job("wafer", dict(start, x=60-radius, y=30), dict(flat="Bottom")),
        ]
        jobs = json.loads(json.dumps(jobs))
        results = []
        for h in jobs:
            h["callback_done"] = lambda result: results.append(result)
        runner = self.session.scan_runner
        runner.run(jobs)
        runner.join(timeout=90)
        self.assertEqual([r["result"] for r in results], ["ok", "ok"],
                         [r.get("reason") for r in results])
        with open(os.path.join(jobs[1]["out_dir"], "uscan.json")) as f:
            meta = json.load(f)
        wafer = meta["pconfig"]["points-xy3p"]["wafer"]
        self.assertAlmostEqual(wafer["radius"], radius, delta=.06 * self.x_view)
        self.assertIn("bottom", wafer)
        tiles = find_quick_pano_input(jobs[1]["out_dir"])
        self.assertLess(len(tiles["crs"]), tiles["rows"] * tiles["cols"])
        self.assertEqual(len(tiles["crs"]), meta["points-xy3p"]["points_to_generate"])
        write_quick_pano(tiles, max_pixels=100000)

    def test_start_scan(self):
        self.session.xy3p.clear()
        die = self.setup_die(ll=(20.0, 30.0), width=1.2, height=1.0)
        self.host.assume_yes = True
        basename = "die_" + os.path.basename(self.tmp)
        plugin = self.run_script({
            "exposure": "Keep current",
            "name": basename,
            "save_debug": "Yes",
        })
        self.assertTrue(plugin.succeeded(), "\n".join(self.logs))
        self.check_corners(die)
        scan_dirs = [
            d for d in os.listdir(self.session.scan_dir())
            if d.endswith(basename)
        ]
        self.assertEqual(len(scan_dirs), 1)
        out_dir = os.path.join(self.session.scan_dir(), scan_dirs[0])
        images = [fn for fn in os.listdir(out_dir) if fn.endswith(".jpg")]
        self.assertGreater(len(images), 4)
        with open(os.path.join(out_dir, "uscan.log")) as f:
            log = f.read()
        # Debug images moved into the scan, the log goes on there
        debug_dir = os.path.join(out_dir, "die_setup")
        self.assertEqual(plugin.debug_dir, debug_dir)
        for fn in ("start.jpg", "corners.json"):
            self.assertIn(fn, os.listdir(debug_dir))
        with open(os.path.join(debug_dir, "log.txt")) as f:
            debug_log = f.read()
        self.assertIn("debug images moved to " + debug_dir, debug_log)
        self.assertIn("Scan result: ok", debug_log)
        self.assertFalse(
            os.path.exists(
                os.path.join(self.session.usc.bc.get_data_dir(),
                             "die_setup")))
        # Focus stacking on by default
        self.assertIn("XY3P", log)
        with open(os.path.join(out_dir, "uscan.json")) as f:
            uscan = json.load(f)
        self.assertGreater(
            uscan["pconfig"]["app"]["objective"]["um_per_pixel"], 0)
        self.assertEqual(uscan["pconfig"]["imager"]["lock_exposure"],
                         plugin.exposure_lock)

    def test_start_scan_locks(self):
        """
        Auto exposure turned back on after Find die: the scan turns it off
        and puts the chosen exposure back
        """
        self.session.xy3p.clear()
        self.setup_die(ll=(20.0, 30.0), width=1.2, height=1.0)
        self.host.assume_yes = True
        basename = "die_" + os.path.basename(self.tmp)
        plugin = self.run_script({"name": basename, "stacking": "None"},
                                 patch=self.ae_on_before_scan)
        self.assertTrue(plugin.succeeded(), "\n".join(self.logs))
        self.assertEqual(self.exposures_scanned, {plugin.exposure_lock})

    def ae_on_before_scan(self, plugin):
        run_planner_hconfig = plugin.run_planner_hconfig
        self.exposures_scanned = set()
        imager = self.imager
        get = imager.get

        def capture(**kwargs):
            self.exposures_scanned.add(imager.exposure)
            self.assertFalse(imager.auto_exposure)
            return get(**kwargs)

        def run(hconfig):
            imager.auto_exposure = True
            imager.get = capture
            try:
                return run_planner_hconfig(hconfig)
            finally:
                del imager.get

        plugin.run_planner_hconfig = run


class FakeSweeper:
    """
    pushbroom.Sweeper pasting the test's die rendered at mosaic resolution
    at the commanded positions (the mock stage doesn't move in real time)
    Frames every 1 / 8 view, each passed to on_frame
    bottom_blobs: SyntheticDie blobs in the bottom row only (ex: a die end
        that looks like substrate there)
    """
    die = None
    rows = []
    bottom_blobs = ()

    def __init__(self, session, args, log=None):
        self.args = args

    def run(self, se, on_row, on_frame=None):
        args = self.args
        rows = args["rows"]
        FakeSweeper.rows = rows
        mm = args["mm_per_pix"]
        fov_w = args["x_view"]
        vw, vh = self.die.view_wh()
        fov_h = fov_w * vh / vw
        die = SyntheticDie(wh=(int(round(fov_w / mm)), int(round(fov_h / mm))),
                           mm_per_px=mm,
                           seed=len(rows))
        die.ll, die.u, die.v = self.die.ll, self.die.u, self.die.v
        i = 0
        while i < len(rows):
            row = rows[i]
            fov = fov_w if row_axis(row) == "x" else fov_h
            a, b = row["start"], row["end"]
            n = max(1, int(np.ceil(abs(b - a) / (fov / 8)))) + 1
            pastes = []
            die.blobs = self.bottom_blobs if row["kind"] == "bottom" else ()
            for j, along in enumerate(np.linspace(a, b, n)):
                pos = row_pos(row, float(along))
                small = die.render((pos["x"], pos["y"]))
                pastes.append((small, pos["x"], pos["y"]))
                if on_frame and on_frame(i, row, small,
                                         float(along)) and j > 0:
                    row["end"] = float(along)
                    row["halted"] = True
                    break
            if on_row({
                    "i": i,
                    "n": len(rows),
                    "row": row,
                    "pastes": pastes,
                    "log": "fake row",
            }) is False:
                break
            i += 1


class TestDieSetupMosaic(unittest.TestCase):
    """
    Mosaic edge search with FakeSweeper. Walking the edges is a failure
    """
    setUpClass = classmethod(TestDieSetup.setUpClass.__func__)
    tearDownClass = classmethod(TestDieSetup.tearDownClass.__func__)
    setUp = TestDieSetup.setUp
    setup_die = TestDieSetup.setup_die
    run_script = TestDieSetup.run_script
    expected_xy3p = TestDieSetup.expected_xy3p
    check_corners = TestDieSetup.check_corners

    def run_mosaic(self, die, overrides={}):
        FakeSweeper.die = die

        def patch(plugin):
            def walk_edge(*args, **kwargs):
                raise AssertionError("walked the edge")

            plugin.find_die_mosaic.__func__.__globals__[
                "walk_edge"] = walk_edge

        input_ = {"after": "Set corners only", "search": SEARCH_MOSAIC}
        input_.update(overrides)
        with unittest.mock.patch.object(pushbroom, "Sweeper", FakeSweeper):
            plugin = self.run_script(input_, patch=patch)
        self.assertTrue(plugin.succeeded(),
                        "%s\n%s" % (plugin.result_message, "\n".join(
                            self.logs)))
        return plugin

    def tearDown(self):
        FakeSweeper.bottom_blobs = ()

    def test_mosaic(self):
        self.session.xy3p.clear()
        die = self.setup_die(ll=(20.0, 30.0),
                             width=4.0,
                             height=5.0,
                             rotation=1.5,
                             skew=0.5)
        plugin = self.run_mosaic(die, {
            "exposure": "Keep current",
            "save_debug": "Yes",
        })
        self.check_corners(die)
        rows = FakeSweeper.rows
        self.assertEqual([row["kind"] for row in rows],
                         ["bottom", "left", "top"])
        # Bottom / left stopped about a view past the die
        c = die.corners()
        vw, vh = die.view_wh()
        self.assertTrue(rows[0]["halted"])
        self.assertGreater(rows[0]["end"], c["lr"][0] + 0.5 * vw)
        self.assertLess(rows[0]["end"], c["lr"][0] + 2 * vw)
        self.assertTrue(rows[1]["halted"])
        self.assertGreater(rows[1]["end"], c["ul"][1] + 0.5 * vh)
        self.assertLess(rows[1]["end"], c["ul"][1] + 2 * vh)
        # Top spans the die
        self.assertGreater(rows[2]["start"],
                           c["lr"][0] + c["ul"][0] - c["ll"][0])
        self.assertLess(rows[2]["end"], c["ul"][0])
        self.assertAlmostEqual(plugin.summary["rotation"], 1.5, delta=0.2)
        # Rough corners were in view: no searching
        self.assertFalse(any("not in view" in l for l in self.logs), self.logs)
        files = os.listdir(plugin.debug_dir)
        for fn in ("mosaic.png", "mosaic.json", "mosaic_bottom_mask.png",
                   "mosaic_left_mask.png", "mosaic_top_mask.png"):
            self.assertIn(fn, files)

    def test_mosaic_small(self):
        """
        Die about a view tall: top edge in the bottom row
        """
        self.session.xy3p.clear()
        die = self.setup_die(ll=(20.0, 30.0), width=2.0, height=1.0)
        self.run_mosaic(die, {"exposure": "Keep current"})
        self.check_corners(die)

    def test_mosaic_end_missed(self):
        """
        The bottom row's die end looks like substrate (ex: die texture
        change): the mosaic's lr is 1.5 views short. Found from still views
        nearby, no edge walk
        """
        self.session.xy3p.clear()
        die = self.setup_die(ll=(20.0, 30.0),
                             width=4.0,
                             height=3.0,
                             rotation=-0.8)
        vw, vh = die.view_wh()
        lr = die.corners()["lr"]
        r = 3.0
        FakeSweeper.bottom_blobs = (((lr[0] - 1.5 * vw + r, lr[1]), r), )
        plugin = self.run_mosaic(die, {"exposure": "Keep current"})
        self.check_corners(die)
        self.assertTrue(any("lr corner not in view" in l for l in self.logs),
                        self.logs)
        # From ll the walk would take 4 / 0.6 views or more
        self.assertLess(plugin.views, 12, self.logs)

    def test_mosaic_fallback(self):
        """
        Mosaic shows no die: no estimates, walk the edges
        """
        self.session.xy3p.clear()
        die = self.setup_die(ll=(20.0, 30.0), width=2.0, height=1.5)
        FakeSweeper.die = SyntheticDie(ll=(100.0, 100.0))
        with unittest.mock.patch.object(pushbroom, "Sweeper", FakeSweeper):
            plugin = self.run_script({
                "after": "Set corners only",
                "exposure": "Keep current",
                "search": SEARCH_MOSAIC,
            })
        self.assertTrue(plugin.succeeded(), "\n".join(self.logs))
        self.assertTrue(
            any("no lr corner estimate from the mosaic, walking the edge" in l
                for l in self.logs), self.logs)
        self.assertTrue(
            any("no ul corner estimate from the mosaic, walking the edge" in l
                for l in self.logs),
            self.logs)
        self.check_corners(die)


class TestMosaicPlan(unittest.TestCase):
    """Contour mosaic path: pure parts"""
    VIEW = (1.0, 0.5)

    def test_runout(self):
        r = Runout(+1, past=1.0, step=0.25)
        self.assertTrue(r.due(0.0))
        self.assertFalse(r.update(0.0, (0.0, 0.5)))
        self.assertFalse(r.due(0.1))
        self.assertTrue(r.due(0.25))
        self.assertFalse(r.update(2.0, (1.5, 2.5)))
        # Die ended at 2.5: past it by more than a view
        self.assertFalse(r.update(3.4, None))
        self.assertTrue(r.update(3.6, None))
        self.assertEqual(r.end, 2.5)
        # Die further on (ex: debris) extends it
        r = Runout(+1, past=1.0, step=0.25)
        r.update(0.0, (0.0, 0.5))
        self.assertFalse(r.update(1.6, (1.2, 1.7)))
        self.assertEqual(r.end, 1.7)
        # Never saw die: keep going
        r = Runout(-1, past=1.0, step=0.25)
        self.assertFalse(r.update(-5.0, None))
        self.assertFalse(r.update(-3.0, (-3.5, -2.5)))
        self.assertTrue(r.update(-4.6, None))

    def test_rows(self):
        ll = (10.0, 20.0)
        row = bottom_row(ll, self.VIEW, 30.0, {})
        self.assertEqual(row["axis"], "x")
        # A quarter view inside the bottom edge
        self.assertEqual((row["y"], row["start"]), (20.125, 10.0))
        self.assertEqual(row["end"], 41.0)
        # Clamped to the soft limits
        row = bottom_row(ll, self.VIEW, 30.0, {"maxs": {"x": 25.0}})
        self.assertEqual(row["end"], 25.0)
        row = left_row(ll, (0.0, 1.0), 12.0, self.VIEW, 30.0, {})
        self.assertEqual(row["axis"], "y")
        # A quarter view inside the left edge
        self.assertEqual((row["x"], row["start"], row["end"]),
                         (10.25, 20.0, 50.5))
        # Rotated: from the left edge halfway up a square die
        ydir = np.array(
            (-math.sin(math.radians(1)), math.cos(math.radians(1))))
        row = left_row(ll, ydir, 12.0, self.VIEW, 30.0, {})
        self.assertAlmostEqual(row["x"],
                               10.25 - 6.0 * math.tan(math.radians(1)))

    def test_top_row(self):
        # 12 x 14 rotated 1 degree
        a = math.radians(1)
        u = np.array((math.cos(a), math.sin(a)))
        v = np.array((-math.sin(a), math.cos(a)))
        ll = np.array((10.0, 20.0))
        lr = ll + 12.0 * u
        ul = ll + 14.0 * v
        ur = lr + ul - ll
        row = top_row(ll, lr, ul, self.VIEW, {})
        self.assertEqual(row["axis"], "x")
        # -X, half a view past each top corner
        self.assertAlmostEqual(row["start"], ur[0] + 0.5)
        self.assertAlmostEqual(row["end"], ul[0] - 0.5)
        # Inside the top edge halfway across, less than a quarter view: the
        # edge rises 0.1 mm to ur
        drift = (ur[1] - ul[1]) / 2
        inset = (ul[1] + ur[1]) / 2 - row["y"]
        self.assertAlmostEqual(inset, edge_inset(0.5, drift))
        self.assertLess(inset, 0.125)
        # Edge in the frame at both ends, MOSAIC_EDGE_MARGIN from its side
        self.assertAlmostEqual(ur[1] - row["y"], 0.25 - 0.15 * 0.5)
        self.assertLess(row["y"] - 0.25, ul[1])

    def test_edge_inset(self):
        self.assertEqual(edge_inset(1.0, 0.0), 0.25)
        self.assertAlmostEqual(edge_inset(1.0, 0.2), 0.15)
        # Rotated too much to stay inside: on the edge
        self.assertEqual(edge_inset(1.0, 0.5), 0.0)


class TestDieSetupCore(unittest.TestCase):
    """
    uscope.die_setup.DieSetup: what both front ends (Argus, web) share
    Script run_test() mocked
    """
    @classmethod
    def setUpClass(cls):
        cls.session = HeadlessSession(microscope_name="mock-grbl",
                                      argus_state=False)

    @classmethod
    def tearDownClass(cls):
        cls.session.shutdown()

    def setUp(self):
        from uscope.die_setup import DieSetup
        self.busy = None
        self.die_setup = DieSetup(self.session, busy=lambda: self.busy)
        self.plugin = self.die_setup.runner.plugin
        self.release = threading.Event()
        self.entered = threading.Event()

        def run_test():
            self.entered.set()
            while not self.release.wait(0.05):
                self.plugin.check_running()
            self.plugin.log("Die: found")
            self.plugin.log("  detail")
            self.plugin.planner_set_xy3p_corners({
                "ll": {"x": 1.0, "y": 1.0},
                "ul": {"x": 1.0, "y": 3.0},
                "lr": {"x": 3.0, "y": 1.0},
            })

        self.plugin.run_test = run_test

    def tearDown(self):
        self.release.set()
        self.assertTrue(self.die_setup.close())

    def wait_idle(self):
        self.assertTrue(self.die_setup.finished.wait(30))
        self.plugin.join(5)
        return self.die_setup.status()

    def test_inputs(self):
        from uscope.script.die_setup import SCAN_KEYS
        keys = [i["key"] for i in self.die_setup.inputs()]
        self.assertIn("border", keys)
        for key in SCAN_KEYS:
            self.assertNotIn(key, keys)
        with self.assertRaises(ValueError):
            self.die_setup.make_input({"after": "Scan"})
        self.assertEqual(self.die_setup.make_input({"border": "0.5"})["border"],
                         0.5)

    def test_run(self):
        self.die_setup.start({"save_debug": "No"})
        self.assertTrue(self.entered.wait(10))
        self.assertEqual(self.die_setup.status()["state"], "running")
        self.assertIsNotNone(self.die_setup.operations.busy_reason())
        self.assertFalse(
            self.die_setup.corners_ready(self.session.get_active_objective()))
        self.release.set()
        status = self.wait_idle()
        self.assertEqual(status["state"], "idle")
        self.assertIsNone(self.die_setup.operations.busy_reason())
        last = status["last"]
        self.assertEqual(last["result"], "ok")
        self.assertEqual(last["corners"]["ul"], {"x": 1.0, "y": 3.0})
        self.assertEqual(last["objective"],
                         self.session.get_active_objective())
        self.assertTrue(
            self.die_setup.corners_ready(self.session.get_active_objective()))
        self.assertFalse(self.die_setup.corners_ready("other objective"))
        # Details (indented) aren't milestones but are in the log file
        self.assertFalse(status["milestone"][0].isspace())
        with open(self.die_setup.log_fd.name) as f:
            log = f.read()
        self.assertIn("Die: found\n", log)
        self.assertIn("  detail\n", log)

    def test_no_debug(self):
        """Debug images are off by default"""
        self.assertEqual(self.die_setup.make_input({})["save_debug"], "No")

    def scan(self, name):
        """XY3P scan of the session's corners, returns its directory"""
        done = threading.Event()
        self.session.xy3p.go(user_basename=name,
                             callback_done=lambda result: done.set())
        self.assertTrue(done.wait(60))
        scan_dir = self.session.scan_dir()
        found = [d for d in os.listdir(scan_dir) if d.endswith("_" + name)]
        self.assertEqual(len(found), 1)
        return os.path.join(scan_dir, found[0])

    def test_debug_moved(self):
        """
        Find die alone: debug images stay in a temp dir until a scan of its
        corners, not another one, takes them
        """
        run_test = self.plugin.run_test

        def run_debug():
            self.plugin.start_debug()
            run_test()

        self.plugin.run_test = run_debug
        self.release.set()
        self.die_setup.start({"save_debug": "Yes"})
        last = self.wait_idle()["last"]
        self.assertEqual(last["result"], "ok")
        tmp = last["debug_dir"]
        self.addCleanup(shutil.rmtree, os.path.dirname(tmp), True)
        self.assertEqual(os.listdir(tmp), ["log.txt"])
        data_dir = os.path.realpath(self.session.usc.bc.get_data_dir())
        self.assertFalse(os.path.realpath(tmp).startswith(data_dir))

        corners = self.session.xy3p.get_corners()
        self.session.xy3p.set_corner("lr", dict(corners["lr"], x=2.0))
        out_dir = self.scan("othercorners")
        self.assertFalse(os.path.exists(os.path.join(out_dir, "die_setup")))
        self.assertTrue(os.path.exists(tmp))

        self.session.xy3p.set_corners(corners)
        out_dir = self.scan("found")
        debug_dir = os.path.join(out_dir, "die_setup")
        self.assertEqual(self.die_setup.status()["last"]["debug_dir"],
                         debug_dir)
        self.assertEqual(os.listdir(debug_dir), ["log.txt"])
        self.assertFalse(os.path.exists(os.path.dirname(tmp)))

        # Once
        out_dir = self.scan("again")
        self.assertFalse(os.path.exists(os.path.join(out_dir, "die_setup")))
        self.assertTrue(os.path.exists(debug_dir))

    def test_busy(self):
        self.busy = "Taking a snapshot"
        with self.assertRaisesRegex(OperationBusy, "snapshot"):
            self.die_setup.start({})
        self.assertFalse(self.die_setup.is_running())
        self.assertIsNone(self.die_setup.operations.busy_reason())
        with self.die_setup.operations.reserve("scan", "Scan is running"):
            with self.assertRaises(OperationBusy):
                self.die_setup.start({})

    def test_stop(self):
        self.die_setup.start({"save_debug": "No"})
        self.assertTrue(self.entered.wait(10))
        self.die_setup.stop()
        last = self.wait_idle()["last"]
        self.assertEqual(last["result"], "failed")
        self.assertEqual(last["error"], "Aborted")
        self.assertIsNone(last["corners"])
        self.assertIsNone(last["objective"])
        self.assertFalse(
            self.die_setup.corners_ready(self.session.get_active_objective()))

    def test_close(self):
        self.die_setup.start({"save_debug": "No"})
        self.assertTrue(self.entered.wait(10))
        # Stops the run, then refuses new ones
        self.assertTrue(self.die_setup.close())
        self.assertFalse(self.die_setup.is_running())
        self.assertFalse(self.plugin.is_alive())
        self.assertEqual(self.die_setup.status()["last"]["error"], "Aborted")
        with self.assertRaises(OperationBusy):
            self.die_setup.start({})


class TestResultFreshness(unittest.TestCase):
    def last(self, t=1000.0, result="ok", objective="5x"):
        return {
            "result": result,
            "error": None,
            "summary": {
                "width": 10.0,
                "height": 8.0
            },
            "corners": {
                "ll": {
                    "x": 1.0,
                    "y": 2.0,
                    "z": 0.1
                },
                "ul": {
                    "x": 1.0,
                    "y": 10.0
                },
                "lr": {
                    "x": 11.0,
                    "y": 2.0
                },
            },
            "objective": objective,
            "t": t,
        }

    def xy3p(self, **moved):
        ret = {"ll": (1.0, 2.0), "ul": (1.0, 10.0), "lr": (11.0, 2.0)}
        ret.update(moved)
        return ret

    def level(self, last, now, objective="5x", corners=None, running=False):
        from uscope.die_setup import result_freshness
        return result_freshness(last, objective, corners, now, running)[0]

    def test_age(self):
        from uscope.die_setup import AGE_BAD, AGE_WARN
        last = self.last()
        self.assertEqual(self.level(last, 1000.0 + 60), "ok")
        self.assertEqual(self.level(last, 1000.0 + AGE_WARN), "warn")
        self.assertEqual(self.level(last, 1000.0 + AGE_BAD - 1), "warn")
        self.assertEqual(self.level(last, 1000.0 + AGE_BAD), "bad")

    def test_not_plausible(self):
        self.assertEqual(self.level(None, 0.0), "none")
        self.assertEqual(self.level(self.last(), 1001.0, running=True),
                         "running")
        self.assertEqual(self.level(self.last(result="failed"), 1001.0),
                         "bad")
        self.assertEqual(self.level(self.last(), 1001.0, objective="10x"),
                         "bad")

    def test_exposure_lock(self):
        from uscope.die_setup import exposure_lock
        last = self.last()
        last["exposure"] = 173
        self.assertEqual(exposure_lock(last, "5x", self.xy3p()),
                         173)
        self.assertIsNone(
            exposure_lock(last, "5x", self.xy3p(lr=(11.1, 2.0))))
        self.assertIsNone(exposure_lock(last, "10x", self.xy3p()))
        self.assertIsNone(exposure_lock(None, "5x", None))

    def test_corners(self):
        last = self.last()
        # Display rounding
        self.assertEqual(
            self.level(last, 1001.0, corners=self.xy3p(lr=(11.0004, 2.0))),
            "ok")
        self.assertEqual(
            self.level(last, 1001.0, corners=self.xy3p(lr=(11.1, 2.0))),
            "bad")
        # Unset corner
        self.assertEqual(
            self.level(last, 1001.0, corners={"ll": (1.0, 2.0)}), "bad")


if __name__ == "__main__":
    unittest.main()
