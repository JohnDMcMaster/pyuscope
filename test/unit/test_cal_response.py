#!/usr/bin/env -S uv run
"""
Camera response: LUT solve, linear flat field correction, store, exposure
sweep and analysis, HY-800B controls
No camera: frames come from a synthetic camera with a pedestal, a compressing
shoulder and a hard ceiling
"""

import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace

_TMP = tempfile.mkdtemp(prefix="pyuscope-cal-response-")
os.environ["PYUSCOPE_DATA_DIR"] = _TMP
os.environ["PYUSCOPE_MICROSCOPE"] = "mock-grbl"

import cv2
# Before uscope.microscope: with an empty HOME this builds the font cache, which
# crashes with gstreamer loaded
import matplotlib.font_manager  # noqa: F401
import numpy as np

from uscope.cal.analysis.illumination import IlluminationTables, gain_map
from uscope.cal.analysis.linearity import (CameraResponse, bin_frame,
                                           consistency, fit_lut_response,
                                           invert_response, lut_summary,
                                           response_controls_differ)
from uscope.cal.base import Result
from uscope.cal.calibrations.exposure_linearity import ExposureLinearityCal
from uscope.cal.calibrations.flat_field import FlatFieldCal
from uscope.cal.context import CalContext
from uscope.cal.dataset import Dataset
from uscope.cal.session import CalSession
from uscope.cal.store import CalEntry, CalStore
from uscope.imager.properties import ImagerProperties, normalize_property
from uscope.imager.plugins.gst_v4l2src_hy800b.properties import (
    LOCKED_DISP_PROPERTIES, V4L2HY800BProperties, groups_gst)


def tearDownModule():
    shutil.rmtree(_TMP, ignore_errors=True)


class Camera:
    """
    v = pedestal + (top - pedestal) * x^n / (x^n + 1), x = scene * exposure / knee
    then a hard clamp, 8 bit
    Vignetted, textured scene with different channel offsets
    """
    PEDESTAL = np.array([3.0, 5.0, 9.0])
    TOP = np.array([300.0, 290.0, 295.0])
    CEILING = np.array([246.0, 238.0, 245.0])
    N = np.array([1.05, 1.1, 1.15])
    KNEE = np.array([400.0, 420.0, 440.0])
    MIN_EXPOSURE = 12.0

    def __init__(self, w=320, h=240, seed=0, noise=0.4, gain_jitter=0.0):
        self.rng = np.random.RandomState(seed)
        self.noise = noise
        self.gain_jitter = gain_jitter
        yy, xx = np.mgrid[:h, :w]
        r2 = ((xx - w / 2) / (w / 2))**2 + ((yy - h / 2) / (h / 2))**2
        tex = cv2.GaussianBlur(self.rng.randn(h, w).astype(np.float32), (0, 0),
                               3)
        self.scene = ((1 - 0.2 * r2) * (1 + 0.03 * tex / tex.std()))[..., None]

    def expected(self, exposure, scene=None):
        scene = self.scene if scene is None else scene
        t = max(exposure, self.MIN_EXPOSURE)
        x = np.maximum(scene * t / self.KNEE, 1e-9)**self.N
        return self.PEDESTAL + (self.TOP - self.PEDESTAL) * x / (x + 1)

    def inverse(self, v):
        """Exposure * scene (arbitrary units) of a value"""
        y = np.clip((v - self.PEDESTAL) / (self.TOP - self.PEDESTAL), 1e-6,
                    1 - 1e-6)
        return (y / (1 - y))**(1 / self.N) * self.KNEE

    def frame(self, exposure):
        scene = self.scene
        if self.gain_jitter:
            scene = scene * (1 + self.rng.randn() * self.gain_jitter)
        v = self.expected(exposure, scene)
        v = v + self.rng.randn(*v.shape) * self.noise
        v = np.minimum(v, self.CEILING)
        return np.clip(np.rint(v), 0, 255).astype(np.uint8)

    def sweep(self, lo=8, hi=4000, step=1.25):
        out = []
        e = float(lo)
        while e <= hi:
            if not out or int(round(e)) != out[-1]:
                out.append(int(round(e)))
            e *= step
        return out

    def sweep_frames(self, exposures, repeats=2):
        return [
            bin_frame(np.mean([self.frame(e) for _ in range(repeats)], axis=0))
            for e in exposures
        ]


def spread(arr, ok=None):
    arr = np.asarray(arr, dtype=np.float32)
    ret = []
    for c in range(arr.shape[2]):
        v = arr[:, :, c] if ok is None else arr[:, :, c][ok[:, :, c]]
        lo, hi = np.percentile(v, (5, 95))
        ret.append(hi / lo)
    return max(ret)


class _SolvedCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.camera = Camera()
        cls.exposures = cls.camera.sweep()
        cls.frames = cls.camera.sweep_frames(cls.exposures)
        cls.response, cls.info = fit_lut_response(cls.exposures, cls.frames)


