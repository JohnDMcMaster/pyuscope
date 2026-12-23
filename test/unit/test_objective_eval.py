#!/usr/bin/env -S uv run
"""
Objective evaluation: analysis on synthetic images, the capture plan, the
run directory, and the capture job against the mock microscope
"""

import os
import shutil
import tempfile
import threading
import unittest

_TMP_ROOT = tempfile.mkdtemp(prefix="pyuscope-objective-eval-")
os.environ["PYUSCOPE_DATA_DIR"] = os.path.join(_TMP_ROOT, "data")
os.environ["PYUSCOPE_MICROSCOPE"] = "mock-grbl"

import cv2
import numpy as np

from uscope.objective_eval import analysis, compare, sequence
from uscope.objective_eval.job import grid_summary, objective_identity
from uscope.objective_eval.run import EvalRun, list_runs, slug


def tearDownModule():
    shutil.rmtree(_TMP_ROOT, ignore_errors=True)


def blur(arr, sigma):
    if sigma <= 0:
        return arr
    return cv2.GaussianBlur(arr, (0, 0), sigma)


def edge_image(w=200, h=200, angle_deg=5.0, sigma=1.0, lo=40, hi=200):
    """Bright region right of a slanted edge through the center"""
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    a = np.tan(np.radians(angle_deg))
    d = xx - (w / 2.0 + a * (yy - h / 2.0))
    im = np.where(d > 0, hi, lo).astype(np.float32)
    return np.clip(blur(im, sigma), 0, 255).astype(np.uint8)


def dots_image(w=400, h=300, cx=200, cy=150, pitch=12, n=8, sigma=0.0):
    """Grid of dark dots on a light background around (cx, cy)"""
    im = np.full((h, w), 200, np.float32)
    for i in range(n):
        for j in range(n):
            x = int(cx + (i - n / 2) * pitch)
            y = int(cy + (j - n / 2) * pitch)
            cv2.circle(im, (x, y), 2, 40, -1)
    return np.clip(blur(im, sigma), 0, 255).astype(np.uint8)


def rgb(gray):
    return np.dstack([gray, gray, gray])


class TestFocus(unittest.TestCase):

    def test_sharper_scores_higher(self):
        sharp = dots_image(sigma=0)
        soft = dots_image(sigma=3)
        self.assertGreater(
            analysis.focus_score(sharp)[1],
            analysis.focus_score(soft)[1])

    def test_normalized_is_exposure_invariant(self):
        im = dots_image(sigma=1).astype(np.float32)
        _raw1, norm1 = analysis.focus_score(im)
        _raw2, norm2 = analysis.focus_score(im * 0.5)
        self.assertAlmostEqual(norm1, norm2, delta=norm1 * 0.01)

    def test_flat(self):
        self.assertEqual(analysis.focus_score(np.full((50, 50), 7, np.uint8)),
                         (0.0, 0.0))

    def test_channel_scores(self):
        im = rgb(dots_image(sigma=1))
        im[:, :, 2] = blur(im[:, :, 2].astype(np.float32), 3).astype(np.uint8)
        s = analysis.channel_focus_scores(im)
        self.assertEqual(set(s), {"r", "g", "b"})
        self.assertGreater(s["g"], s["b"])

    def test_focus_curve(self):
        zs = np.arange(-30, 31, 5.0)
        scores = np.exp(-((zs - 4.0)**2) / (2 * 8.0**2))
        c = analysis.focus_curve(zs, scores)
        self.assertAlmostEqual(c["best_z"], 4.0, delta=1.0)
        # FWHM of a gaussian: 2.355 sigma
        self.assertAlmostEqual(c["width"], 2.355 * 8.0, delta=2.0)
        self.assertFalse(c["clipped"])

    def test_focus_curve_clipped(self):
        zs = [0, 1, 2, 3]
        c = analysis.focus_curve(zs, [1, 2, 3, 4])
        self.assertTrue(c["clipped"])
        self.assertIsNone(c["width"])
        self.assertEqual(analysis.focus_curve([], [])["best_z"], None)


