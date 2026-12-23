#!/usr/bin/env -S uv run
"""
Dark / flat field: crop + flip geometry, store scoping and migration, native
depth, exposure hygiene, calibrating every camera resolution
No camera: frames come from a fake plugin
"""

import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace

_TMP = tempfile.mkdtemp(prefix="pyuscope-cal-illumination-")
os.environ["PYUSCOPE_DATA_DIR"] = _TMP
os.environ["PYUSCOPE_MICROSCOPE"] = "mock-grbl"

import numpy as np
from PIL import Image

from uscope import config as uconfig
from uscope.cal import session as session_mod
from uscope.cal.analysis import illumination
from uscope.cal.analysis.illumination import (IlluminationTables, dark_stats,
                                              gain_map, stack_median)
from uscope.cal.base import ALL_RESOLUTIONS
from uscope.cal.calibrations.dark_frame import DarkFrameCal
from uscope.cal.calibrations.flat_field import FlatFieldCal, raw_levels
from uscope.cal.context import CalContext
from uscope.cal.session import CalSession, calibrate_all_resolutions
from uscope.cal.store import CalEntry, CalStore, illumination_filename
from uscope.imagep.plugins import CorrectFF1Plugin
from uscope.imager.crop import transform_tblr, transform_wh
from uscope.microscope import Microscope, MicroscopeStop


def tearDownModule():
    shutil.rmtree(_TMP, ignore_errors=True)


# Same operations gstreamer videoflip does, as array operations
FLIP_ARRAYS = {
    None: lambda a: a,
    "none": lambda a: a,
    "clockwise": lambda a: np.rot90(a, -1),
    "rotate-180": lambda a: np.rot90(a, 2),
    "counterclockwise": lambda a: np.rot90(a, 1),
    "horizontal-flip": lambda a: a[:, ::-1],
    "vertical-flip": lambda a: a[::-1, :],
    "upper-left-diagonal": lambda a: a.T,
    "upper-right-diagonal": lambda a: np.rot90(a, 2).T,
}
SENSOR_CROP = {"top": 3, "bottom": 7, "left": 11, "right": 2}


def apply_crop(a, crop):
    h, w = a.shape[:2]
    return a[crop["top"]:h - crop["bottom"], crop["left"]:w - crop["right"]]


def unique_sensor(w=40, h=30):
    return np.arange(w * h, dtype=np.float32).reshape(h, w)


class TestTransform(unittest.TestCase):
    def test_crop_then_flip_equals_flip_then_transformed_crop(self):
        sensor = unique_sensor()
        for method, flip in FLIP_ARRAYS.items():
            pipeline = flip(apply_crop(sensor, SENSOR_CROP))
            tables = flip(sensor)
            frame_crop = transform_tblr(SENSOR_CROP, method)
            np.testing.assert_array_equal(apply_crop(tables, frame_crop),
                                          pipeline,
                                          err_msg=str(method))

    def test_inverse(self):
        for method in FLIP_ARRAYS:
            frame = transform_tblr(SENSOR_CROP, method)
            self.assertEqual(transform_tblr(frame, method, inverse=True),
                             SENSOR_CROP, method)

    def test_wh(self):
        for method, flip in FLIP_ARRAYS.items():
            h, w = flip(unique_sensor()).shape
            self.assertEqual(transform_wh((40, 30), method), (w, h), method)

    def test_int_and_alias(self):
        self.assertEqual(transform_tblr(SENSOR_CROP, 2),
                         transform_tblr(SENSOR_CROP, "rotate-180"))
        self.assertEqual(transform_tblr(SENSOR_CROP, "hflip"),
                         transform_tblr(SENSOR_CROP, "horizontal-flip"))

    def test_bad_method(self):
        with self.assertRaises(ValueError):
            transform_tblr(SENSOR_CROP, "automatic")


class _GeometryImager:
    """USCImager's geometry API"""
    def __init__(self, wh, crop=None, flip=None, scalar=1.0):
        self.wh = wh
        self.crop = crop
        self.flip = flip
        self.scalar = scalar
        self.tables = None

    def raw_wh(self):
        return self.wh

    def crop_tblr(self):
        return self.crop

    def cropped_wh(self):
        crop = self.crop or {"top": 0, "bottom": 0, "left": 0, "right": 0}
        return (self.wh[0] - crop["left"] - crop["right"],
                self.wh[1] - crop["top"] - crop["bottom"])

    def final_wh(self):
        w, h = self.cropped_wh()
        return int(w * self.scalar), int(h * self.scalar)

    def frames_flip_method(self):
        return self.flip

    def illumination_tables(self):
        return self.tables


def make_plugin(imager, logs=None):
    if uconfig.usc is None:
        Microscope(name="mock-grbl",
                   log=lambda *a, **k: None,
                   hardware=False)
    plugin = CorrectFF1Plugin(log=(logs.append if logs is not None else
                                   lambda s: None))
    plugin.usc = SimpleNamespace(imager=imager)
    return plugin