class TestSolve(_SolvedCase):
    def test_recovers_curve(self):
        v = np.arange(30, 225)
        for c in range(3):
            truth = self.camera.inverse(np.full(
                (len(v), 3), v[:, None]))[:, c]
            ratio = self.response.lut[v, c] / truth
            self.assertLess(ratio.max() / ratio.min(), 1.06, c)

    def test_floor_ceiling(self):
        np.testing.assert_allclose(self.response.ceiling,
                                   self.camera.CEILING,
                                   atol=1.5)
        self.assertTrue(self.response.meta["floor_reached"])
        self.assertTrue(all(self.response.meta["ceiling_reached"]))
        # 8, 10 and 12 are all the minimum exposure
        self.assertEqual(self.info["n_floor"], 3)

    def test_black_level_from_toe(self):
        """Near the pedestal, not at the floor which is an image at min exposure"""
        black = np.array(self.response.meta["black_level"])
        self.assertTrue(
            np.all(black < self.response.floor), (black, self.response.floor))
        np.testing.assert_allclose(black, self.camera.PEDESTAL, atol=4.0)

    def test_monotonic(self):
        self.assertTrue(np.all(np.diff(self.response.lut, axis=0) >= 0))
        self.assertEqual(self.response.lut[0].tolist()[1], 0.0)
        for c in range(3):
            top = int(np.ceil(self.response.ceiling[c]))
            self.assertTrue(np.all(self.response.lut[top:, c] == self.response.
                                   lut[top, c]))

    def test_exposure_check(self):
        err = np.array(self.info["exposure_error"])
        i = self.exposures.index(93)
        j = self.exposures.index(1084)
        self.assertLess(np.abs(err[i:j]).max(), 0.02)

    def test_consistency(self):
        _reference, rows = consistency(self.response, self.exposures,
                                       self.frames)
        self.assertTrue(rows)
        far = min(rows, key=lambda r: abs(r["exposure"] - 116))
        self.assertLess(max(far["linear"]), max(far["raw"]))
        self.assertLess(max(far["linear"]), 1.05)
        for r in rows:
            for level in r["level"]:
                self.assertAlmostEqual(level, 1.0, delta=0.05)

    def test_never_saturates(self):
        """Sweep cut short: nothing to call a ceiling, still a usable curve"""
        keep = [e for e in self.exposures if e <= 400]
        response, _info = fit_lut_response(keep, self.frames[:len(keep)])
        self.assertFalse(any(response.meta["ceiling_reached"]))
        self.assertTrue(np.all(np.diff(response.lut, axis=0) >= 0))


class TestMono(_SolvedCase):
    def test_one_channel(self):
        """Gray / mosaic data: 2D frames, one curve"""
        frames = [f[:, :, 1:2] for f in self.frames]
        response, _info = fit_lut_response(self.exposures, frames)
        self.assertEqual(response.channels, 1)
        reference, rows = consistency(response, self.exposures, frames)
        self.assertTrue(rows)
        self.assertGreater(reference, 0)
        gray = self.camera.frame(150)[:, :, 1]
        tables = IlluminationTables(gain=np.ones(gray.shape),
                                    response=response)
        np.testing.assert_array_equal(tables.apply(gray), gray)
        # One curve on a demosaiced image: every channel uses it
        rgb = self.camera.frame(150)
        rgb_tables = IlluminationTables(gain=np.ones(rgb.shape),
                                        response=response)
        self.assertEqual(rgb_tables.apply(rgb).shape, rgb.shape)


class TestRoundTrip(_SolvedCase):
    def test_linearize_encode(self):
        lo = int(np.ceil(max(self.response.meta["black_level"]))) + 1
        v = np.arange(lo, 230, dtype=np.uint8)
        arr = np.dstack([v.reshape(1, -1)] * 3)
        back = self.response.encode(self.response.linearize(arr))
        np.testing.assert_allclose(back, arr, atol=1e-2)

    def test_encode_stops_at_ceiling(self):
        lin = np.full((1, 1, 3), 1e9, dtype=np.float32)
        np.testing.assert_allclose(
            self.response.encode(lin)[0, 0], self.response.ceiling, atol=1e-3)

    def test_uint8_matches_float(self):
        arr = np.arange(256, dtype=np.uint8).reshape(16, 16)
        arr = np.dstack([arr] * 3)
        np.testing.assert_allclose(self.response.linearize(arr),
                                   self.response.linearize(arr.astype(float)),
                                   rtol=1e-5)

    def test_16_bit(self):
        r16 = self.response.scaled(65535.0)
        arr8 = np.dstack([np.arange(40, 200, dtype=np.uint8).reshape(10, 16)] *
                         3)
        np.testing.assert_allclose(r16.linearize(arr8.astype(np.uint16) * 257),
                                   self.response.linearize(arr8),
                                   rtol=1e-4)
        np.testing.assert_allclose(r16.ceiling / 257.0, self.response.ceiling)


