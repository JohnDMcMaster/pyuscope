"""On-disk checks for snapshot and directory processing, without a camera."""
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np
import piexif
from PIL import Image

from uscope.imagep.plugins import (SHARP1_KERNEL, CorrectWhiteBalancePlugin,
                                   StabilizationPlugin, get_plugin_ctors,
                                   sharpen)
from uscope.imager import exif_io
from uscope.imagep.streams import SnapshotCSIP
from uscope.imagep.util import EtherealImageR, EtherealImageW
from uscope.imager.image_sequence import CapturedImage

# As ImagerProperties.prepare_exif_bytes()
EXIF = piexif.dump({"Exif": {34850: 1, 33434: (12345, 1000000)}})


def exposure(fn):
    exif = exif_io.read_exif_bytes(fn)
    return exif and piexif.load(exif)["Exif"].get(33434)


class TestNativeOutput(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = tmp.name
        config = patch("uscope.imagep.streams.config.get_usc")
        self.usc = config.start().return_value
        self.addCleanup(config.stop)
        self.usc.ipp.snapshot_correction.return_value = []
        self.usc.ipp.get_plugin.return_value = {}
        self.usc.imager.has_ff_cal.return_value = False
        self.usc.imager.software_gain.return_value = 1.0
        self.rgb = np.arange(8 * 12 * 3, dtype=np.uint16).reshape(8, 12, 3) * 113

    def process(self, capim, gains=None, **options):
        # Run actual plugins synchronously so the fixture needs no workers.
        def queue(plugin, im_in, options, **kwargs):
            output = {"image": EtherealImageW(want_im=True,
                                               temp_dir=self.directory)}
            ctor = get_plugin_ctors()[plugin]
            ctor(log=Mock()).run({"image": EtherealImageR(im=im_in)}, output,
                                 options=options)
            return output

        csip = Mock()
        csip.queue_1_to_1_plugin.side_effect = queue
        pipeline = SnapshotCSIP(csip, capim.image, microscope=Mock())
        with patch.object(pipeline, "color_gains", return_value=gains):
            capim.image = pipeline.run(dict(options, captured_image=capim))

    def round_trip(self, capim, expected):
        for ext in (".png", ".tif"):
            fn = os.path.join(self.directory, "result" + ext)
            capim.save(fn)
            decoded = cv2.imread(fn, cv2.IMREAD_UNCHANGED)
            if decoded.ndim == 3:
                decoded = decoded[:, :, ::-1]
            self.assertEqual(decoded.dtype, expected.dtype)
            np.testing.assert_array_equal(decoded, expected)
            if capim.exif_bytes is not None:
                self.assertEqual(exposure(fn), (12345, 1000000), fn)

    def test_geometry_and_precision(self):
        for dtype in (np.uint8, np.uint16):
            rgb = self.rgb.astype(dtype)
            preview = (rgb >> 8).astype(np.uint8) if dtype == np.uint16 else rgb
            capim = CapturedImage(Image.fromarray(preview), data=rgb,
                                  exif_bytes=EXIF)
            self.process(capim, scale_factor=0.5, videoflip_method="rotate-180")
            self.round_trip(capim, rgb[1::2, 1::2][::-1, ::-1])
            np.testing.assert_array_equal(np.asarray(capim.image),
                                          preview[1::2, 1::2][::-1, ::-1])
            self.assertTrue(capim.meta["save_info"]["exif"])
            self.assertEqual(capim.meta["native"]["geometry"], "final")

    def test_raw_geometry(self):
        raw = self.rgb[:, :, 0]
        capim = CapturedImage(Image.new("RGB", (12, 8)), data=raw,
                              bayer_pattern="RGGB", pixel_format="GRAY16_LE")
        self.process(capim, scale_factor=0.5, videoflip_method="rotate-180")
        self.round_trip(capim, raw[::-1, ::-1])
        self.assertEqual(capim.image.size, (6, 4))
        self.assertEqual(capim.meta["native"]["bayer_pattern"], "BGGR")
        self.assertEqual(capim.meta["native"]["skipped"], ["scale"])

    def test_white_balance_and_annotation(self):
        rgb = np.tile(self.rgb, (32, 32, 1))
        capim = CapturedImage(Image.fromarray((rgb >> 8).astype(np.uint8)),
                              data=rgb)
        self.process(capim, gains=[2, 1, 1], plugins=["annotate-scalebar"])
        corrected = rgb.copy()
        corrected[:, :, 0] *= 2
        np.testing.assert_array_equal(capim.data[:256], corrected)
        self.assertEqual(capim.data[256:].max(), 65535)
        self.assertEqual(capim.meta["native"]["applied"],
                         ["correct-wb", "annotate-scalebar"])
        np.testing.assert_array_equal(np.asarray(capim.image), capim.data >> 8)
        self.round_trip(capim, capim.data)

    def test_directory_color(self):
        src = os.path.join(self.directory, "input.png")
        dst = os.path.join(self.directory, "output.tif")
        self.assertTrue(cv2.imwrite(src, self.rgb[:, :, ::-1]))
        exif_io.embed_exif(src, EXIF)
        CorrectWhiteBalancePlugin(log=Mock()).run(
            {"image": EtherealImageR(fn=src)},
            {"image": EtherealImageW(want_fn=dst)},
            options={"color_gains": [1, 1, 2]})
        expected = self.rgb.copy()
        expected[:, :, 2] *= 2
        np.testing.assert_array_equal(cv2.imread(dst, cv2.IMREAD_UNCHANGED),
                                      expected[:, :, ::-1])
        self.assertEqual(exposure(dst), (12345, 1000000))

    def test_directory_stabilization(self):
        srcs = []
        for i in range(3):
            src = os.path.join(self.directory, "input_%u.tif" % i)
            self.assertTrue(cv2.imwrite(src, (self.rgb + i)[:, :, ::-1]))
            exif_io.embed_exif(src, EXIF)
            srcs.append(EtherealImageR(fn=src))
        dst = os.path.join(self.directory, "stabilized.tif")
        StabilizationPlugin(log=Mock()).run(
            {"images": srcs}, {"image": EtherealImageW(want_fn=dst)})
        np.testing.assert_array_equal(cv2.imread(dst, cv2.IMREAD_UNCHANGED),
                                      (self.rgb + 1)[:, :, ::-1])
        self.assertEqual(exposure(dst), (12345, 1000000))

    def test_stabilize_jpegs_without_exif(self):
        srcs = []
        for i, level in enumerate([20, 100, 220]):
            src = os.path.join(self.directory, "input_%u.jpg" % i)
            Image.new("RGB", (16, 16), (level,) * 3).save(src)
            srcs.append(EtherealImageR(fn=src))
        dst = os.path.join(self.directory, "stabilized.jpg")
        StabilizationPlugin(log=Mock()).run(
            {"images": srcs}, {"image": EtherealImageW(want_fn=dst)})
        with Image.open(dst) as im:
            self.assertEqual(im.getpixel((0, 0)), (100, 100, 100))

    def test_unsupported_native_plugin(self):
        capim = CapturedImage(Image.new("RGB", (12, 8)), data=self.rgb,
                              meta={"native": {"skipped": ["preview-only"]}})
        with self.assertRaisesRegex(ValueError, "preview-only"):
            capim.save(os.path.join(self.directory, "result.png"))

    def test_sharpen_impulse(self):
        self.assertEqual(SHARP1_KERNEL.shape, (5, 5))
        self.assertEqual(SHARP1_KERNEL.sum(), 1)
        np.testing.assert_array_equal(SHARP1_KERNEL, np.rot90(SHARP1_KERNEL))
        impulse = np.zeros((11, 11), dtype=np.float32)
        impulse[5, 5] = 1
        np.testing.assert_array_equal(sharpen(impulse)[3:8, 3:8], SHARP1_KERNEL)
        flat = np.full((9, 9), 31234, np.uint16)
        np.testing.assert_array_equal(sharpen(flat), flat)