class TestPluginGeometry(unittest.TestCase):
    def tables_rgb(self, flip):
        # Measured through the flip like every frame
        gain = np.dstack([FLIP_ARRAYS[flip](unique_sensor()) + 1] * 3)
        return IlluminationTables(gain=gain)

    def test_crop_with_flip(self):
        for flip in ("rotate-180", "horizontal-flip", "vertical-flip", None):
            imager = _GeometryImager((40, 30), crop=SENSOR_CROP, flip=flip)
            plugin = make_plugin(imager)
            tables = self.tables_rgb(flip)
            want = FLIP_ARRAYS[flip](apply_crop(unique_sensor(),
                                                SENSOR_CROP)) + 1
            h, w = want.shape
            got = plugin._tables_for(tables, (w, h), (h, w, 3), 255.0)
            np.testing.assert_array_equal(got.gain[:, :, 0], want, str(flip))

    def test_transposing_flip(self):
        flip = "clockwise"
        imager = _GeometryImager((40, 30), crop=SENSOR_CROP, flip=flip)
        plugin = make_plugin(imager)
        want = FLIP_ARRAYS[flip](apply_crop(unique_sensor(), SENSOR_CROP)) + 1
        h, w = want.shape
        got = plugin._tables_for(self.tables_rgb(flip), (w, h), (h, w, 3),
                                 255.0)
        np.testing.assert_array_equal(got.gain[:, :, 0], want)

    def test_already_scaled_image(self):
        # Ex: scan post processing of images saved at final_wh
        imager = _GeometryImager((40, 30), scalar=0.5)
        plugin = make_plugin(imager)
        tables = IlluminationTables(gain=np.full((30, 40, 3), 2.0))
        got = plugin._tables_for(tables, (20, 15), (15, 20, 3), 255.0)
        self.assertEqual(got.size, (20, 15))

    def test_legacy_final_size_tables_upscaled(self):
        imager = _GeometryImager((40, 30), scalar=0.5)
        plugin = make_plugin(imager)
        tables = IlluminationTables(gain=np.full((15, 20, 3), 2.0))
        got = plugin._tables_for(tables, (40, 30), (30, 40, 3), 255.0)
        self.assertEqual(got.size, (40, 30))

    def test_no_match(self):
        imager = _GeometryImager((40, 30))
        plugin = make_plugin(imager)
        tables = IlluminationTables(gain=np.full((10, 10, 3), 2.0))
        self.assertIsNone(
            plugin._tables_for(tables, (40, 30), (30, 40, 3), 255.0))

    def test_tables_follow_active_crop_and_cache(self):
        imager = _GeometryImager((40, 30), crop=SENSOR_CROP, flip="rotate-180")
        plugin = make_plugin(imager)
        tables = self.tables_rgb("rotate-180")
        w, h = imager.cropped_wh()
        first = plugin._tables_for(tables, (w, h), (h, w, 3), 255.0)
        self.assertIs(first,
                      plugin._tables_for(tables, (w, h), (h, w, 3), 255.0))
        imager.crop = dict(SENSOR_CROP, left=4)
        w, h = imager.cropped_wh()
        second = plugin._tables_for(tables, (w, h), (h, w, 3), 255.0)
        self.assertEqual(second.size, (w, h))
        self.assertNotEqual(first.size, second.size)


class _Ethereal:
    def __init__(self, im=None):
        self.im = im
        self.fn = None

    def to_mutable_im(self):
        return self.im

    def get_filename(self):
        return self.fn


class TestPluginRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=_TMP)

    def run_plugin(self, imager, im, capim=None, logs=None):
        plugin = make_plugin(imager, logs=logs)
        out = _Ethereal()
        out.fn = os.path.join(self.tmp, "out.png")
        data_out = {"image": out}
        plugin._run({"image": _Ethereal(im)},
                    data_out,
                    options={"captured_image": capim} if capim else {})
        with Image.open(out.fn) as saved:
            saved.load()
            return data_out["applied"], saved.copy()

    def test_applied_reported(self):
        imager = _GeometryImager((8, 6))
        imager.tables = IlluminationTables(gain=np.full((6, 8, 3), 2.0))
        im = Image.new("RGB", (8, 6), (10, 20, 30))
        applied, out = self.run_plugin(imager, im)
        self.assertTrue(applied)
        self.assertEqual(out.getpixel((0, 0)), (20, 40, 60))

    def test_not_applied_when_size_wrong(self):
        imager = _GeometryImager((8, 6))
        imager.tables = IlluminationTables(gain=np.full((3, 3, 3), 2.0))
        im = Image.new("RGB", (8, 6), (10, 20, 30))
        logs = []
        applied, out = self.run_plugin(imager, im, logs=logs)
        self.assertFalse(applied)
        self.assertEqual(out.getpixel((0, 0)), (10, 20, 30))
        self.assertTrue(any("doesn't match" in s for s in logs))

    def test_not_applied_without_tables(self):
        imager = _GeometryImager((8, 6))
        im = Image.new("RGB", (8, 6), (10, 20, 30))
        applied, _out = self.run_plugin(imager, im)
        self.assertFalse(applied)

    def test_previous_calibration_not_reused(self):
        """Ex: switched to an objective that has no calibration"""
        imager = _GeometryImager((8, 6))
        imager.tables = IlluminationTables(gain=np.full((6, 8, 3), 2.0))
        plugin = make_plugin(imager)
        plugin.tables = imager.tables
        imager.tables = None
        out = _Ethereal()
        out.fn = os.path.join(self.tmp, "out.png")
        data_out = {"image": out}
        plugin._run({"image": _Ethereal(Image.new("RGB", (8, 6)))}, data_out)
        self.assertFalse(data_out["applied"])

    def native_capim(self, data, fmt, bayer=None):
        im = Image.new("RGB", (data.shape[1], data.shape[0]))
        return im, SimpleNamespace(data=data,
                                   pixel_format=fmt,
                                   bayer_pattern=bayer,
                                   exposure=lambda: 100)

    def test_16bit_rgb_data_and_image_both_corrected(self):
        data = np.full((6, 8, 3), 10000, dtype=np.uint16)
        imager = _GeometryImager((8, 6))
        imager.tables = IlluminationTables(
            gain=np.full((6, 8, 3), 2.0),
            dark=np.full((6, 8, 3), 1000.0),
            meta={"full_scale": 65535.0})
        im, capim = self.native_capim(data, "ARGB64")
        applied, out = self.run_plugin(imager, im, capim)
        self.assertTrue(applied)
        self.assertEqual(capim.data.dtype, np.uint16)
        self.assertEqual(capim.data[0, 0, 0], 18000)
        self.assertEqual(out.getpixel((0, 0))[0], 18000 >> 8)

    def test_raw_mosaic_cropped_flipped(self):
        data = np.full((4, 4), 1000, dtype=np.uint16)
        gain = np.full((8, 8), 3.0, dtype=np.float32)
        imager = _GeometryImager(
            (8, 8),
            crop={"top": 2, "bottom": 2, "left": 2, "right": 2},
            flip="rotate-180")
        imager.tables = IlluminationTables(gain=gain,
                                           meta={"full_scale": 65535.0})
        im, capim = self.native_capim(data, "GRAY16_LE", bayer="RGGB")
        applied, _out = self.run_plugin(imager, im, capim)
        self.assertTrue(applied)
        self.assertEqual(capim.data[0, 0], 3000)

    def test_rgb_tables_on_mosaic_rejected(self):
        data = np.full((6, 8), 1000, dtype=np.uint16)
        imager = _GeometryImager((8, 6))
        imager.tables = IlluminationTables(gain=np.full((6, 8, 3), 2.0))
        im, capim = self.native_capim(data, "GRAY16_LE")
        applied, _out = self.run_plugin(imager, im, capim)
        self.assertFalse(applied)
        # Saved data must not claim a correction either
        self.assertEqual(capim.data[0, 0], 1000)

    def test_dark_exposure_mismatch_warns_once(self):
        imager = _GeometryImager((8, 6))
        imager.tables = IlluminationTables(gain=np.full((6, 8, 3), 2.0),
                                           meta={"dark_exposure": 10})
        plugin = make_plugin(imager, logs=[])
        logs = []
        plugin.log = logs.append
        capim = SimpleNamespace(data=None, exposure=lambda: 100)
        plugin._check_exposure(imager.tables, capim)
        plugin._check_exposure(imager.tables, capim)
        self.assertEqual(len(logs), 1)
        logs.clear()
        capim.exposure = lambda: 12
        plugin._check_exposure(imager.tables, capim)
        self.assertEqual(logs, [])