class TestApply(_SolvedCase):
    def _tables(self, flat_exposure):
        flat = np.mean(
            [self.camera.frame(flat_exposure) for _ in range(8)], axis=0)
        return (IlluminationTables(gain=gain_map(flat)),
                IlluminationTables(gain=gain_map(
                    self.response.linearize(flat.astype(np.float32))),
                                   response=self.response))

    def test_flat_corrects_other_exposures(self):
        raw_tables, tables = self._tables(350)
        for e in (90, 120, 700, 1000):
            frame = self.camera.frame(e)
            raw = spread(raw_tables.apply(frame))
            lin = spread(tables.apply(frame))
            self.assertLess(lin, 1.06, e)
            self.assertLess(lin, raw, e)
        # Raw math is only right at the flat's own exposure
        self.assertGreater(spread(raw_tables.apply(self.camera.frame(1000))),
                           1.08)

    def test_identity(self):
        """Unit gain: unchanged except for what's saturated"""
        tables = IlluminationTables(gain=np.ones(self.camera.scene.shape[:2] +
                                                 (3, )),
                                    response=self.response)
        frame = self.camera.frame(150)
        np.testing.assert_array_equal(tables.apply(frame), frame)

    def test_saturated_stay(self):
        gain = np.full(self.camera.scene.shape[:2] + (3, ), 1.5,
                       dtype=np.float32)
        gain[:, :, 0] = 0.5
        tables = IlluminationTables(gain=gain, response=self.response)
        frame = self.camera.frame(4000)
        self.assertTrue(self.response.saturated(frame).all())
        out = tables.apply(frame)
        for c in range(3):
            self.assertEqual(out[:, :, c].min(),
                             np.rint(self.response.ceiling[c]))
            self.assertEqual(out[:, :, c].max(),
                             np.rint(self.response.ceiling[c]))

    def test_gain_cant_pass_ceiling(self):
        gain = np.full(self.camera.scene.shape[:2] + (3, ), 100.0,
                       dtype=np.float32)
        tables = IlluminationTables(gain=gain, response=self.response)
        out = tables.apply(self.camera.frame(500))
        self.assertTrue(np.all(out <= np.rint(self.response.ceiling)))

    def test_dark_linearized(self):
        """Dark is stored raw, subtracted linear: a dark pixel goes to black"""
        shape = self.camera.scene.shape[:2] + (3, )
        dark = np.full(shape, 30.0, dtype=np.float32)
        tables = IlluminationTables(gain=np.ones(shape),
                                    dark=dark,
                                    response=self.response)
        black = np.array(self.response.meta["black_level"])
        out = tables.apply(np.full(shape, 30, dtype=np.uint8))
        np.testing.assert_allclose(out[0, 0], black, atol=1.0)
        # Not value - dark: 150 - dark is more than 120 in the camera's tone
        out = tables.apply(np.full(shape, 150, dtype=np.uint8))
        self.assertTrue(np.all(out[0, 0] > 130))
        self.assertTrue(np.all(out[0, 0] < 150))

    def test_mask_inpaints(self):
        shape = (20, 20, 3)
        mask = np.zeros(shape[:2], dtype=bool)
        mask[10, 10] = True
        tables = IlluminationTables(gain=np.ones(shape),
                                    mask=mask,
                                    response=self.response)
        frame = np.full(shape, 100, dtype=np.uint8)
        frame[10, 10] = 250
        self.assertEqual(tables.apply(frame)[10, 10, 0], 100)

    def test_geometry_keeps_response(self):
        shape = (20, 30, 3)
        tables = IlluminationTables(gain=np.ones(shape),
                                    response=self.response)
        crop = {"top": 1, "bottom": 2, "left": 3, "right": 4}
        self.assertIs(tables.cropped(crop).response, self.response)
        self.assertIs(tables.resized((15, 10)).response, self.response)
        self.assertIs(tables.for_image(shape, 255.0), tables)
        native = tables.for_image(shape, 65535.0)
        self.assertEqual(native.response.full_scale, 65535.0)
        out = native.apply(np.full(shape, 100 * 257, dtype=np.uint16))
        self.assertAlmostEqual(float(out[0, 0, 0]) / 257, 100, delta=0.5)
        # RGB response can't do a mosaic
        self.assertIsNone(
            IlluminationTables(gain=np.ones(shape[:2]),
                               response=self.response).for_image(
                                   shape[:2], 255.0))

    def test_not_linear_same_as_before(self):
        """No response: exactly (image - dark) * gain"""
        rng = np.random.RandomState(1)
        shape = (16, 16, 3)
        gain = rng.uniform(0.5, 2.0, shape).astype(np.float32)
        dark = rng.uniform(0, 10, shape).astype(np.float32)
        frame = rng.randint(0, 256, shape).astype(np.uint8)
        tables = IlluminationTables(gain=gain, dark=dark)
        want = np.clip(
            np.rint((frame.astype(np.float32) - dark) * gain), 0,
            255).astype(np.uint8)
        np.testing.assert_array_equal(tables.apply(frame), want)
        frame16 = (frame.astype(np.uint16) * 257)
        want16 = np.clip(
            np.rint((frame16.astype(np.float32) - dark) * gain), 0,
            65535).astype(np.uint16)
        np.testing.assert_array_equal(tables.apply(frame16), want16)