class TestFeature(unittest.TestCase):

    def test_locate(self):
        im = dots_image(w=600, h=400, cx=450, cy=100)
        px, py, contrast = analysis.locate_feature(im)
        self.assertAlmostEqual(px, 450, delta=20)
        self.assertAlmostEqual(py, 100, delta=20)
        self.assertGreater(contrast, analysis.CLEAR_CONTRAST)

    def test_clear(self):
        rng = np.random.RandomState(0)
        flat = (200 + rng.normal(0, 1.0, (300, 400))).astype(np.uint8)
        self.assertTrue(analysis.is_clear(flat))
        self.assertFalse(analysis.is_clear(dots_image()))


class TestColor(unittest.TestCase):

    def test_channel_offsets(self):
        g = dots_image(sigma=1).astype(np.float32)
        m = np.float32([[1, 0, 1.5], [0, 1, -0.5]])
        r = cv2.warpAffine(g,
                           m, (g.shape[1], g.shape[0]),
                           borderMode=cv2.BORDER_REPLICATE)
        im = np.dstack([r, g, g]).astype(np.uint8)
        off = analysis.channel_offsets(im)
        self.assertAlmostEqual(off["r"]["dx"], 1.5, delta=0.3)
        self.assertAlmostEqual(off["r"]["dy"], -0.5, delta=0.3)
        self.assertAlmostEqual(off["b"]["dx"], 0.0, delta=0.2)
        self.assertIsNone(analysis.channel_offsets(g))

    def test_radial_and_tca(self):
        # Shift of (1, 0) at a point right of center is fully radial
        self.assertAlmostEqual(
            analysis.radial_component(1.0, 0.0, 300, 100, 400, 200), 1.0)
        self.assertAlmostEqual(
            analysis.radial_component(0.0, 1.0, 300, 100, 400, 200), 0.0)
        # r_red = 1.01 r_green
        k = analysis.tca_linear([(100, 1.0), (200, 2.0), (50, 0.5)])
        self.assertAlmostEqual(k, 1.01, places=6)
        self.assertEqual(analysis.tca_linear([]), 1.0)


class TestVignetting(unittest.TestCase):

    def test_profile_and_fit(self):
        w, h = 400, 300
        yy, xx = np.mgrid[0:h, 0:w]
        r2 = ((xx - w / 2.0)**2 +
              (yy - h / 2.0)**2) / (w / 2.0)**2 / (1 + (h / float(w))**2)
        k1 = -0.4
        im = (200 * (1 + k1 * r2)).astype(np.float32)
        profile = analysis.radial_profile(im)
        self.assertEqual(len(profile["r"]), 12)
        self.assertGreater(profile["mean"][0], profile["mean"][-1])
        ks = analysis.vignetting_fit(profile["r"], profile["mean"])
        self.assertAlmostEqual(ks[0], k1, delta=0.08)
        rgb_profile = analysis.radial_profile(rgb(im.astype(np.uint8)))
        self.assertIn("r_mean", rgb_profile)
        level = analysis.center_level(rgb(im.astype(np.uint8)))
        self.assertAlmostEqual(level["g"], 200, delta=3)


class TestMTF(unittest.TestCase):

    def test_sharper_edge_higher_mtf50(self):
        sharp = analysis.slanted_edge_mtf(edge_image(sigma=0.7))
        soft = analysis.slanted_edge_mtf(edge_image(sigma=2.5))
        self.assertTrue(sharp["ok"], sharp)
        self.assertTrue(soft["ok"], soft)
        self.assertGreater(sharp["mtf50"], soft["mtf50"])
        self.assertAlmostEqual(abs(sharp["angle_deg"]), 5.0, delta=1.0)
        # Gaussian edge: MTF50 = sqrt(2 ln 2) / (2 pi sigma)
        expect = np.sqrt(2 * np.log(2)) / (2 * np.pi * 2.5)
        self.assertAlmostEqual(soft["mtf50"], expect, delta=expect * 0.25)

    def test_horizontal_edge(self):
        im = edge_image(sigma=1.0).T.copy()
        m = analysis.slanted_edge_mtf(im)
        self.assertTrue(m["ok"], m)

    def test_flat_fails(self):
        m = analysis.slanted_edge_mtf(np.full((40, 40), 100, np.uint8))
        self.assertFalse(m["ok"])

    def test_find_edge_rois(self):
        im = edge_image(w=300, h=300, angle_deg=6.0, sigma=1.0)
        rois = analysis.find_edge_rois(im)
        self.assertTrue(rois)
        for r in rois:
            self.assertGreaterEqual(r["angle"], 1.5)
            # Every ROI straddles the edge
            x, y, w, h = r["roi"]
            sub = im[y:y + h, x:x + w]
            self.assertLess(sub.min(), 100)
            self.assertGreater(sub.max(), 150)
        # No edges in a flat or axis aligned edge image
        self.assertEqual(
            analysis.find_edge_rois(np.full((200, 200), 100, np.uint8)), [])
        self.assertEqual(
            analysis.find_edge_rois(edge_image(angle_deg=0.0, sigma=1.0)), [])
        result = analysis.image_mtf(im)
        self.assertGreater(result["n"], 0)
        self.assertGreater(result["mtf50"], 0.05)