class TestTables(unittest.TestCase):
    def test_stack_median_native_depth_files(self):
        tmp = tempfile.mkdtemp(dir=_TMP)
        fns = []
        import cv2
        for i in range(3):
            fn = os.path.join(tmp, "%u.tif" % i)
            # 16 bit RGB: PIL can't read it
            frame = np.full((6, 8, 3), 40000 + i, dtype=np.uint16)
            cv2.imwrite(fn, frame)
            fns.append(fn)
        med = stack_median(fns)
        self.assertEqual(med.dtype, np.float32)
        self.assertEqual(med[0, 0, 0], 40001)

    def test_stack_median_large_goes_to_scratch_file(self):
        was = illumination.STACK_RAM_BYTES
        illumination.STACK_RAM_BYTES = 1
        try:
            frames = [np.full((600, 8), v, dtype=np.uint8) for v in (1, 2, 9)]
            med = stack_median(frames)
        finally:
            illumination.STACK_RAM_BYTES = was
        self.assertTrue((med == 2).all())

    def test_mosaic_sites_normalize_to_themselves(self):
        """A red site at half the level of green must not be brightened"""
        flat = np.full((16, 16), 1000.0)
        flat[0::2, 0::2] = 500.0
        gain = gain_map(flat)
        np.testing.assert_allclose(gain, 1.0)

    def test_clamped_dark_is_not_stuck(self):
        """ISP cameras: a mostly 0 dark isn't a sensor full of stuck pixels"""
        dark = np.zeros((32, 32))
        dark[:2] = 1
        _mean, _std, mask = dark_stats(dark, full_scale=255.0)
        self.assertFalse(mask.any())

    def test_isp_dark_small_noise_not_hot(self):
        dark = np.ones((64, 64))
        dark[3, 3] = 2
        _mean, _std, mask = dark_stats(dark, full_scale=255.0)
        self.assertFalse(mask.any())
        dark[3, 3] = 60
        _mean, _std, mask = dark_stats(dark, full_scale=255.0)
        self.assertTrue(mask[3, 3])

    def test_stuck_low_on_raw(self):
        dark = np.full((64, 64), 4000.0)
        dark[5, 5] = 0
        _mean, _std, mask = dark_stats(dark, full_scale=65535.0)
        self.assertTrue(mask[5, 5])

    def test_saturated_16bit(self):
        dark = np.full((64, 64), 4000.0)
        dark[5, 5] = 65535
        _mean, _std, mask = dark_stats(dark, full_scale=65535.0)
        self.assertTrue(mask[5, 5])

    def test_inpaint_uses_neighbors(self):
        image = np.full((20, 20, 3), 10, dtype=np.uint8)
        image[:, 10:] = 200
        image[5, 15] = 0
        mask = np.zeros((20, 20), dtype=bool)
        mask[5, 15] = True
        t = IlluminationTables(gain=np.ones((20, 20, 3)), mask=mask)
        out = t.apply(image)
        # Not the global median of a half dark image
        self.assertEqual(out[5, 15, 0], 200)

    def test_inpaint_mosaic_same_color(self):
        image = np.zeros((20, 20), dtype=np.uint16)
        image[0::2, 0::2] = 1000
        image[1::2, 1::2] = 5000
        image[8, 8] = 60000
        mask = np.zeros((20, 20), dtype=bool)
        mask[8, 8] = True
        t = IlluminationTables(gain=np.ones((20, 20)), mask=mask)
        self.assertEqual(t.apply(image)[8, 8], 1000)

    def test_mask_limit_enforced(self):
        image = np.full((20, 20, 3), 10, dtype=np.uint8)
        image[:10] = 200
        mask = np.zeros((20, 20), dtype=bool)
        mask[:10] = True
        t = IlluminationTables(gain=np.ones((20, 20, 3)), mask=mask)
        np.testing.assert_array_equal(t.apply(image), image)

    def test_size_mismatch_raises(self):
        t = IlluminationTables(gain=np.ones((4, 4)))
        with self.assertRaises(ValueError):
            t.apply(np.zeros((6, 6, 3), dtype=np.uint8))

    def test_for_image_units(self):
        t = IlluminationTables(gain=np.ones((4, 4, 3)),
                               dark=np.full((4, 4, 3), 2570.0),
                               meta={"full_scale": 65535.0})
        converted = t.for_image((4, 4, 3), 255.0)
        self.assertAlmostEqual(float(converted.dark[0, 0, 0]), 10.0)
        self.assertIs(t.for_image((4, 4, 3), 65535.0), t)

    def test_for_image_mosaic_on_rgb(self):
        t = IlluminationTables(gain=np.full((4, 4), 2.0),
                               dark=np.full((4, 4), 2570.0),
                               meta={"full_scale": 65535.0})
        converted = t.for_image((4, 4, 3), 255.0)
        out = converted.apply(np.full((4, 4, 3), 110, dtype=np.uint8))
        self.assertEqual(out[0, 0, 0], 200)

    def test_for_image_rgb_on_mosaic(self):
        t = IlluminationTables(gain=np.ones((4, 4, 3)))
        self.assertIsNone(t.for_image((4, 4), 65535.0))

    def test_meta_round_trip(self):
        fn = os.path.join(tempfile.mkdtemp(dir=_TMP), "t.npz")
        IlluminationTables(gain=np.ones((4, 4)),
                           meta={"exposure": 5, "full_scale": 255.0}).save(fn)
        self.assertEqual(IlluminationTables.load(fn).meta["exposure"], 5)
        self.assertEqual(os.listdir(os.path.dirname(fn)), ["t.npz"])

    def test_old_npz_loads_without_meta(self):
        fn = os.path.join(tempfile.mkdtemp(dir=_TMP), "t.npz")
        np.savez_compressed(fn,
                            gain=np.ones((4, 4, 3), dtype=np.float32),
                            dark=np.full((4, 4, 3), 300.0, dtype=np.float32))
        t = IlluminationTables.load(fn)
        self.assertEqual(t.meta, {})
        self.assertEqual(t.full_scale(), 65535.0)

    def test_legacy_tif_hot_pixel_doesnt_dim(self):
        fn = os.path.join(tempfile.mkdtemp(dir=_TMP), "t.tif")
        arr = np.full((64, 64, 3), 100, dtype=np.uint8)
        arr[0, 0] = 255
        Image.fromarray(arr).save(fn)
        t = IlluminationTables.load(fn)
        self.assertAlmostEqual(float(t.gain[10, 10, 0]), 1.0, places=2)