class TestStorage(_SolvedCase):
    def test_response_round_trip(self):
        fn = os.path.join(tempfile.mkdtemp(dir=_TMP), "r.npz")
        self.response.meta["measured_at"] = "then"
        self.response.save(fn)
        r = CameraResponse.load(fn)
        np.testing.assert_array_equal(r.lut, self.response.lut)
        np.testing.assert_array_equal(r.ceiling, self.response.ceiling)
        np.testing.assert_array_equal(r.floor, self.response.floor)
        self.assertEqual(r.identity(), "then")

    def test_tables_round_trip(self):
        fn = os.path.join(tempfile.mkdtemp(dir=_TMP), "t.npz")
        shape = (8, 8, 3)
        gain = np.full(shape, 1.25, dtype=np.float32)
        tables = IlluminationTables(gain=gain,
                                    meta={"linear": True},
                                    response=self.response)
        tables.save(fn)
        back = IlluminationTables.load(fn)
        self.assertTrue(back.meta["linear"])
        frame = np.full(shape, 90, dtype=np.uint8)
        np.testing.assert_array_equal(back.apply(frame), tables.apply(frame))

    def test_old_tables_no_response(self):
        fn = os.path.join(tempfile.mkdtemp(dir=_TMP), "t.npz")
        np.savez_compressed(fn, gain=np.ones((4, 4, 3), dtype=np.float32))
        self.assertIsNone(IlluminationTables.load(fn).response)


class TestInvert(_SolvedCase):
    def test_lut(self):
        model = lut_summary(self.response)
        self.assertEqual(model["model"], "lut")
        # Summary curve is close enough to land near the target
        at = 200
        now = np.median(self.camera.frame(at)) / 255.0
        target = np.median(self.camera.frame(400)) / 255.0
        t = invert_response(target,
                            model,
                            exposure_now=at,
                            average_now=now)
        self.assertAlmostEqual(t, 400, delta=30)
        # Saturated: comes down, doesn't blow up
        t = invert_response(0.4, model, exposure_now=4000, average_now=0.98)
        self.assertLess(t, 4000)
        self.assertGreater(t, 1)

    def test_power_still_works(self):
        model = {"model": "power", "a": 0.01, "gamma": 0.5, "black_level": 0.1}
        t = invert_response(0.5, model, exposure_now=100, average_now=0.3)
        self.assertAlmostEqual(t, 100 * (0.4 / 0.2)**2, places=3)


class _Sweep:
    """Fake plugin over a Camera: exposure and auto exposure are recorded"""
    def __init__(self, camera, exposure=300, rng=(1, 5000), hw_ae=False):
        self.camera = camera
        self.exposure = exposure
        self.ae = False
        self.props = {"Gamma": 100, "Gain": 0, "Exposure": exposure}
        if hw_ae:
            self.props["Auto Exposure"] = True
        self.prop_log = []
        self.rng = rng
        self.set_log = []
        self.frames = 0
        props = SimpleNamespace(
            get_exposure_disp_property=lambda: "Exposure",
            get_property_config=lambda _n: {
                "min": self.rng[0],
                "max": self.rng[1]
            })
        self.session = SimpleNamespace(imager_properties=props,
                                       microscope=None)
        self.saw_ae = []

    def log(self, _s):
        pass

    def check_running(self):
        pass

    def sleep(self, _t):
        pass

    def wait_imaging_ok(self):
        pass

    def image(self):
        return None

    def image_captured(self, mode=None, **_kwargs):
        self.frames += 1
        self.saw_ae.append(self.ae or self.props.get("Auto Exposure", False))
        frame = self.camera.frame(self.exposure)

        def save(fn):
            cv2.imwrite(fn, frame[:, :, ::-1])

        return SimpleNamespace(data=frame,
                               image=None,
                               bit_depth=None,
                               bayer_pattern=None,
                               save=save)

    def imager(self):
        return SimpleNamespace(set_exposure=self._set_exposure)

    def _set_exposure(self, value):
        self.exposure = value
        self.set_log.append(value)

    def imager_get_exposure(self):
        return self.exposure

    def imager_get_auto_exposure(self):
        return self.ae

    def imager_set_auto_exposure(self, value):
        self.ae = value

    def imager_get_disp_properties(self):
        return dict(self.props)

    def imager_set_disp_property(self, name, value):
        self.prop_log.append((name, value))
        self.props[name] = value


def _ctx(plugin):
    return CalContext(plugin=plugin,
                      microscope=SimpleNamespace(cal_store=None),
                      log=lambda s: None)


def _dataset(root, name="exposure_linearity"):
    return Dataset.create(root,
                          name,
                          meta={
                              "imager": {
                                  "width": 320,
                                  "height": 240,
                                  "pixel_format": "RGB",
                              }
                          })