class TestDistortion(unittest.TestCase):

    def test_poly3(self):
        k1 = 0.02
        ru = np.linspace(0.1, 1.0, 8)
        rd = ru * (1 - k1 + k1 * ru**2)
        fit = analysis.distortion_poly3(list(zip(ru, rd)))
        self.assertAlmostEqual(fit["k1"], k1, places=4)
        self.assertAlmostEqual(fit["scale"], 1.0, places=4)
        self.assertEqual(analysis.distortion_poly3([])["k1"], 0.0)

    def test_ruler_pitch(self):
        w, h = 400, 100
        im = np.full((h, w), 200, np.float32)
        pitch = 20
        for i in range(1, 19):
            x = int(i * pitch + 10)
            im[:, x:x + 2] = 30
        im = blur(im, 0.7).astype(np.uint8)
        r = analysis.ruler_pitch(im)
        self.assertEqual(r["axis"], "x")
        self.assertGreaterEqual(r["n"], 10)
        self.assertAlmostEqual(r["pitch_px"], pitch, delta=0.5)
        self.assertAlmostEqual(r["pitch_slope"], 0.0, delta=0.002)
        self.assertEqual(
            analysis.ruler_pitch(np.full((50, 50), 100, np.uint8))["n"], 0)


class TestSequence(unittest.TestCase):

    def test_normalize(self):
        c = sequence.normalize_config({"grid_n": "2", "steps": ["grid"]})
        self.assertEqual(c["grid_n"], 2)
        self.assertEqual(c["steps"], ["grid"])
        self.assertEqual(c["center_n"], sequence.DEFAULT_CONFIG["center_n"])
        with self.assertRaises(ValueError):
            sequence.normalize_config({"z_step_um": 0})
        with self.assertRaises(ValueError):
            sequence.normalize_config({"sweep_crop": 2})

    def test_grid(self):
        g = sequence.grid_positions(3, 0.8)
        self.assertEqual(len(g), 9)
        self.assertEqual(g[0], (0, 0, -0.8, -0.8))
        self.assertEqual(g[4], (1, 1, 0.0, 0.0))
        self.assertEqual(g[8], (2, 2, 0.8, 0.8))
        self.assertEqual(sequence.grid_positions(1, 0.8), [(0, 0, 0.0, 0.0)])
        self.assertEqual(sequence.stage_offset_mm(0.5, -1.0, 2.0, 1.5),
                         (0.5, -0.75))

    def test_z_list(self):
        zs = sequence.z_list(1.0, 10.0, 5.0)
        self.assertEqual(len(zs), 5)
        self.assertAlmostEqual(zs[0], 0.99)
        self.assertAlmostEqual(zs[2], 1.0)
        self.assertEqual(sequence.z_list(1.0, 0.0, 5.0), [1.0])

    def test_crop_and_expected(self):
        self.assertEqual(sequence.expected_feature_px(0.5, -0.5, 400, 200),
                         (300.0, 50.0))
        self.assertEqual(sequence.crop_rect(300, 50, 400, 200, 0.5),
                         (200, 0, 200, 100))
        self.assertEqual(sequence.crop_rect(390, 190, 400, 200, 0.5),
                         (200, 100, 200, 100))
        self.assertEqual(sequence.crop_rect(0, 0, 400, 200, 1.0),
                         (0, 0, 400, 200))

    def test_defaults_from_na(self):
        rng, step = sequence.default_z_sweep(0.14)
        dof = sequence.depth_of_field_um(0.14)
        self.assertAlmostEqual(dof, 28.06, delta=0.1)
        self.assertAlmostEqual(rng, 56, delta=1)
        self.assertAlmostEqual(step, 5.6, delta=0.1)
        self.assertEqual(sequence.default_z_sweep(None),
                         (sequence.DEFAULT_CONFIG["z_range_um"],
                          sequence.DEFAULT_CONFIG["z_step_um"]))

    def test_plan_counts(self):
        counts = sequence.plan_counts({
            "grid_n": 2,
            "z_range_um": 10,
            "z_step_um": 5,
            "center_n": 2,
            "clear_n": 1
        })
        self.assertEqual(counts, {"center": 2, "grid": 4 * 6, "clear": 1})