class TestRawLevels(unittest.TestCase):
    def test_16bit_left_aligned(self):
        """12 bit sensor: samples are shifted left. Half scale is 0x8000"""
        cap = SimpleNamespace(data=np.full((16, 16), 0x8000, dtype=np.uint16),
                              image=None,
                              bit_depth=12)
        level, clipped = raw_levels(cap)
        self.assertAlmostEqual(level, 0.5, places=2)
        self.assertEqual(clipped, 0.0)


class _Store(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=_TMP)
        self.fn = os.path.join(self.tmp, "calibration.j5")
        self.store = CalStore(self.fn)


class TestStoreLayout(_Store):
    def result(self, cal, scope):
        shape = (scope["wh"][1], scope["wh"][0], 3)
        tables = IlluminationTables(gain=np.ones(shape),
                                    dark=np.ones(shape) * 2)
        entry = CalEntry(key=cal.cal_keys[0], value={}, scope=scope)
        return SimpleNamespace(entries=[entry], extra={"tables": tables})

    def test_filenames_unique_per_scope(self):
        names = {
            illumination_filename(prefix, scope)
            for prefix, scope in (
                ("dark", {"wh": [1, 2], "pixel_format": "RGB"}),
                ("dark", {"wh": [3, 4], "pixel_format": "RGB"}),
                ("dark", {"wh": [1, 2], "pixel_format": "GRAY8"}),
                ("ff", {"wh": [1, 2], "pixel_format": "RGB", "objective": "A"}),
                ("ff", {"wh": [1, 2], "pixel_format": "RGB", "objective": "B"}),
            )
        }
        self.assertEqual(len(names), 5)

    def test_dark_resolutions_dont_collide(self):
        cal = DarkFrameCal()
        for wh in ([64, 48], [32, 24]):
            cal.apply(self.result(cal, {"wh": wh, "pixel_format": "RGB"}),
                      self.store)
        for wh in ([64, 48], [32, 24]):
            e = self.store.get("imager.dark", {
                "wh": wh,
                "pixel_format": "RGB",
                "objective": "any objective",
            })
            self.assertEqual(e.scope["wh"], wh)
            t = IlluminationTables.load(self.store.illumination_abspath(e))
            self.assertEqual(t.size, tuple(wh))

    def test_formats_dont_collide(self):
        cal = FlatFieldCal()
        base = {"wh": [8, 6], "objective": "5X"}
        for fmt in ("RGB", "ARGB64"):
            cal.apply(self.result(cal, dict(base, pixel_format=fmt)),
                      self.store)
        rgb = self.store.get("imager.illumination",
                             dict(base, pixel_format="RGB"))
        native = self.store.get("imager.illumination",
                                dict(base, pixel_format="ARGB64"))
        self.assertNotEqual(rgb.file, native.file)

    def test_flat_merges_dark_of_same_mode_only(self):
        dark_cal = DarkFrameCal()
        dark_cal.apply(self.result(dark_cal, {"wh": [8, 6], "pixel_format": "RGB"}),
                       self.store)
        cal = FlatFieldCal()
        for wh, want_dark in (([8, 6], True), ([4, 2], False)):
            shape = (wh[1], wh[0], 3)
            result = SimpleNamespace(
                entries=[
                    CalEntry(key="imager.illumination",
                             value={},
                             scope={
                                 "wh": wh,
                                 "pixel_format": "RGB",
                                 "objective": "5X"
                             })
                ],
                extra={"tables": IlluminationTables(gain=np.ones(shape))})
            entry = cal.apply(result, self.store)[0]
            t = IlluminationTables.load(self.store.illumination_abspath(entry))
            self.assertEqual(t.dark is not None, want_dark, wh)