class TestCollect(unittest.TestCase):
    def test_adaptive(self):
        plugin = _Sweep(Camera())
        ds = _dataset(tempfile.mkdtemp(dir=_TMP))
        cal = ExposureLinearityCal()
        cal.collect(_ctx(plugin), ds)
        exposures = ds.manifest["params"]["exposures"]
        self.assertEqual(exposures, sorted(set(exposures)))
        # Found both ends without going all the way to the range limits
        self.assertLess(exposures[0], Camera.MIN_EXPOSURE)
        self.assertGreater(exposures[0], 1)
        self.assertLess(exposures[-1], 5000)
        means = {
            r["exposure"]: r["mean"]
            for r in ds.manifest["captures"]
        }
        self.assertGreater(means[exposures[-1]][1], 236)
        # Discarded + repeats in the manifest
        self.assertEqual(len(ds.captures()), 2 * len(exposures))
        self.assertEqual(plugin.exposure, 300)
        self.assertEqual(ds.manifest["disp_properties"]["Gamma"], 100)
        ratios = np.diff(np.log(exposures[3:]))
        self.assertLess(ratios.max(), np.log(1.3))

    def test_restores_ae(self):
        plugin = _Sweep(Camera(), hw_ae=True)
        plugin.ae = True
        ds = _dataset(tempfile.mkdtemp(dir=_TMP))
        ExposureLinearityCal().collect(_ctx(plugin), ds)
        self.assertFalse(any(plugin.saw_ae))
        self.assertTrue(plugin.ae)
        self.assertTrue(plugin.props["Auto Exposure"])

    def test_restores_on_stop(self):
        plugin = _Sweep(Camera(), hw_ae=True)
        calls = []

        def stop(mode=None, **_kwargs):
            calls.append(mode)
            raise KeyboardInterrupt()

        plugin.image_captured = stop
        with self.assertRaises(KeyboardInterrupt):
            ExposureLinearityCal().collect(
                _ctx(plugin), _dataset(tempfile.mkdtemp(dir=_TMP)))
        self.assertEqual(plugin.exposure, 300)
        self.assertTrue(plugin.props["Auto Exposure"])

    def test_range_limit(self):
        """Max exposure before saturating, min before the floor"""
        plugin = _Sweep(Camera(), exposure=200, rng=(100, 400))
        ds = _dataset(tempfile.mkdtemp(dir=_TMP))
        ExposureLinearityCal().collect(_ctx(plugin), ds)
        exposures = ds.manifest["params"]["exposures"]
        self.assertEqual((exposures[0], exposures[-1]), (100, 400))


def _record(ds, camera, exposures=None, repeats=2):
    exposures = exposures or camera.sweep()
    for e in exposures:
        for r in range(repeats):
            fn = "e%06d_r%02u.tif" % (e, r)
            cv2.imwrite(ds.capture_path(fn), camera.frame(e)[:, :, ::-1])
            ds.manifest["captures"].append({
                "fn": "images/%s" % fn,
                "exposure": e,
                "repeat": r
            })
    ds.manifest["disp_properties"] = {"Gamma": 100, "Gain": 0}
    ds.save_manifest()