class TestRun(unittest.TestCase):

    def test_create_load(self):
        root = tempfile.mkdtemp(dir=_TMP_ROOT)
        run = EvalRun.create(root, "Mitutoyo 5x / Apo",
                             {"objective": {
                                 "label": "Mitutoyo 5x / Apo"
                             }})
        self.assertTrue(run.path.endswith("_mitutoyo_5x_apo"))
        rec = run.add_capture("a",
                              array=np.zeros((10, 20, 3), np.uint8),
                              step="center")
        self.assertEqual(rec["fn"], "images/a.png")
        self.assertTrue(os.path.exists(run.abspath(rec)))
        run.add_capture("b", array=np.zeros((10, 20), np.uint16), step="grid")
        run.set_result("x", 1)
        run.finish("ok", seconds=1.5)
        run.log("hello")
        again = EvalRun.load(run.path)
        self.assertEqual(len(again.captures(step="center")), 1)
        self.assertEqual(again.manifest["status"], "ok")
        self.assertEqual(again.manifest["results"]["x"], 1)
        self.assertEqual(again.label(), "Mitutoyo 5x / Apo")
        self.assertEqual(list_runs(root), [run.path])
        arr = analysis.load_image(run.abspath("images/b.png"))
        self.assertEqual(arr.dtype, np.uint16)
        # Second run with the same label and second doesn't collide
        run2 = EvalRun.create(root, "Mitutoyo 5x / Apo")
        self.assertNotEqual(run2.path, run.path)
        self.assertEqual(slug(""), "objective")

    def test_identity_and_summary(self):
        ident = objective_identity({
            "label": "x",
            "na": "0.2"
        }, {
            "name": "5X",
            "na": 0.14,
            "magnification": 5
        })
        self.assertEqual(ident["na"], 0.2)
        self.assertEqual(ident["magnification"], 5.0)
        self.assertEqual(ident["pyuscope"]["name"], "5X")
        s = grid_summary({
            "a": {
                "field": [0, 0],
                "best_dz_um": 1.0
            },
            "b": {
                "field": [0.8, 0.8],
                "best_dz_um": 5.0
            },
            "c": {
                "field": [-0.8, 0.8],
                "best_dz_um": 3.0
            },
            "d": {
                "field": [0.8, 0],
                "best_dz_um": 2.0
            },
        })
        self.assertEqual(s["center_vs_corners_um"], 3.0)
        self.assertEqual(s["spread_um"], 4.0)