class TestTurnedOff(unittest.TestCase):
    """Flat field and dark frame calibrations can each be turned off"""
    def setUp(self):
        uconfig.usc = None
        self.microscope = Microscope(name="mock-grbl",
                                     log=lambda *a, **k: None,
                                     hardware=False)
        self.imager = self.microscope.usc.imager
        store = self.store = self.microscope.cal_store
        store._user = []
        store._factory = []
        scope = self.imager._illumination_scope()
        w, h = scope["wh"]
        shape = (h, w, 3)
        hot = np.zeros((h, w), dtype=bool)
        hot[1, 1] = True
        self.dark_scope = {k: scope[k] for k in ("wh", "pixel_format")}
        DarkFrameCal().apply(
            SimpleNamespace(entries=[
                CalEntry(key="imager.dark", value={}, scope=self.dark_scope)
            ],
                            extra={
                                "tables":
                                IlluminationTables(gain=np.ones(shape),
                                                   dark=np.full(shape, 3.0),
                                                   mask=hot)
                            }), store)
        gain = np.full(shape, 2.0)
        gain[0, 0, :] = 0
        self.ff_scope = scope
        FlatFieldCal().apply(
            SimpleNamespace(entries=[
                CalEntry(key="imager.illumination", value={}, scope=scope)
            ],
                            extra={"tables": IlluminationTables(gain=gain)}),
            store)

    def tearDown(self):
        if os.path.exists(self.imager.ff_cal_fn()):
            os.unlink(self.imager.ff_cal_fn())

    def test_both(self):
        t = self.imager.illumination_tables()
        self.assertTrue(self.imager.has_ff_cal())
        self.assertEqual(t.gain.max(), 2.0)
        self.assertEqual(t.dark.max(), 3.0)
        self.assertTrue(t.mask[1, 1])

    def test_dark_off(self):
        self.store.set_enabled("imager.dark", self.dark_scope, False)
        self.assertTrue(self.imager.has_ff_cal())
        t = self.imager.illumination_tables()
        self.assertIsNone(t.dark)
        self.assertEqual(t.gain.max(), 2.0)
        # Dead pixel (no gain) still masked, hot pixel from the dark isn't
        self.assertTrue(t.mask[0, 0])
        self.assertFalse(t.mask[1, 1])
        # Same tables each time: correction caches by identity
        self.assertIs(t, self.imager.illumination_tables())

    def test_flat_off(self):
        self.store.set_enabled("imager.illumination", self.ff_scope, False)
        self.assertTrue(self.imager.has_ff_cal())
        t = self.imager.illumination_tables()
        self.assertEqual(t.gain.max(), 1.0)
        self.assertEqual(t.dark.max(), 3.0)

    def test_both_off_ignores_legacy_tif(self):
        w, h = self.ff_scope["wh"]
        fn = self.imager.ff_cal_fn()
        os.makedirs(os.path.dirname(fn), exist_ok=True)
        Image.fromarray(np.full((h, w, 3), 200, dtype=np.uint8)).save(fn)
        self.store.set_enabled("imager.illumination", self.ff_scope, False)
        self.store.set_enabled("imager.dark", self.dark_scope, False)
        self.assertFalse(self.imager.has_ff_cal())
        self.assertIsNone(self.imager.illumination_tables())


class TestScope(unittest.TestCase):
    def setUp(self):
        uconfig.usc = None
        self.microscope = Microscope(name="mock-grbl",
                                     log=lambda *a, **k: None,
                                     hardware=False)

    def test_scope_has_format(self):
        imager = self.microscope.usc.imager
        scope = imager._illumination_scope()
        self.assertEqual(scope["pixel_format"], "RGB")
        self.assertEqual(scope["wh"], list(imager.raw_wh()))
        imager.active_capture_format = "GRAY16_LE"
        self.assertEqual(imager._illumination_scope()["pixel_format"],
                         "GRAY16_LE")

    def test_frames_flip_method(self):
        imager = self.microscope.usc.imager
        imager.j["videoflip_method"] = "rotate-180"
        self.assertEqual(imager.frames_flip_method(), "rotate-180")
        # Picam: image processing flips
        self.microscope.imager = SimpleNamespace(FRAMES_FLIPPED=False)
        self.assertIsNone(imager.frames_flip_method())

    def test_crop_per_resolution(self):
        imager = self.microscope.usc.imager
        store = self.microscope.cal_store
        w, h = imager.raw_wh()
        store.set(CalEntry(key="imager.crop_fractions",
                           value={
                               "top": 0,
                               "bottom": 0,
                               "left": 0.1,
                               "right": 0.1
                           }),
                  save=False)
        store.set(CalEntry(key="imager.crop_fractions",
                           value={
                               "top": 0.2,
                               "bottom": 0.2,
                               "left": 0,
                               "right": 0
                           },
                           scope={"wh": [w, h]}),
                  save=False)
        self.assertEqual(imager.crop_fractions()["top"], 0.2)
        imager.j["width"] = w * 2
        self.assertEqual(imager.crop_fractions()["left"], 0.1)
        imager.j["width"] = w