class TestAnalyze(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(dir=_TMP)
        cls.ds = _dataset(cls.root)
        _record(cls.ds, Camera())
        cls.result = ExposureLinearityCal().analyze(cls.ds)

    def test_pass(self):
        self.assertTrue(self.result.ok, self.result.message)
        self.assertLess(self.result.values["consistency"],
                        self.result.values["consistency_raw"])
        self.assertTrue(os.path.exists(os.path.join(self.ds.path,
                                                    "linearity.png")))
        self.assertTrue(os.path.exists(os.path.join(self.ds.path,
                                                    "response.npz")))
        # Goes to processed.json
        import json
        json.dumps(self.result.values)
        json.dumps(self.result.stats)

    def test_entry(self):
        entry = self.result.entries[0]
        self.assertEqual(entry.key, "imager.response")
        self.assertEqual(entry.scope, {"pixel_format": "RGB"})
        self.assertEqual(entry.value["model"], "lut")
        self.assertEqual(entry.extra["disp_properties"]["Gamma"], 100)
        self.assertEqual(entry.extra["gain"], 0)
        self.assertEqual(self.result.extra["response"].identity(),
                         entry.measured_at)

    def test_apply_store(self):
        store = CalStore(
            os.path.join(tempfile.mkdtemp(dir=_TMP), "calibration.j5"))
        applied = ExposureLinearityCal().apply(self.result,
                                               store,
                                               source="here")
        entry = applied[0]
        path = store.illumination_abspath(entry)
        self.assertTrue(path.endswith(".npz"))
        self.assertIn("illumination", path)
        np.testing.assert_array_equal(
            CameraResponse.load(path).lut, self.result.extra["response"].lut)
        store.load()
        again = store.get("imager.response", {"pixel_format": "RGB"})
        self.assertEqual(again.value["model"], "lut")
        self.assertEqual(again.measured_at, entry.measured_at)
        self.assertEqual(again.extra["disp_properties"]["Gain"], 0)

    def test_tables(self):
        tables = ExposureLinearityCal().result_tables(self.result.values,
                                                      self.result.stats, {})
        self.assertEqual(tables[0][1], ["R", "G", "B"])
        self.assertEqual(ExposureLinearityCal().result_tables({}, {}, {}), [])

    def test_moved_scene_fails(self):
        """Illumination drifting: not a response. No way to apply it"""
        ds = _dataset(tempfile.mkdtemp(dir=_TMP))
        _record(ds, Camera(gain_jitter=0.3))
        result = ExposureLinearityCal().analyze(ds)
        self.assertFalse(result.ok, result.message)
        self.assertFalse(result.applicable())

    def test_too_few(self):
        ds = _dataset(tempfile.mkdtemp(dir=_TMP))
        _record(ds, Camera(), exposures=[100, 200, 400])
        result = ExposureLinearityCal().analyze(ds)
        self.assertFalse(result.ok)
        self.assertFalse(result.entries)

    def test_session_wont_apply_failed(self):
        root = tempfile.mkdtemp(dir=_TMP)
        store = CalStore(os.path.join(root, "calibration.j5"))
        session = CalSession.__new__(CalSession)
        session.path = root
        session.results = {
            "exposure_linearity":
            Result("exposure_linearity",
                   ok=False,
                   entries=[CalEntry(key="imager.response", value={})])
        }
        self.assertEqual(session.apply_one("exposure_linearity", store=store),
                         [])
        self.assertIsNone(store.get("imager.response"))

    def test_applicable_modes(self):
        good = Result("x", entries=[CalEntry(key="k", value=1)])
        bad = Result("x", ok=False, entries=[CalEntry(key="k", value=1)])
        self.assertTrue(good.applicable())
        self.assertFalse(bad.applicable())
        self.assertFalse(Result("x").applicable())
        combined = Result("x", ok=False, extra={"mode_results": [bad, good]})
        self.assertTrue(combined.applicable())


def _flat_dataset(root, camera, exposure=350, n=4, response_file=None,
                  props=None):
    ds = Dataset.create(root,
                        "flat_field",
                        meta={
                            "imager": {
                                "width": 320,
                                "height": 240,
                                "pixel_format": "RGB",
                            },
                            "objective": {
                                "name": "5X"
                            },
                            "response_file": response_file,
                            "disp_properties": props or {
                                "Gamma": 100,
                                "Gain": 0
                            },
                        })
    for i in range(n):
        fn = "f%03u.tif" % i
        cv2.imwrite(ds.capture_path(fn), camera.frame(exposure)[:, :, ::-1])
        ds.manifest["captures"].append({"fn": "images/%s" % fn})
    ds.save_manifest()
    return ds


class TestFlatField(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.camera = Camera()
        cls.root = tempfile.mkdtemp(dir=_TMP)
        ds = _dataset(cls.root)
        _record(ds, cls.camera)
        cls.result = ExposureLinearityCal().analyze(ds)
        ds.write_processed({"ok": cls.result.ok})
        cls.response = cls.result.extra["response"]
        cls.response_fn = os.path.join(ds.path, "response.npz")

    def _check_linear(self, result):
        tables = result.extra["tables"]
        self.assertTrue(result.ok, result.message)
        self.assertIsNotNone(tables.response)
        self.assertTrue(tables.meta["linear"])
        self.assertEqual(tables.meta["response_measured_at"],
                         self.response.identity())
        self.assertTrue(result.entries[0].extra["linear"])
        self.assertTrue(tables.meta["response_file"].endswith("response.npz"))
        for e in (80, 900):
            self.assertLess(spread(tables.apply(self.camera.frame(e))), 1.07)

    def test_from_store(self):
        ds = _flat_dataset(tempfile.mkdtemp(dir=_TMP),
                           self.camera,
                           response_file=self.response_fn)
        self._check_linear(FlatFieldCal().analyze(ds))

    def test_from_session(self):
        ds = _flat_dataset(self.root, self.camera)
        self._check_linear(FlatFieldCal().analyze(ds))

    def test_failed_session_response_ignored(self):
        root = tempfile.mkdtemp(dir=_TMP)
        sibling = _dataset(root)
        shutil.copy(self.response_fn, os.path.join(sibling.path,
                                                   "response.npz"))
        sibling.write_processed({"ok": False})
        ds = _flat_dataset(root, self.camera)
        result = FlatFieldCal().analyze(ds)
        self.assertIsNone(result.extra["tables"].response)

    def test_no_response(self):
        ds = _flat_dataset(tempfile.mkdtemp(dir=_TMP), self.camera)
        result = FlatFieldCal().analyze(ds)
        tables = result.extra["tables"]
        self.assertIsNone(tables.response)
        self.assertNotIn("linear", tables.meta)

    def test_other_camera_settings(self):
        logs = []
        ds = _flat_dataset(tempfile.mkdtemp(dir=_TMP),
                           self.camera,
                           response_file=self.response_fn,
                           props={
                               "Gamma": 200,
                               "Gain": 0
                           })
        result = FlatFieldCal().analyze(ds, log=logs.append)
        self.assertIsNone(result.extra["tables"].response)
        self.assertTrue(any("Gamma" in s for s in logs), logs)
        self.assertEqual(response_controls_differ({"Gamma": 1}, {"Gain": 2}),
                         [])

    def test_apply_keeps_response(self):
        """Through the store, merging a dark measured afterwards"""
        store = CalStore(
            os.path.join(tempfile.mkdtemp(dir=_TMP), "calibration.j5"))
        ds = _flat_dataset(tempfile.mkdtemp(dir=_TMP),
                           self.camera,
                           response_file=self.response_fn)
        result = FlatFieldCal().analyze(ds)
        shape = result.extra["tables"].gain.shape
        dark_fn = os.path.join(store.dir, "dark.npz")
        IlluminationTables(gain=np.ones(shape),
                           dark=np.full(shape, 4.0)).save(dark_fn)
        store.set(CalEntry(key="imager.dark",
                           value={},
                           scope={
                               "wh": [320, 240],
                               "pixel_format": "RGB"
                           },
                           file="dark.npz"))
        entry = FlatFieldCal().apply(result, store)[0]
        tables = IlluminationTables.load(store.illumination_abspath(entry))
        self.assertIsNotNone(tables.dark)
        np.testing.assert_array_equal(tables.response.lut, self.response.lut)
        self.assertLess(spread(tables.apply(self.camera.frame(900))), 1.07)


class TestResponseWarning(unittest.TestCase):
    def _plugin(self, active):
        from uscope.imagep.plugins import CorrectFF1Plugin
        plugin = CorrectFF1Plugin.__new__(CorrectFF1Plugin)
        plugin.tmp_dir = None
        plugin.logs = []
        plugin.log = plugin.logs.append
        plugin._response_warned = None
        plugin.usc = SimpleNamespace(imager=SimpleNamespace(
            response_entry=lambda: active))
        return plugin

    def test_warnings(self):
        linear = IlluminationTables(gain=np.ones((2, 2)),
                                    meta={
                                        "linear": True,
                                        "response_measured_at": "a"
                                    })
        plugin = self._plugin(SimpleNamespace(measured_at="a"))
        plugin._check_response(linear)
        self.assertEqual(plugin.logs, [])
        # Once per combination
        for active in (SimpleNamespace(measured_at="b"), None):
            plugin = self._plugin(active)
            plugin._check_response(linear)
            plugin._check_response(linear)
            self.assertEqual(len(plugin.logs), 1)
        # Old tables: as before
        plugin = self._plugin(SimpleNamespace(measured_at="b"))
        plugin._check_response(IlluminationTables(gain=np.ones((2, 2))))
        self.assertEqual(plugin.logs, [])


class TestGuiApply(unittest.TestCase):
    """Apply results isn't offered for, and doesn't store, a failed run"""
    def _page(self, result):
        from unittest import mock
        page = mock.MagicMock()
        page.tab.running_page = None
        page.option_cbs = {}
        page.run_pbs = []
        page.unapplied = True
        page.value_panels = {}
        page.plugin.cal_session.results = {"exposure_linearity": result}
        return page

    def _entries(self):
        return [CalEntry(key="imager.response", value={})]

    def test_button(self):
        from uscope.gui.calibration import CalRunWidget
        page = self._page(Result("exposure_linearity",
                                 ok=False,
                                 entries=self._entries()))
        CalRunWidget.update_buttons(page)
        page.apply_pb.setEnabled.assert_called_with(False)
        page = self._page(Result("exposure_linearity",
                                 entries=self._entries()))
        CalRunWidget.update_buttons(page)
        page.apply_pb.setEnabled.assert_called_with(True)

    def test_apply_skips_failed(self):
        from uscope.gui.calibration import CalRunWidget
        page = self._page(Result("exposure_linearity",
                                 ok=False,
                                 entries=self._entries()))
        CalRunWidget._apply(page)
        page.plugin.cal_session.apply_one.assert_not_called()


# As reported by the driver on the lip-vm2 camera
DRIVER_CONTROLS = {
    "Brightness": 0,
    "Contrast": 32,
    "Saturation": 64,
    "Hue": 7,
    "White Balance, Automatic": 1,
    "Gamma": 100,
    "Gain": 0,
    "Power Line Frequency": 2,
    "White Balance Temperature": 4600,
    "Sharpness": 3,
    "Backlight Compensation": 1,
    "Auto Exposure": 3,
    "Exposure Time, Absolute": 100,
    "Exposure, Dynamic Framerate": 1,
}


class _RW:
    def __init__(self, controls):
        self.controls = dict(controls)
        self.writes = []

    def ctrl_get(self, name):
        return self.controls[name]

    def ctrl_set(self, name, val):
        self.writes.append((name, val))
        self.controls[name] = val


def _hy800b(controls=DRIVER_CONTROLS, saved=None):
    microscope = SimpleNamespace(
        imager=None,
        log=lambda s: None,
        usc=SimpleNamespace(imager=SimpleNamespace(
            cal_load=lambda load_data_dir=True: saved or {})))
    session = SimpleNamespace(microscope=microscope)
    props = V4L2HY800BProperties(session)
    props.control_rw = _RW(controls)
    props.all_controls = set(controls) | set(props.virtual_properties)
    ImagerProperties.setup(props)
    return props


class TestHY800B(unittest.TestCase):
    def test_config_valid(self):
        for _group, entries in groups_gst.items():
            for entry in entries:
                normalize_property(dict(entry))

    def test_driver_names(self):
        props = _hy800b()
        for name in ("Auto White Balance Temperature", "Gamma", "Contrast",
                     "Brightness", "Saturation", "Sharpness",
                     "Backlight Compensation", "Exposure Dynamic Framerate",
                     "White Balance Temperature"):
            self.assertIn(name, props.disp2prop)
        self.assertEqual(
            props.get_property_config("Auto White Balance Temperature")
            ["prop_name"], "White Balance, Automatic")

    def test_old_spellings(self):
        controls = dict(DRIVER_CONTROLS)
        controls["White Balance Temperature, Auto"] = controls.pop(
            "White Balance, Automatic")
        controls["Exposure, Auto Priority"] = controls.pop(
            "Exposure, Dynamic Framerate")
        controls["Exposure (Absolute)"] = controls.pop(
            "Exposure Time, Absolute")
        props = _hy800b(controls)
        self.assertEqual(
            props.get_property_config("Auto White Balance Temperature")
            ["prop_name"], "White Balance Temperature, Auto")
        self.assertEqual(
            props.get_property_config("Exposure Dynamic Framerate")
            ["prop_name"], "Exposure, Auto Priority")

    def test_missing_optional(self):
        controls = {
            k: v
            for k, v in DRIVER_CONTROLS.items()
            if k in ("Gain", "White Balance Temperature",
                     "Exposure Time, Absolute", "Auto Exposure")
        }
        props = _hy800b(controls)
        self.assertNotIn("Gamma", props.disp2prop)
        # Calibration from a camera that has it
        props.set_disp_properties({"Gamma": 100})
        props.cal_load()

    def test_gain_range(self):
        gain = _hy800b().get_property_config("Gain")
        self.assertEqual((gain["min"], gain["max"], gain["default"]),
                         (0, 100, 0))

    def test_defaults(self):
        props = _hy800b()
        defaults = props.cam_defaults()
        self.assertIs(defaults["Auto White Balance Temperature"], False)
        self.assertEqual(defaults["White Balance Temperature"], 4600)
        self.assertEqual(defaults["Backlight Compensation"], 0)
        self.assertIs(defaults["Exposure Dynamic Framerate"], False)
        self.assertTrue(
            props.get_property_config("White Balance Temperature").get(
                "visible", True))
        self.assertFalse(props.get_property_config("Gamma")["visible"])
        for prop in props.disp2prop.values():
            if prop["type"] == "int" and not prop.get("virtual"):
                self.assertGreaterEqual(prop["default"], prop["min"], prop)
                self.assertLessEqual(prop["default"], prop["max"], prop)

    def test_cal_load_locks(self):
        """A control left on the device doesn't survive startup"""
        controls = dict(DRIVER_CONTROLS, Gamma=500, Contrast=64)
        props = _hy800b(controls)
        props.cal_load()
        rw = props.control_rw.controls
        self.assertEqual(rw["White Balance, Automatic"], 0)
        self.assertEqual(rw["White Balance Temperature"], 4600)
        self.assertEqual(rw["Gamma"], 100)
        self.assertEqual(rw["Contrast"], 32)
        self.assertEqual(rw["Hue"], 0)
        self.assertEqual(rw["Backlight Compensation"], 0)
        self.assertEqual(rw["Exposure, Dynamic Framerate"], 0)
        # Preserve the manual value, but release it from hardware AE.
        self.assertEqual(rw["Auto Exposure"], 1)
        self.assertEqual(rw["Exposure Time, Absolute"], 100)
        self.assertTrue(
            set(LOCKED_DISP_PROPERTIES) <= set(props.disp2prop))

    def test_manual_exposure_after_startup(self):
        for ae, exposure in (("Auto Exposure", "Exposure Time, Absolute"),
                             ("Exposure, Auto", "Exposure (Absolute)")):
            with self.subTest(ae=ae):
                controls = dict(DRIVER_CONTROLS)
                controls[ae] = controls.pop("Auto Exposure")
                controls[exposure] = controls.pop("Exposure Time, Absolute")
                props = _hy800b(controls, saved={"Exposure": 157,
                                                "Auto Exposure": True})
                props.cal_load()
                writes = props.control_rw.writes
                self.assertLess(writes.index((ae, 1)), writes.index((exposure, 157)))
                self.assertEqual(props.control_rw.controls[ae], 1)
                self.assertTrue(props.is_gui_driven("Exposure"))
                props.disp_prop_write("Exposure", 700)
                self.assertEqual(props.control_rw.controls[exposure], 700)

    def test_software_auto_exposure_owns_slider(self):
        from uscope.imager.thread import ImagerControlThreadBase
        props = _hy800b()
        props.session.imager_control_thread = ImagerControlThreadBase(props.microscope)
        props.cal_load()
        props.disp_prop_write("Auto Exposure (SW)", True)
        self.assertFalse(props.is_gui_driven("Exposure"))
        props.disp_prop_write("Auto Exposure", False)
        self.assertFalse(props.is_gui_driven("Exposure"))
        props.disp_prop_write("Auto Exposure (SW)", False)
        self.assertTrue(props.is_gui_driven("Exposure"))

    def test_saved_values_win(self):
        props = _hy800b(saved={"White Balance Temperature": 6500})
        props.cal_load()
        self.assertEqual(props.control_rw.controls["White Balance Temperature"],
                         6500)

    def test_auto_wb_owns_temperature(self):
        props = _hy800b()
        props.set_disp_properties({"Auto White Balance Temperature": True})
        self.assertFalse(props.is_gui_driven("White Balance Temperature"))
        self.assertTrue(props.auto_color_enabled())
        props.set_disp_properties({"Auto White Balance Temperature": False})
        self.assertTrue(props.is_gui_driven("White Balance Temperature"))

    def test_properties_recorded(self):
        """What calibration manifests store"""
        props = _hy800b()
        props.virtual_properties.clear()
        for name in ("auto_exposure_sw", "auto_exposure_sw_target"):
            props.control_rw.controls[name] = 0
        vals = props.get_disp_properties()
        for name in ("Gamma", "Contrast", "Sharpness", "Saturation",
                     "Brightness", "Backlight Compensation",
                     "White Balance Temperature", "Gain",
                     "Auto White Balance Temperature",
                     "Exposure Dynamic Framerate"):
            self.assertIn(name, vals)


if __name__ == "__main__":
    unittest.main()