class TestJob(unittest.TestCase):
    """The capture job end to end on the mock microscope"""
    session = None

    @classmethod
    def setUpClass(cls):
        from uscope.session import HeadlessSession
        cls.session = HeadlessSession(microscope_name="mock-grbl")

    @classmethod
    def tearDownClass(cls):
        if cls.session:
            cls.session.shutdown()

    def run_job(self, config, **kwargs):
        from uscope.scripting import HeadlessScriptHost
        from uscope.objective_eval.job import ObjectiveEvalJob
        logs = []
        host = HeadlessScriptHost(log_fn=logs.append, assume_yes=True)
        metrics = []
        host.metric = metrics.append
        root = tempfile.mkdtemp(dir=_TMP_ROOT)
        job = ObjectiveEvalJob(self.session,
                               host=host,
                               config=config,
                               objective={
                                   "label": "Mock 5x",
                                   "na": 0.14
                               },
                               positions={
                                   "div_0p01mm": {
                                       "x": 10.0,
                                       "y": 10.0
                                   },
                                   "div_0p1mm": {
                                       "x": 5.0,
                                       "y": 10.0
                                   }
                               },
                               root=root,
                               **kwargs)
        job.start()
        self.assertTrue(host.done_event.wait(120), "job did not finish")
        job.join(timeout=5)
        return job, logs, metrics

    def test_full(self):
        config = {
            "center_n": 2,
            "grid_n": 2,
            "z_range_um": 10.0,
            "z_step_um": 5.0,
            "clear_n": 1,
            "sweep_crop": 0.5,
            # Mock camera image doesn't change with Z: autofocus can't succeed
            "autofocus": False,
        }
        job, logs, metrics = self.run_job(config)
        self.assertTrue(job.succeeded(), (job.result_message, logs))
        run = EvalRun.load(job.eval_run.path)
        m = run.manifest
        self.assertEqual(m["status"], "ok")
        self.assertEqual(m["objective"]["label"], "Mock 5x")
        self.assertEqual(m["objective"]["na"], 0.14)
        self.assertIn("z0", m)
        self.assertEqual(len(run.captures(step="center")), 2)
        self.assertEqual(len(run.captures(step="targets")), 1)
        fixed = [r for r in run.captures(step="grid") if not r.get("sweep")]
        self.assertEqual(len(fixed), 4)
        sweep = run.captures(step="grid", sweep=True)
        self.assertEqual(len(sweep), 4 * 5)
        self.assertEqual(len(run.captures(step="clear")), 1)
        for rec in m["captures"]:
            self.assertTrue(os.path.exists(run.abspath(rec)), rec)
            self.assertIn("pos", rec)
            self.assertIn("focus_score_norm", rec)
        # Sweep frames are crops
        w, _h = m["imager"]["width"], m["imager"]["height"]
        arr = analysis.load_image(run.abspath(sweep[0]))
        self.assertEqual(arr.shape[1], sweep[0]["roi"][2])
        self.assertLess(arr.shape[1], w)
        self.assertEqual(len(m["results"]["grid"]), 4)
        self.assertTrue(any(d.get("type") == "grid" for d in metrics))
        # Stage is back where it started
        pos = self.session.motion_thread.get_pos_cache()
        self.assertAlmostEqual(pos["x"], m["origin"]["x"], delta=0.01)
        # Post processing runs on it
        a = compare.analyze_run(run.path)
        self.assertEqual(a["label"], "Mock 5x")
        self.assertEqual(a["grid"]["n"], 4)
        self.assertIsNotNone(a["clear"])
        self.assertIsNotNone(a["center"])
        rows = compare.compare([a, a])
        text = compare.format_table(rows, ["a", "b"])
        self.assertIn("MTF50", text)
        self.assertIn("x0y0", compare.format_field_table(a))
        # Cached
        self.assertTrue(os.path.exists(os.path.join(run.path,
                                                    "analysis.json")))
        self.assertEqual(compare.analyze_run(run.path)["label"], "Mock 5x")

    def test_autofocus_flat(self):
        # Flat mock image: autofocus refuses rather than picking an endpoint
        job, _logs, _metrics = self.run_job({"center_n": 1})
        self.assertFalse(job.succeeded())
        self.assertIn("flat focus sweep", job.result_message)
        self.assertEqual(
            EvalRun.load(job.eval_run.path).manifest["status"], "failed")

    def test_missing_primary(self):
        job, logs, _metrics = self.run_job({"primary": "fiducial_0p15mm"})
        self.assertFalse(job.succeeded())
        self.assertTrue(any("no saved XY" in l for l in logs), logs)

    def test_stop(self):
        from uscope.scripting import HeadlessScriptHost
        from uscope.objective_eval.job import ObjectiveEvalJob
        host = HeadlessScriptHost(log_fn=lambda s: None, assume_yes=True)
        root = tempfile.mkdtemp(dir=_TMP_ROOT)
        job = ObjectiveEvalJob(
            self.session,
            host=host,
            config={
                "grid_n": 3,
                "z_range_um": 100,
                "z_step_um": 2,
                "autofocus": False,
            },
            objective={"label": "stop"},
            positions={"div_0p01mm": {
                "x": 10.0,
                "y": 10.0
            }},
            root=root)
        job.start()
        # Let it get going, then abort
        for _ in range(200):
            if job.eval_run is not None and len(
                    job.eval_run.manifest["captures"]) >= 3:
                break
            threading.Event().wait(0.05)
        job.shutdown()
        self.assertTrue(host.done_event.wait(60))
        job.join(timeout=5)
        self.assertFalse(job.succeeded())
        self.assertEqual(
            EvalRun.load(job.eval_run.path).manifest["status"], "aborted")


if __name__ == "__main__":
    unittest.main()