class _FakeImager:
    def __init__(self, plugin):
        self.plugin = plugin

    def source(self):
        return "fake"

    def raw_wh(self):
        return self.plugin.wh

    def native_wh(self):
        return (1920, 1080)

    def crop_tblr(self):
        return self.plugin.crop if self.plugin.crop_on else None

    def active_format(self):
        return "RGB"

    def videoflip_method(self):
        return "rotate-180"

    def frames_flip_method(self):
        return "rotate-180"

    def set_exposure(self, value):
        self.plugin.exposure = value


class _FakeCap:
    def __init__(self, plugin, wh, level):
        self.wh = wh
        self.level = level
        self.plugin = plugin
        self.data = None
        self.bit_depth = None
        self.bayer_pattern = None

    @property
    def image(self):
        w, h = self.wh
        yy, xx = np.mgrid[0:h, 0:w]
        r2 = (((xx - w / 2) / (w / 2))**2 + ((yy - h / 2) / (h / 2))**2) / 2
        arr = np.clip((1.0 - 0.3 * r2) * self.level, 0, 255).astype(np.uint8)
        return Image.fromarray(np.dstack([arr] * 3))

    def save(self, fn):
        self.image.save(fn)


class _FakePlugin:
    """Enough of ScriptingPlugin for CalContext: every mode gets its size"""
    def __init__(self, modes, wh=None, fail_modes=(), crop_on=True):
        self.modes = modes
        self.wh = wh or modes[0]
        self.selection = None
        self.fail_modes = fail_modes
        self.crop_on = crop_on
        self.crop = {"top": 0, "bottom": 0, "left": 4, "right": 2}
        self.exposure = 100
        self.ae = False
        self.level = 180
        self.objective = "5X"
        # (wh, crop on, ae) per capture
        self.captures = []
        self.resolution_log = []
        self.objective_log = []
        self.fail_capture = None
        self.session = SimpleNamespace(imager_properties=None)

    def log(self, _s):
        pass

    def check_running(self):
        pass

    def sleep(self, _t):
        pass

    def wait_imaging_ok(self):
        pass

    def image(self):
        return self.image_captured().image

    def image_captured(self, mode=None, **_kwargs):
        if self.fail_capture:
            raise self.fail_capture
        self.captures.append((self.wh, self.crop_on, self.ae))
        return _FakeCap(self, self.wh, self.level)

    def pos(self):
        return {"x": 0.0, "y": 0.0}

    def move_absolute(self, _pos, block=True):
        pass

    def imager(self):
        return _FakeImager(self)

    def get_objective_config(self):
        return {"name": self.objective, "x_view": 1.0, "y_view": 1.0}

    def get_active_objective(self):
        return self.objective

    def set_active_objective(self, name):
        self.objective = name
        self.objective_log.append(name)

    def imager_get_crop_enabled(self):
        return self.crop_on

    def imager_set_crop_enabled(self, enabled):
        self.crop_on = enabled

    def imager_get_resolutions(self):
        return list(self.modes)

    def imager_get_resolution_selection(self):
        return self.selection

    def imager_set_resolution(self, wh):
        self.resolution_log.append(wh)
        if wh in self.fail_modes:
            raise RuntimeError("Camera didn't start")
        self.selection = wh
        self.wh = wh if wh is not None else self.modes[0]

    def imager_get_exposure(self):
        return self.exposure

    def imager_get_auto_exposure(self):
        return self.ae

    def imager_set_auto_exposure(self, enabled):
        self.ae = enabled

    def imager_get_disp_properties(self):
        return {"Exposure": self.exposure}


class _Rig(unittest.TestCase):
    MODES = [(160, 120), (128, 72), (96, 72)]

    def setUp(self):
        self.tmp = tempfile.mkdtemp(dir=_TMP)
        self.store = CalStore(os.path.join(self.tmp, "microscope",
                                           "calibration.j5"))
        self.plugin = _FakePlugin(self.MODES)
        self.prompts = []
        self.microscope = self.make_microscope()
        self.answer = "OK"

    def make_microscope(self):
        return SimpleNamespace(
            model=lambda: "fake",
            serial=lambda: "1",
            usc=SimpleNamespace(imager=_FakeImager(self.plugin),
                                motion=SimpleNamespace()),
            cal_store=self.store,
            bc=SimpleNamespace(get_data_dir=lambda: self.tmp),
            model_serial_string=lambda: "fake_sn-1",
            get_active_objective=lambda: self.plugin.objective)

    def prompt(self, title, text, buttons):
        self.prompts.append((title, text))
        # What the user was asked to do
        self.plugin.level = 2 if title == "Block the light" else 180
        return self.answer

    def ctx(self, options=None):
        options = options or {}
        options.setdefault("flat_field", {}).setdefault("auto_exposure", False)
        return CalContext(plugin=self.plugin,
                          microscope=self.microscope,
                          log=lambda s: None,
                          prompt_fn=self.prompt,
                          options=options)


