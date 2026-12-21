#!/usr/bin/env -S uv run
"""
Quick pano: bounded canvas, rotation, scan input resolution and web jobs
No hardware
"""
import os
import shutil
import tempfile
import threading
import time
import unittest
from unittest import mock

from PIL import Image

from uscope.imagep import summary
from uscope.imagep.summary import QuickPano, QuickPanoInputError
from uscope.scan_util import index_scan_images
from uscope.util import writej
from uscope.web import scan as web_scan

# 1024 pixels / mm: positions below are exact in binary
UM_PER_PIXEL = 1000 / 1024
TILE = (128, 64)
# 32 x 16 pixel overlap
STEP_X = 96 / 1024
STEP_Y = 48 / 1024
COLORS = {
    (0, 0): (255, 0, 0),
    (1, 0): (0, 255, 0),
    (0, 1): (0, 0, 255),
    (1, 1): (255, 255, 0),
}


def make_uscan(cols=2,
               rows=2,
               step_x=STEP_X,
               step_y=STEP_Y,
               um_per_pixel=UM_PER_PIXEL,
               stacks=0,
               rotation_ccw=None):
    """
    Stage y up: row 0 at the largest y
    """
    files = {}
    for col in range(cols):
        for row in range(rows):
            position = {"x": 10.0 + col * step_x, "y": 50.0 - row * step_y}
            for stack in range(stacks) if stacks else [None]:
                suffix = "" if stack is None else f"_z{stack:02}"
                files[f"c{col:03}_r{row:03}{suffix}.jpg"] = {
                    "col": col,
                    "row": row,
                    "position": dict(position),
                }
    pconfig = {"app": {"objective": {"um_per_pixel": um_per_pixel}}}
    if rotation_ccw is not None:
        pconfig["calibration"] = {"optics": {"rotation_ccw": rotation_ccw}}
    return {
        "status": "complete",
        "files": files,
        "image-save": {
            "extension": ".jpg"
        },
        "pconfig": pconfig,
        "points-xy3p": {
            "axes": {
                "x": {
                    "overlap_fraction": 0.25,
                    "view_pixels": TILE[0]
                },
                "y": {
                    "overlap_fraction": 0.25,
                    "view_pixels": TILE[1]
                },
            }
        },
    }


def write_tiles(d, names, size=TILE):
    os.makedirs(d, exist_ok=True)
    for name in names:
        parts = name.split(".")[0].split("_")
        cr = (int(parts[0][1:]), int(parts[1][1:]))
        Image.new("RGB", size, COLORS.get(cr,
                                          (128, 128, 128))).save(
                                              os.path.join(d, name))


def flat_names(cols=2, rows=2, ext=".jpg"):
    return [
        f"c{col:03}_r{row:03}{ext}" for col in range(cols)
        for row in range(rows)
    ]


def make_scan(d, uscan=None, tiles=True):
    if uscan is None:
        uscan = make_uscan()
    os.makedirs(d, exist_ok=True)
    writej(os.path.join(d, "uscan.json"), uscan)
    if tiles:
        write_tiles(d, uscan["files"].keys())
    return uscan


class RecordNew:
    """
    Record Image.new sizes (canvas allocations) while still allocating
    """
    def __init__(self):
        self.sizes = []
        self.orig = Image.new

    def __call__(self, mode, size, *args, **kwargs):
        self.sizes.append((mode, tuple(size)))
        return self.orig(mode, size, *args, **kwargs)

    def max_pixels(self):
        return max(w * h for _mode, (w, h) in self.sizes)


class TmpTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.scan = os.path.join(self.tmp, "scan")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestDimensions(TmpTestCase):
    def tile_color(self, col, row):
        # The input tiles are JPEGs, not exact copies of COLORS.
        with Image.open(os.path.join(self.scan, f"c{col:03}_r{row:03}.jpg")) as im:
            return im.getpixel((0, 0))

    def pano(self, max_pixels=None, ext=".png", **kwargs):
        make_scan(self.scan, make_uscan(**kwargs))
        out = os.path.join(self.tmp, "out" + ext)
        qp = QuickPano(index_scan_images(self.scan),
                       output_filename=out,
                       max_pixels=max_pixels)
        qp.run()
        return qp, Image.open(out)

    def test_full_resolution(self):
        _qp, im = self.pano()
        self.assertEqual(im.size, (224, 112))
        # Row 0 is at the top, upper left tile on top of the overlap
        self.assertEqual(im.getpixel((0, 0)), self.tile_color(0, 0))
        self.assertEqual(im.getpixel((100, 50)), self.tile_color(0, 0))
        self.assertEqual(im.getpixel((223, 0)), self.tile_color(1, 0))
        self.assertEqual(im.getpixel((0, 111)), self.tile_color(0, 1))
        self.assertEqual(im.getpixel((223, 111)), self.tile_color(1, 1))

    def test_preview_scaled(self):
        qp, im = self.pano(max_pixels=224 * 112 // 4)
        self.assertAlmostEqual(qp.scale, 0.5)
        self.assertEqual(im.size, (112, 56))
        self.assertLessEqual(im.width * im.height, 224 * 112 // 4)
        self.assertEqual(im.getpixel((5, 5)), self.tile_color(0, 0))
        self.assertEqual(im.getpixel((106, 50)), self.tile_color(1, 1))

    def test_small_scan_not_enlarged(self):
        qp, im = self.pano(max_pixels=10**9)
        self.assertEqual(qp.scale, 1.0)
        self.assertEqual(im.size, (224, 112))

    def test_bad_max_pixels(self):
        with self.assertRaises(ValueError):
            QuickPano({"dir": self.tmp}, output_filename="x.jpg", max_pixels=0)

    def huge_scan(self, rotation_ccw=None):
        # 2 tiles a km apart: ~10**9 pixels wide at full resolution
        uscan = make_uscan(cols=2,
                           rows=1,
                           step_x=10.0**6,
                           um_per_pixel=1.0,
                           rotation_ccw=rotation_ccw)
        make_scan(self.scan, uscan)
        return index_scan_images(self.scan)

    def test_huge_preview_bounded(self):
        for rotation_ccw in (None, 3.0):
            with self.subTest(rotation_ccw=rotation_ccw):
                iindex = self.huge_scan(rotation_ccw)
                out = os.path.join(self.tmp, "huge.jpg")
                qp = QuickPano(iindex, output_filename=out, max_pixels=10000)
                rec = RecordNew()
                with mock.patch.object(summary.Image, "new", rec):
                    qp.run()
                with Image.open(out) as im:
                    self.assertLessEqual(im.width * im.height, 10000)
                    self.assertLessEqual(im.width, summary.JPEG_MAX_DIM)
                self.assertLessEqual(rec.max_pixels(), 10000)
                # Full resolution would have been huge
                self.assertGreater(qp.calc_dimensions()[0], 10**9)

    def test_huge_full_resolution_rejected_before_allocation(self):
        iindex = self.huge_scan()
        qp = QuickPano(iindex, output_filename=os.path.join(self.tmp, "h.jpg"))
        rec = RecordNew()
        with mock.patch.object(summary.Image, "new", rec):
            with self.assertRaises(summary.HugeJPEG):
                qp.run()
        self.assertEqual(rec.sizes, [])

    def test_jpeg_dimension_bound(self):
        # Fits max_pixels but too wide for JPEG => shrunk to fit
        uscan = make_uscan(cols=2, rows=1, step_x=100.0, um_per_pixel=1.0)
        make_scan(self.scan, uscan)
        out = os.path.join(self.tmp, "wide.jpg")
        QuickPano(index_scan_images(self.scan),
                  output_filename=out,
                  max_pixels=10**7).run()
        with Image.open(out) as im:
            self.assertLessEqual(im.width, summary.JPEG_MAX_DIM)


class TestRotation(TmpTestCase):
    def run_pano(self, max_pixels=None):
        make_scan(self.scan, make_uscan(rotation_ccw=5.0))
        out = os.path.join(self.tmp, "rot.png")
        qp = QuickPano(index_scan_images(self.scan),
                       output_filename=out,
                       max_pixels=max_pixels)
        rec = RecordNew()
        with mock.patch.object(summary.Image, "new", rec):
            qp.run()
        return qp, rec, Image.open(out)

    def test_canvas_includes_rotation(self):
        _qp, rec, im = self.run_pano()
        rw, rh = summary.rotated_size(TILE[0], TILE[1], 5.0)
        self.assertEqual(im.size, (224 + rw - TILE[0], 112 + rh - TILE[1]))
        # Pillow's expanded tile fits in the estimate => not clipped
        actual = Image.new("L", TILE).rotate(5.0, expand=True).size
        self.assertLessEqual(actual[0], rw)
        self.assertLessEqual(actual[1], rh)
        self.assertEqual(im.mode, "RGB")
        # No canvas sized RGBA copy
        for mode, size in rec.sizes:
            if size == im.size:
                self.assertEqual(mode, "RGB")
        r, g, b = im.getpixel((40, 30))
        self.assertGreater(r, 200)
        self.assertLess(g + b, 60)
        # Rotated corners are transparent: background left as is
        self.assertEqual(im.getpixel((im.width - 1, 0)), (0, 0, 0))

    def test_rotation_preview_bounded(self):
        max_pixels = 2000
        qp, rec, im = self.run_pano(max_pixels=max_pixels)
        self.assertLess(qp.scale, 1.0)
        self.assertLessEqual(im.width * im.height, max_pixels)
        self.assertLessEqual(rec.max_pixels(), max_pixels)

    def test_no_overlap_metadata(self):
        uscan = make_uscan(rotation_ccw=2.0)
        del uscan["points-xy3p"]
        make_scan(self.scan, uscan)
        out = os.path.join(self.tmp, "rot.png")
        QuickPano(index_scan_images(self.scan), output_filename=out).run()
        self.assertTrue(os.path.exists(out))


class TestFindInput(TmpTestCase):
    def out(self):
        return os.path.join(self.scan, web_scan.QUICK_PANO)

    def assertInputError(self, contains):
        with self.assertRaises(QuickPanoInputError) as cm:
            summary.write_scan_quick_pano(self.scan)
        self.assertIn(contains, str(cm.exception))
        self.assertFalse(os.path.exists(self.out()))

    def stack_scan(self):
        make_scan(self.scan, make_uscan(stacks=3))

    def processed(self, rel, names=None):
        write_tiles(os.path.join(self.scan, rel), names or flat_names())

    def finish_processing(self):
        writej(os.path.join(self.scan, "processing.json"),
               {"type": "processing"})

    def test_flat(self):
        make_scan(self.scan)
        # Not tiles
        write_tiles(os.path.join(self.scan, "fiji"), [])
        d = summary.write_scan_quick_pano(self.scan, max_pixels=1000)
        self.assertEqual(d, os.path.realpath(self.scan))
        with Image.open(self.out()) as im:
            self.assertLessEqual(im.width * im.height, 1000)
        # Atomic write: no temp left behind
        self.assertEqual(os.listdir(os.path.dirname(self.out())),
                         ["quick_pano.jpg"])

    def test_unprocessed_stack(self):
        self.stack_scan()
        self.assertInputError("stacks")

    def test_processed_stack(self):
        self.stack_scan()
        self.processed("stack")
        self.finish_processing()
        d = summary.write_scan_quick_pano(self.scan)
        self.assertEqual(d, os.path.realpath(os.path.join(self.scan, "stack")))
        # Scan level output, not stack/summary
        self.assertTrue(os.path.exists(self.out()))
        self.assertFalse(
            os.path.exists(os.path.join(self.scan, "stack", "summary")))

    def test_processed_chain_uses_final(self):
        self.stack_scan()
        self.processed("stack")
        self.processed(os.path.join("stack", "ff1"))
        self.finish_processing()
        self.assertEqual(
            summary.find_quick_pano_input(self.scan)["dir"],
            os.path.realpath(os.path.join(self.scan, "stack", "ff1")))

    def test_processing_not_finished(self):
        self.stack_scan()
        self.processed("stack")
        self.assertInputError("processing.json")

    def test_ambiguous(self):
        self.stack_scan()
        self.processed("stack")
        self.processed("other")
        self.finish_processing()
        self.assertInputError("Ambiguous")

    def test_incomplete_processed(self):
        self.stack_scan()
        self.processed("stack", flat_names()[:-1])
        self.finish_processing()
        self.assertInputError("incomplete processed output: stack")

    def test_incomplete_then_fixed(self):
        self.stack_scan()
        self.processed("stack", flat_names()[:-1])
        self.processed(os.path.join("stack", "fix"))
        self.finish_processing()
        self.assertEqual(
            summary.find_quick_pano_input(self.scan)["dir"],
            os.path.realpath(os.path.join(self.scan, "stack", "fix")))

    def test_aborted_scan(self):
        uscan = make_uscan()
        uscan["status"] = "aborted"
        make_scan(self.scan, uscan)
        self.assertInputError("incomplete")

    def test_missing_tile(self):
        make_scan(self.scan)
        os.remove(os.path.join(self.scan, "c001_r001.jpg"))
        self.assertInputError("missing tiles")

    def test_missing_scale(self):
        uscan = make_uscan()
        del uscan["pconfig"]
        del uscan["points-xy3p"]
        make_scan(self.scan, uscan)
        self.assertInputError("image scale")

    def test_not_a_scan(self):
        write_tiles(self.scan, flat_names())
        self.assertInputError("uscan.json")

    def test_quick_pano_rejects_nonflat(self):
        self.stack_scan()
        with self.assertRaises(QuickPanoInputError):
            QuickPano(index_scan_images(self.scan),
                      output_filename=os.path.join(self.tmp, "x.jpg")).run()

    def test_failed_save_keeps_old(self):
        make_scan(self.scan)
        os.makedirs(os.path.dirname(self.out()))
        with open(self.out(), "wb") as f:
            f.write(b"old")
        with mock.patch.object(Image.Image, "save",
                               side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                summary.write_scan_quick_pano(self.scan)
        with open(self.out(), "rb") as f:
            self.assertEqual(f.read(), b"old")
        self.assertEqual(os.listdir(os.path.dirname(self.out())),
                         ["quick_pano.jpg"])


class FakeScanRunner:
    def is_running(self):
        return False

    def progress_ts(self):
        return None

    def add_listener(self, listener):
        pass

    def remove_listener(self, listener):
        pass


class FakeSession:
    def __init__(self):
        self.scan_runner = FakeScanRunner()
        self.logs = []

    def log(self, s):
        self.logs.append(s)


class FakePano:
    """
    Stands in for write_scan_quick_pano. Blocks until released
    """
    def __init__(self):
        self.lock = threading.Lock()
        self.calls = []
        self.running = 0
        self.max_running = 0
        self.entered = {}
        self.release = threading.Event()

    def entered_event(self, out_dir):
        with self.lock:
            return self.entered.setdefault(out_dir, threading.Event())

    def __call__(self, out_dir, output_filename=None):
        with self.lock:
            self.calls.append(out_dir)
            self.running += 1
            self.max_running = max(self.max_running, self.running)
        self.entered_event(out_dir).set()
        try:
            assert self.release.wait(10)
        finally:
            with self.lock:
                self.running -= 1


def wait_for(f, timeout=10):
    deadline = time.time() + timeout
    while not f():
        if time.time() > deadline:
            raise AssertionError("Timed out")
        time.sleep(0.01)


class TestWebJobs(TmpTestCase):
    def setUp(self):
        super().setUp()
        self.session = FakeSession()
        self.tracker = web_scan.ScanTracker(self.session)
        self.fake = FakePano()
        self.patch = mock.patch.object(web_scan, "write_scan_quick_pano",
                                       self.fake)
        self.patch.start()
        self.threads = []

    def tearDown(self):
        self.fake.release.set()
        for t in self.threads:
            t.join(10)
        self.patch.stop()
        super().tearDown()

    def scan_dir(self, name):
        return os.path.join(self.tmp, name)

    def start(self, out_dir):
        errors = []

        def run():
            try:
                self.tracker.make_quick_pano(out_dir)
            except Exception as e:
                errors.append(e)

        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.threads.append(t)
        return t, errors

    def job(self, out_dir):
        with self.tracker.lock:
            return self.tracker.quick_pano_jobs[os.path.realpath(
                os.path.join(out_dir, web_scan.QUICK_PANO))]

    def test_dedup_same_output(self):
        d = self.scan_dir("a")
        t1, errors1 = self.start(d)
        self.assertTrue(self.fake.entered_event(d).wait(10))
        job = self.job(d)
        # Deterministic: know when the second caller joined the job
        joined = threading.Event()
        orig_wait = job.done.wait

        def wait(*args, **kwargs):
            joined.set()
            return orig_wait(*args, **kwargs)

        job.done.wait = wait
        # Automatic job for the same output joins too
        self.tracker.quick_pano = True
        self.tracker.scan_done({"out_dir": d}, {"result": "ok"})
        t2, errors2 = self.start(d)
        self.assertTrue(joined.wait(10))
        self.assertTrue(self.tracker.status()["postprocessing"])
        self.fake.release.set()
        t1.join(10)
        t2.join(10)
        self.assertEqual(self.fake.calls, [d])
        self.assertEqual(errors1 + errors2, [])
        self.assertFalse(self.tracker.status()["postprocessing"])
        self.assertEqual(self.tracker.quick_pano_jobs, {})

    def test_concurrency_bounded(self):
        a = self.scan_dir("a")
        b = self.scan_dir("b")
        self.start(a)
        self.assertTrue(self.fake.entered_event(a).wait(10))
        self.start(b)
        wait_for(lambda: len(self.tracker.quick_pano_jobs) == 2)
        self.assertFalse(self.fake.entered_event(b).is_set())
        self.fake.release.set()
        self.assertTrue(self.fake.entered_event(b).wait(10))
        for t in self.threads:
            t.join(10)
        self.assertEqual(sorted(self.fake.calls), [a, b])
        self.assertEqual(self.fake.max_running,
                         web_scan.QUICK_PANO_MAX_RUNNING)

    def test_pending_limit(self):
        dirs = [
            self.scan_dir(f"s{i}")
            for i in range(web_scan.QUICK_PANO_MAX_PENDING)
        ]
        for d in dirs:
            self.start(d)
        wait_for(lambda: len(self.tracker.quick_pano_jobs) == len(dirs))
        with self.assertRaises(web_scan.ScanBusy):
            self.tracker.make_quick_pano(self.scan_dir("extra"))
        # Automatic job is skipped, not queued
        self.tracker.quick_pano = True
        self.tracker.scan_done({"out_dir": self.scan_dir("auto")},
                               {"result": "ok"})
        self.assertEqual(len(self.tracker.quick_pano_jobs), len(dirs))
        self.assertTrue(any("skipped" in s for s in self.session.logs))
        self.fake.release.set()
        for t in self.threads:
            t.join(10)
        self.assertEqual(sorted(self.fake.calls), sorted(dirs))
        self.assertFalse(self.tracker.status()["postprocessing"])

    def test_running_scan_rejected(self):
        d = self.scan_dir("running")
        self.tracker.current = {"id": "running", "name": None}
        with self.assertRaises(web_scan.ScanBusy):
            self.tracker.make_quick_pano(d)
        self.assertEqual(self.fake.calls, [])

    def test_error(self):
        self.patch.stop()
        make_scan(self.scan, make_uscan(stacks=2))
        try:
            with self.assertRaises(ValueError) as cm:
                self.tracker.make_quick_pano(self.scan)
        finally:
            self.patch.start()
        self.assertIn("process", str(cm.exception))
        self.assertFalse(self.tracker.status()["postprocessing"])

    def test_real_processed(self):
        self.patch.stop()
        try:
            make_scan(self.scan, make_uscan(stacks=2))
            write_tiles(os.path.join(self.scan, "stack"), flat_names())
            writej(os.path.join(self.scan, "processing.json"), {})
            self.tracker.make_quick_pano(self.scan)
        finally:
            self.patch.start()
        self.assertTrue(
            os.path.exists(os.path.join(self.scan, web_scan.QUICK_PANO)))


class TestListScans(TmpTestCase):
    def test_limit_before_walk(self):
        for i in range(5):
            d = os.path.join(self.tmp, f"scan{i}")
            os.makedirs(d)
            os.utime(d, (1000 + i, 1000 + i))
        with open(os.path.join(self.tmp, "not_a_dir"), "w"):
            pass
        with mock.patch.object(web_scan,
                               "scan_info",
                               wraps=web_scan.scan_info) as scan_info:
            scans = web_scan.list_scans(self.tmp, limit=2)
        self.assertEqual([s["id"] for s in scans], ["scan4", "scan3"])
        self.assertEqual(sorted(c.args[1] for c in scan_info.call_args_list),
                         ["scan3", "scan4"])
        self.assertEqual(len(web_scan.list_scans(self.tmp)), 5)

    def test_missing_dir(self):
        self.assertEqual(
            web_scan.list_scans(os.path.join(self.tmp, "nope"), limit=2), [])


if __name__ == "__main__":
    unittest.main()