class TestAllResolutions(_Rig):
    def test_every_mode_has_files(self):
        ctx = self.ctx()
        results = calibrate_all_resolutions(ctx,
                                            self.microscope,
                                            store=self.store)
        self.assertEqual(sorted(results), ["dark_frame", "flat_field"])
        for wh in self.MODES:
            dark = self.store.get("imager.dark", {
                "wh": list(wh),
                "pixel_format": "RGB",
            })
            flat = self.store.get("imager.illumination", {
                "wh": list(wh),
                "pixel_format": "RGB",
                "objective": "5X",
            })
            self.assertEqual(dark.scope, {"wh": list(wh), "pixel_format": "RGB"})
            self.assertNotIn("objective", dark.scope)
            for e in (dark, flat):
                t = IlluminationTables.load(self.store.illumination_abspath(e))
                self.assertEqual(t.size, wh, e.key)
                self.assertTrue(t.meta["full_frame"])
                self.assertEqual(t.meta["videoflip_method"], "rotate-180")
                self.assertTrue(e.extra["full_frame"])
            # Each mode's flat has its own mode's dark
            t = IlluminationTables.load(self.store.illumination_abspath(flat))
            self.assertIsNotNone(t.dark)
            self.assertEqual(t.dark.shape[:2], (wh[1], wh[0]))
            self.assertEqual(t.meta["dark_exposure"], 100)

    def test_mixed_aspect_modes_captured_at_size(self):
        calibrate_all_resolutions(self.ctx(), self.microscope, store=self.store)
        seen = {c[0] for c in self.plugin.captures}
        self.assertEqual(seen, set(self.MODES))

    def test_crop_off_while_capturing_then_restored(self):
        calibrate_all_resolutions(self.ctx(), self.microscope, store=self.store)
        self.assertFalse(any(c[1] for c in self.plugin.captures))
        self.assertTrue(self.plugin.crop_on)

    def test_resolution_restored(self):
        self.plugin.wh = self.MODES[1]
        self.plugin.selection = self.MODES[1]
        calibrate_all_resolutions(self.ctx(), self.microscope, store=self.store)
        self.assertEqual(self.plugin.wh, self.MODES[1])
        self.assertEqual(self.plugin.selection, self.MODES[1])

    def test_default_selection_restored(self):
        calibrate_all_resolutions(self.ctx(), self.microscope, store=self.store)
        self.assertIsNone(self.plugin.selection)
        self.assertEqual(self.plugin.wh, self.MODES[0])

    def test_bad_mode_doesnt_stop_the_rest(self):
        self.plugin.fail_modes = (self.MODES[1], )
        ctx = self.ctx()
        results = calibrate_all_resolutions(ctx,
                                            self.microscope,
                                            names=("dark_frame", ),
                                            store=self.store)
        result = results["dark_frame"][0]
        self.assertFalse(result.ok)
        self.assertIn("128x72", result.message)
        self.assertEqual(len(result.entries), 2)
        self.assertIsNone(
            self.store.get("imager.dark", {
                "wh": list(self.MODES[1]),
                "pixel_format": "RGB",
            }))
        self.assertTrue(self.plugin.crop_on)

    def test_stop_restores_and_propagates(self):
        self.plugin.fail_capture = MicroscopeStop("stop")
        self.plugin.wh = self.MODES[1]
        self.plugin.selection = self.MODES[1]
        with self.assertRaises(MicroscopeStop):
            calibrate_all_resolutions(self.ctx(),
                                      self.microscope,
                                      store=self.store)
        self.assertEqual(self.plugin.wh, self.MODES[1])
        self.assertTrue(self.plugin.crop_on)

    def test_stop_not_taken_for_bad_mode(self):
        """Scripts stop with an exception that's not MicroscopeStop"""
        class Aborted(Exception):
            pass

        stopped = []

        def check_running():
            if stopped:
                raise Aborted()

        def capture(mode=None, **_kwargs):
            stopped.append(mode)
            check_running()

        self.plugin.check_running = check_running
        self.plugin.image_captured = capture
        self.plugin.crop_on = False
        session = CalSession(self.microscope, [],
                             path=os.path.join(self.tmp, "session"))
        with self.assertRaises(Aborted):
            session.collect_analyze_all_resolutions(self.ctx(), "dark_frame")
        # Went no further than the first resolution's first frame
        self.assertEqual(len(stopped), 1)

    def test_cant_select_resolution(self):
        self.plugin.modes = []
        self.plugin.wh = (160, 120)
        calibrate_all_resolutions(self.ctx(),
                                  self.microscope,
                                  names=("dark_frame", ),
                                  store=self.store)
        self.assertEqual(self.plugin.resolution_log, [])
        self.assertIsNotNone(
            self.store.get("imager.dark", {
                "wh": [160, 120],
                "pixel_format": "RGB",
            }))

    def test_prompts_once_per_calibration(self):
        calibrate_all_resolutions(self.ctx(), self.microscope, store=self.store)
        self.assertEqual([p[0] for p in self.prompts],
                         ["Block the light", "Flat field target"])

    def test_cancel(self):
        self.answer = "Cancel"
        with self.assertRaises(RuntimeError):
            calibrate_all_resolutions(self.ctx(),
                                      self.microscope,
                                      store=self.store)
        self.assertEqual(self.plugin.captures, [])

    def test_objectives(self):
        calibrate_all_resolutions(self.ctx(),
                                  self.microscope,
                                  objectives=["5X", "20X"],
                                  store=self.store)
        for objective in ("5X", "20X"):
            for wh in self.MODES:
                e = self.store.get("imager.illumination", {
                    "wh": list(wh),
                    "pixel_format": "RGB",
                    "objective": objective,
                })
                self.assertEqual(e.scope["objective"], objective)
        files = {
            e.file
            for e in self.store.entries() if e.key == "imager.illumination"
        }
        self.assertEqual(len(files), 2 * len(self.MODES))
        # Darks aren't repeated per objective
        self.assertEqual(
            len([e for e in self.store.entries() if e.key == "imager.dark"]),
            len(self.MODES))
        self.assertEqual(self.plugin.objective, "5X")
        self.assertTrue(any("20X" in p[1] for p in self.prompts))

    def test_usable_area_per_resolution(self):
        calibrate_all_resolutions(self.ctx(),
                                  self.microscope,
                                  names=("flat_field", "usable_area"),
                                  store=self.store)
        for wh in self.MODES:
            e = self.store.get("imager.crop_fractions", {"wh": list(wh)})
            self.assertEqual(e.scope, {"wh": list(wh)})

    def test_gui_option_and_apply_one(self):
        ctx = self.ctx({"dark_frame": {ALL_RESOLUTIONS: True}})
        session = CalSession(self.microscope, ["dark_frame"],
                             path=os.path.join(self.tmp, "session"))
        session.run_collect_analyze(ctx)
        result = session.results["dark_frame"]
        self.assertEqual(len(result.entries), len(self.MODES))
        # GUI shows the entry of the current mode
        applied = session.apply_one("dark_frame", store=self.store)
        self.assertEqual(len(applied), len(self.MODES))
        self.assertTrue(applied[0].source.endswith(
            os.path.join("160x120", "dark_frame")))

    def test_option_off_runs_current_mode(self):
        session = CalSession(self.microscope, ["dark_frame"],
                             path=os.path.join(self.tmp, "session"))
        session.run_collect_analyze(self.ctx())
        self.assertEqual({c[0] for c in self.plugin.captures}, {self.MODES[0]})


class TestScriptingApi(unittest.TestCase):
    def plugin(self, selector):
        from uscope.scripting import ScriptingPlugin
        self.calls = []
        session = SimpleNamespace(
            resolution_selector=lambda: selector,
            set_camera_resolution=lambda wh, persist=True: self.calls.append(
                (wh, persist)))
        return ScriptingPlugin(session)

    def test_resolutions(self):
        selector = SimpleNamespace(can_select=lambda: True,
                                   override=(640, 480),
                                   resolutions=[{
                                       "width": 1280,
                                       "height": 960,
                                       "esize": None
                                   }, {
                                       "width": 640,
                                       "height": 480,
                                       "esize": None
                                   }])
        plugin = self.plugin(selector)
        self.assertEqual(plugin.imager_get_resolutions(),
                         [(1280, 960), (640, 480)])
        self.assertEqual(plugin.imager_get_resolution_selection(), (640, 480))

    def test_no_selector(self):
        plugin = self.plugin(None)
        self.assertEqual(plugin.imager_get_resolutions(), [])
        self.assertIsNone(plugin.imager_get_resolution_selection())

    def test_set_is_temporary_and_works_after_stop(self):
        plugin = self.plugin(None)
        # Stopped
        plugin.shutdown()
        plugin.imager_set_resolution((640, 480))
        self.assertEqual(self.calls, [((640, 480), False)])


class TestExposureHygiene(_Rig):
    def setUp(self):
        super().setUp()
        # No flush frame before the calibration takes over
        self.plugin.crop_on = False

    def collect(self, name, options=None):
        session = CalSession(self.microscope, [],
                             path=os.path.join(self.tmp, "session"))
        return session.collect_one(self.ctx(options), name)

    def test_flat_restores_exposure_and_ae(self):
        self.plugin.ae = True
        self.plugin.exposure = 100
        self.collect("flat_field", {"flat_field": {"auto_exposure": True}})
        self.assertTrue(self.plugin.ae)
        # Captures were at a held exposure
        self.assertFalse(any(c[2] for c in self.plugin.captures))

    def test_flat_restores_manual_exposure(self):
        self.plugin.exposure = 500
        self.plugin.level = 30
        ds = self.collect("flat_field", {"flat_field": {"auto_exposure": True}})
        self.assertEqual(self.plugin.exposure, 500)
        self.assertFalse(self.plugin.ae)
        self.assertEqual(ds.manifest["exposure_start"], 500)

    def test_flat_restores_on_failure(self):
        self.plugin.exposure = 500

        def fail_auto_expose(_ctx, max_iter=8):
            self.plugin.exposure = 7
            self.plugin.ae = False
            raise MicroscopeStop("stop")

        cal = session_mod.get_cal("flat_field")
        was = cal.auto_expose
        cal.auto_expose = fail_auto_expose
        self.plugin.ae = True
        try:
            with self.assertRaises(MicroscopeStop):
                self.collect("flat_field",
                             {"flat_field": {"auto_exposure": True}})
        finally:
            cal.auto_expose = was
        self.assertTrue(self.plugin.ae)

    def test_dark_holds_auto_exposure(self):
        self.plugin.ae = True
        ds = self.collect("dark_frame")
        self.assertFalse(any(c[2] for c in self.plugin.captures))
        self.assertTrue(self.plugin.ae)
        self.assertEqual(ds.manifest["exposure"], 100)

    def test_dark_entry_records_exposure(self):
        session = CalSession(self.microscope, ["dark_frame"],
                             path=os.path.join(self.tmp, "session"))
        session.run_collect_analyze(self.ctx())
        entry = session.apply_one("dark_frame", store=self.store)[0]
        self.assertEqual(entry.extra["exposure"], 100)
        self.assertEqual(entry.scope, {
            "wh": list(self.MODES[0]),
            "pixel_format": "RGB"
        })


if __name__ == "__main__":
    unittest.main()
