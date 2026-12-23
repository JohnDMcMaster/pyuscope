from uscope.imager.imager_util import format_mm_3dec
from uscope.imager import crop as cropmod
from uscope.imager import pixel_format
from uscope.imager.image_sequence import NATIVE_EXTENSIONS
from uscope.imager import exif_io
from uscope.imagep.snapshot import scalebar_height
from uscope.cal.analysis.color import apply_gains, apply_gains_pil, effective_gains
from uscope.cal.analysis.illumination import frame_full_scale

import subprocess
import shutil
import traceback
from uscope import temp_file
from PIL import Image, ImageDraw, ImageFont
import numpy as np
import glob
import os
import math
from uscope import config
import cv2
from pathlib import Path
"""
ImageProcessing plugin

Native depth data
Snapshots pass options["captured_image"]. A plugin that can process its
native data (see CapturedImage.native_kind()) updates capim.data and sets
data_out["native"] = True and data_out["native_applied"] to what it applied
(None if nothing). SnapshotCSIP otherwise treats the plugin as 8 bit only
Directory processing of >8 bit .tif / .png keeps the file depth where the
plugin supports it (see read_high_depth())
"""


def native_capim(options, kinds=("rgb", "gray")):
    """CapturedImage whose native data the plugin should process, else None"""
    capim = options.get("captured_image")
    if capim is None or capim.native_kind() not in kinds:
        return None
    return capim


def read_native_file(fn):
    """File pixels at file depth, RGB(A) channel order"""
    arr = cv2.imread(fn, cv2.IMREAD_UNCHANGED)
    if arr is None:
        raise IOError(f"Failed to read {fn}")
    if arr.ndim == 3 and arr.shape[2] == 3:
        arr = arr[:, :, ::-1]
    elif arr.ndim == 3 and arr.shape[2] == 4:
        arr = arr[:, :, [2, 1, 0, 3]]
    return np.ascontiguousarray(arr)


def write_native_file(fn, arr):
    """Inverse of read_native_file()"""
    if arr.ndim == 3 and arr.shape[2] == 3:
        arr = arr[:, :, ::-1]
    elif arr.ndim == 3 and arr.shape[2] == 4:
        arr = arr[:, :, [2, 1, 0, 3]]
    if not cv2.imwrite(fn, np.ascontiguousarray(arr)):
        raise IOError(f"Failed to write {fn}")


def read_high_depth(fn_in, fn_out):
    """
    Pixels of a >8 bit .tif / .png input that will be written to a .tif / .png
    None: use the legacy 8 bit PIL path (in memory, JPEG and 8 bit files)
    """
    if not fn_in or not fn_out:
        return None
    for fn in (fn_in, fn_out):
        if os.path.splitext(fn)[1].lower() not in NATIVE_EXTENSIONS:
            return None
    arr = read_native_file(fn_in)
    if arr.dtype == np.uint8:
        return None
    return arr


def file_input(image_in):
    """File name of an EtherealImageR that is only on the filesystem"""
    if getattr(image_in, "im", None) is not None:
        return None
    return getattr(image_in, "fn", None)


class IPPlugin:
    """
    Thread safe: no
    If you want to do multiple in parallel create multiple instances
    """
    # Native data handled by the normal per-frame plugin interface.
    # Flat field has its own queue and reporting path in SnapshotCSIP.
    native_kinds = ()

    def __init__(self,
                 log=None,
                 need_tmp_dir=False,
                 default_options={},
                 microscope=None):
        self.microscope = microscope
        # Set before anything that can raise so __del__ doesn't mask the error
        self.tmp_dir = None
        if not log:

            def log(s):
                print(s)

        self.verbose = False
        self.usc = config.get_usc()
        self.log = log
        self.default_options = default_options

        self.need_tmp_dir = need_tmp_dir
        if need_tmp_dir:
            self.create_tmp_dir()
        self.delete_tmp = True

    def __del__(self):
        if self.tmp_dir:
            self.tmp_dir.cleanup()
            self.tmp_dir = None

    def get_tmp_dir(self):
        assert self.tmp_dir
        return self.tmp_dir.name

    def create_tmp_dir(self):
        if self.tmp_dir:
            return
        self.tmp_dir = temp_file.TemporaryDirectory()

    def clear_tmp_dir(self):
        """
        Delete between runs
        """
        assert self.tmp_dir
        for filename in os.listdir(self.get_tmp_dir()):
            file_path = os.path.join(self.get_tmp_dir(), filename)
            if os.path.isfile(file_path) or os.path.islink(file_path):
                os.unlink(file_path)
            elif os.path.isdir(file_path):
                shutil.rmtree(file_path)

    def run(self, data_in, data_out, options={}):
        """
        Take images in from images_in and produce one or more images_out
        data_in: dictionary of input items
            simple plugin: a single key called "images" containing a list of EtherealImageR
        data_out: dictionary of output products
            simple plugin: a single key called "image" containing a an EtherealImageW
        """
        if self.tmp_dir:
            self.clear_tmp_dir()
        try:
            self._run(data_in, data_out, options=options)
        finally:
            if self.tmp_dir:
                self.clear_tmp_dir()
        self.carry_exif(data_in, data_out)

    # Output EXIF (exposure etc) describes the (first) input. Off for merges
    # where that would be wrong (ex: HDR)
    carries_exif = True

    def carry_exif(self, data_in, data_out):
        """
        Copy the input file's EXIF to an output file written without it
        (ex: OpenCV / enfuse writes). Best effort: never fails the run
        """
        image_out = data_out.get("image")
        if not self.carries_exif or image_out is None or image_out.want_im:
            return
        image_in = data_in.get("image")
        if image_in is None and data_in.get("images"):
            image_in = data_in["images"][0]
        fn_in = file_input(image_in) if image_in is not None else None
        fn_out = image_out.get_filename()
        if not fn_in or not fn_out or not os.path.exists(fn_out):
            return
        try:
            exif = exif_io.read_exif_bytes(fn_in)
            if exif and not exif_io.read_exif_bytes(fn_out):
                exif_io.embed_exif(fn_out, exif)
        except Exception as e:
            self.log(f"WARNING: {fn_out}: EXIF not copied: {e}")

    def _run(self, data_in, data_out, options={}):
        assert 0, "required"


class HDREnfusePlugin(IPPlugin):
    # Merged exposures: no single exposure to report
    carries_exif = False

    def __init__(self, log, default_options={}, microscope=None):
        super().__init__(log=log,
                         microscope=microscope,
                         default_options=default_options,
                         need_tmp_dir=True)
        self.enfuse = config.get_bc().enfuse_cli()

    def _run(self, data_in, data_out, options={}):
        assert self.enfuse, "Requires enfuse"
        ewf = options.get("ewf", "gaussian")
        best_effort = options.get("best_effort", False)
        out_fn = data_out["image"].get_filename()
        args = list(self.enfuse) + [
            "--output", out_fn, "--exposure-weight-function", ewf
        ]
        # 2023-10-25, quick experiment, didn't seem to work
        if 0 and ".tif" in out_fn:
            args.append("-d")
            args.append("16")
        for image_in in data_in["images"]:
            fn = image_in.get_filename()
            args.append(fn)
        self.log(" ".join(args))
        try:
            subprocess.check_call(args)
        except subprocess.CalledProcessError:
            if not best_effort:
                raise
            else:
                self.log("WARNING: ignoring exception")
                traceback.print_exc()


"""
luminance-hdr-cli -o lum.jpg -e '-2,0,+2' c005_r006_h00.jpg c005_r006_h01.jpg c005_r006_h02.jpg

The minimum EXIF tags for automated EV is something like:
-33434 (exposure time)
-34855 (ISO)
-33437 (f number)

luminance-hdr-cli --tmo ferradans --tmoFerRho 1.0 --tmoFerInvAlpha 0.5 -o out/out4.jpg *.jpg
"""


class HDRLuminancePlugin(IPPlugin):
    # Merged exposures: no single exposure to report
    carries_exif = False

    def __init__(self, log, default_options={}, microscope=None):
        super().__init__(log=log,
                         microscope=microscope,
                         default_options=default_options,
                         need_tmp_dir=True)

    def _run(self, data_in, data_out, options={}):
        out_fn = data_out["image"].get_filename()
        args = [
            "luminance-hdr-cli",
            "--tmo",
            "ferradans",
            "--tmoFerRho",
            "1.0",
            "--tmoFerInvAlpha",
            "0.5",
            "-o",
            out_fn,
        ]
        fns_in = [image_in.get_filename() for image_in in data_in["images"]]
        for fn in sorted(fns_in):
            args.append(fn)
        self.log(" ".join(args))
        p = subprocess.Popen(args,
                             stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE)
        output, error = p.communicate()
        if p.returncode != 0:
            self.log("")
            self.log("luminance-hdr-cli failed")
            self.log(f"{args}")
            self.log(f"{output}")
            self.log(f"{error}")
            raise subprocess.SubprocessError(
                f"luminance-hdr-cli failed w/ code {p.returncode}")


"""
Stack using enfuse
Currently skips align
"""


class StackEnfusePlugin(IPPlugin):
    def __init__(self, log, default_options={}, microscope=None):
        super().__init__(log=log,
                         microscope=microscope,
                         default_options=default_options,
                         need_tmp_dir=True)
        # X1 has "perfect" axes
        # Other systems have a lot of jitter
        self.align_xy = self.usc.ipp.get_plugin("stack-enfuse").get(
            "align_xy", False)
        env_align_xy = os.getenv("PYUSCOPE_ENFUSE_ALIGN_XY")
        if env_align_xy:
            self.align_xy = env_align_xy == "Y"
            self.log("StackEnfusePlugin: align_xy via environment: %s" %
                     (self.align_xy))
        self.align_zoom = self.usc.ipp.get_plugin("stack-enfuse").get(
            "align_zoom", False)
        env_align_zoom = os.getenv("PYUSCOPE_ENFUSE_ALIGN_ZOOM")
        if env_align_zoom:
            self.align_zoom = env_align_zoom == "Y"
            self.log("StackEnfusePlugin: align_zoom via environment: %s" %
                     (self.align_zoom))
        self.enfuse = config.get_bc().enfuse_cli()
        self.align_image_stack = config.get_bc().align_image_stack_cli()

    def _run(self, data_in, data_out, options={}):
        assert self.enfuse, "Requires enfuse"
        if self.align_xy or self.align_zoom:
            assert self.align_image_stack, "Requires align_image_stack"
        best_effort = options.get("best_effort", False)

        def check_call(args):
            try:
                subprocess.check_call(args)
            except subprocess.CalledProcessError:
                if not best_effort:
                    raise
                else:
                    self.log("WARNING: ignoring exception")
                    traceback.print_exc()

        # Stacking can fail to align features
        # Consider what to do such as filling in a patch image
        # from the middle of the stack
        """
        align_image_stack -m -a OUT $(ls)
        -m  Optimize field of view for all images, except for first. Useful for aligning focus stacks with slightly different magnification.
            might not apply but keep for now
       -a prefix
    
        enfuse --exposure-weight=0 --saturation-weight=0 --contrast-weight=1 --hard-mask --output=baseOpt1.tif OUT*.tif
        """
        """
        tmp_dir = "/tmp/process_scan"
        if os.path.exists(tmp_dir):
            shutil.rmtree(tmp_dir)
        os.mkdir(tmp_dir)
        """

        prefix = "aligned_"
        if self.align_xy or self.align_zoom:
            # Always output as .tif
            args = list(self.align_image_stack) + [
                # is there a reason to use -i vs -x -y?
                # -x -y is more explicit, let's do that for now
                "-l",
            ]
            if self.align_xy:
                args += ["-x", "-y"]
            if self.align_zoom:
                args += ["-m"]
            args += [
                "-v", "--use-given-order", "-a",
                os.path.join(self.get_tmp_dir(), prefix)
            ]
            for image_fn in sorted(
                [imr.get_filename() for imr in data_in["images"]]):
                args.append(image_fn)
            # self.log(" ".join(args))
            check_call(args)
        else:
            for imi, image_in in enumerate(data_in["images"]):
                fn_aligned = os.path.join(self.get_tmp_dir(),
                                          prefix + "%04u.tif" % imi)
                image_in.to_filename_tif(fn_aligned)

        out_fn = data_out["image"].get_filename()
        args = list(self.enfuse) + [
            "--exposure-weight=0", "--saturation-weight=0",
            "--contrast-weight=1", "--hard-mask", "--output=" + out_fn
        ]
        # 2023-10-25, quick experiment, didn't seem to work
        if 0 and ".tif" in out_fn:
            args.append("-d")
            args.append("16")
        for fn in sorted(
                glob.glob(os.path.join(self.get_tmp_dir(), prefix + "*"))):
            args.append(fn)
        # self.log(" ".join(args))
        check_call(args)

        if self.delete_tmp:
            # Remove old files
            # This can also confuse globbing to find extra tifs
            for fn in glob.glob(os.path.join(self.get_tmp_dir(),
                                             prefix + "*")):
                os.unlink(fn)


class StabilizationPlugin(IPPlugin):
    def __init__(self, log, default_options={}, microscope=None):
        super().__init__(log=log,
                         microscope=microscope,
                         default_options=default_options,
                         need_tmp_dir=True)

    @staticmethod
    def median(images_np):
        """Per sample median, rounded back to the input dtype"""
        # Works for both RGB (h, w, 3) and grayscale (h, w)
        image_stack = np.stack(images_np, axis=-1)
        median_array = np.median(image_stack, axis=-1)
        dtype = images_np[0].dtype
        if np.issubdtype(dtype, np.integer):
            info = np.iinfo(dtype)
            median_array = np.clip(np.rint(median_array), info.min, info.max)
        return median_array.astype(dtype)

    def _run(self, data_in, data_out, options={}):
        # https://stackoverflow.com/questions/34865765/finding-the-median-of-a-set-of-pictures-using-pil-and-numpy-gives-a-black-and-wh

        fns = [image_in.get_filename() for image_in in data_in["images"]]
        fn_out = data_out["image"].get_filename()
        first = read_high_depth(fns[0], fn_out)
        if first is not None:
            # >8 bit: keep the depth. OpenCV can't carry EXIF
            images_np = [first] + [read_native_file(fn) for fn in fns[1:]]
            write_native_file(fn_out, self.median(images_np))
            return

        images_np = []
        exif = None
        for fn in fns:
            with Image.open(fn) as im:
                image_matrix = np.array(im)
                if exif is None:
                    exif = im.info.get('exif')
            images_np.append(image_matrix)

        median_image = Image.fromarray(self.median(images_np))
        # Pillow's JPEG writer expects bytes and rejects an explicit None.
        kwargs = {"exif": exif} if exif else {}
        median_image.save(fn_out, quality=90, **kwargs)


"""
Correct uneven illumination using a flat field mask
"""


class CorrectFF1Plugin(IPPlugin):
    def __init__(self, log, default_options={}, microscope=None):
        super().__init__(log=log,
                         microscope=microscope,
                         default_options=default_options,
                         need_tmp_dir=True)
        # Plugin is always registered
        # Maybe should have a mechanism to exclude if it can't actually run?
        self.tables = None
        # Tables matched to an image, see _tables_for()
        self._matched_key = None
        self._matched = None
        # Last exposure warned about
        self._exposure_warned = None
        # Last (tables, active) response warned about
        self._response_warned = None
        try:
            self.tables = self.usc.imager.illumination_tables()
        except Exception:
            self.tables = None

    def _match_geometry(self, tables, size):
        """
        Tables are measured at full frame (flipped like the frames) but the
        image may be cropped and / or already scaled (ex: scan post processing)
        """
        if tables.size == size:
            return tables
        imager = self.usc.imager
        flip = imager.frames_flip_method()
        crop = imager.crop_tblr()
        ret = tables
        if crop and ret.size == cropmod.transform_wh(imager.raw_wh(), flip):
            ret = ret.cropped(cropmod.transform_tblr(crop, flip))
        if ret.size == size:
            return ret
        same_view = (cropmod.transform_wh(imager.cropped_wh(), flip),
                     cropmod.transform_wh(imager.final_wh(), flip))
        if ret.size in same_view and size in same_view:
            return ret.resized(size)
        return None

    def _tables_for(self, tables, size, shape, full_scale):
        """
        tables matching an array of shape, None if they can't be matched
        size: (w, h)
        """
        imager = self.usc.imager
        try:
            key = (tables, size, shape, full_scale, imager.raw_wh(),
                   str(imager.crop_tblr()), imager.frames_flip_method())
            if self._matched_key != key:
                ret = self._match_geometry(tables, size)
                if ret is not None:
                    ret = ret.for_image(shape, full_scale)
                self._matched_key = key
                self._matched = ret
        except Exception as e:
            self.log(f"WARNING: failed to match flat field to image: {e}")
            return None
        return self._matched

    def _check_exposure(self, tables, capim):
        """Dark current scales with exposure. Warn once per exposure"""
        try:
            want = tables.meta.get("dark_exposure")
            have = capim.exposure()
            if not want or not have or 0.5 <= have / want <= 2.0:
                return
        except Exception:
            return
        if self._exposure_warned != (want, have):
            self._exposure_warned = (want, have)
            self.log(f"WARNING: dark frame was measured at exposure {want} "
                     f"but image is at {have}: consider re-running Dark frame")

    def _check_response(self, tables):
        """
        A linear gain map only means something with the response it was
        measured with, which the tables carry: keep using it. Warn once if
        the active calibration has moved on
        """
        if not tables.meta.get("linear"):
            return
        try:
            entry = self.usc.imager.response_entry()
        except Exception:
            return
        want = tables.meta.get("response_measured_at")
        have = entry.measured_at if entry is not None else None
        if have == want or self._response_warned == (want, have):
            return
        self._response_warned = (want, have)
        self.log("WARNING: flat field was measured with a different exposure "
                 "response than the active one (%s): using its own. Consider "
                 "re-running Flat field" %
                 ("none" if have is None else have, ))

    def _correct(self, im, capim):
        """
        Returns the corrected image, None if the calibration can't be applied
        Native depth data, if any, is what gets saved for .tif / .png: the
        image is made from the corrected data so that they can't disagree
        """
        data = getattr(capim, "data", None)
        if data is None:
            arr = np.array(im.convert("RGB"))
            tables = self._tables_for(self.tables, im.size, arr.shape, 255.0)
            if tables is None:
                return None
            return Image.fromarray(tables.apply(arr))
        tables = self._tables_for(self.tables, im.size, data.shape,
                                  frame_full_scale(data))
        if tables is None:
            return None
        capim.data = tables.apply(data)
        return Image.fromarray(
            pixel_format.to_rgb8(capim.data,
                                 capim.pixel_format,
                                 bayer_pattern=capim.bayer_pattern))

    def _run_array(self, arr, fn_out, data_out):
        """Flat field a file's native depth pixels (RGB order)"""
        try:
            self.tables = self.usc.imager.illumination_tables()
        except Exception:
            self.tables = None
        tables = None
        if self.tables is None:
            self.log("WARNING: flat field calibration missing: skipping "
                     "flat field correction")
        else:
            self._check_response(self.tables)
            size = (arr.shape[1], arr.shape[0])
            tables = self._tables_for(self.tables, size, arr.shape,
                                      frame_full_scale(arr))
            if tables is None:
                self.log("WARNING: flat field size %uw x %uh doesn't match "
                         "image %uw x %uh: skipping flat field correction" %
                         (self.tables.size[0], self.tables.size[1], size[0],
                          size[1]))
        if tables is not None:
            arr = tables.apply(arr)
            data_out["applied"] = True
        write_native_file(fn_out, arr)

    def _run(self, data_in, data_out, options={}):
        self.verbose and self.log("FF1: run")

        # Lets the caller know if the image was really corrected
        data_out["applied"] = False
        image_in = data_in["image"]
        capim = options.get("captured_image")
        fn_out = data_out["image"].get_filename()
        # Directory processing of a >8 bit file: correct at file depth
        arr = None
        if capim is None:
            arr = read_high_depth(file_input(image_in), fn_out)
        if arr is not None:
            self._run_array(arr, fn_out, data_out)
            return
        im = image_in.to_mutable_im()

        # Objective / resolution / calibration may have changed (cached by file)
        try:
            self.tables = self.usc.imager.illumination_tables()
        except Exception:
            self.tables = None
        if self.tables is None:
            self.log("WARNING: flat field calibration missing: skipping "
                     "flat field correction")
            im.save(data_out["image"].get_filename(), quality=90)
            return
        self._check_response(self.tables)
        final_im = self._correct(im, capim)
        if final_im is None:
            self.log(
                "WARNING: flat field size %uw x %uh doesn't match image "
                "%uw x %uh: skipping flat field correction (re-run Flat "
                "field)" % (self.tables.size[0], self.tables.size[1],
                            im.width, im.height))
            im.save(data_out["image"].get_filename(), quality=90)
            return
        if capim is not None:
            self._check_exposure(self.tables, capim)
        final_im.save(data_out["image"].get_filename(), quality=90)
        data_out["applied"] = True


"""
Software white balance and gain
Per-channel gains from the white balance calibration times a scalar gain
"""


class CorrectWhiteBalancePlugin(IPPlugin):
    native_kinds = ("rgb", "gray", "raw")

    def __init__(self, log, default_options={}, microscope=None):
        super().__init__(log=log,
                         microscope=microscope,
                         default_options=default_options)

    def _run(self, data_in, data_out, options={}):
        gains = options.get("color_gains")
        if gains is None:
            gains = effective_gains(self.usc.imager.white_balance_gains(),
                                    self.usc.imager.software_gain())
        fn_out = data_out["image"].get_filename()
        capim = native_capim(options, kinds=self.native_kinds)
        if capim is None:
            arr = read_high_depth(file_input(data_in["image"]), fn_out)
            if arr is not None:
                write_native_file(fn_out, apply_gains(arr, gains))
                return
        im = data_in["image"].to_mutable_im()
        final_im = apply_gains_pil(im, gains)
        final_im.save(fn_out, quality=90)
        if capim is not None:
            self._run_native(capim, gains, options, data_out)

    def _run_native(self, capim, gains, options, data_out):
        data_out["native"] = True
        data_out["native_applied"] = None
        if capim.native_kind() == "rgb":
            if gains is not None:
                capim.data = apply_gains(capim.data, gains)
                data_out["native_applied"] = "correct-wb"
            return
        # Gray or raw mosaic: can't balance, only scale
        gain = options.get("software_gain")
        if gain is None:
            gain = self.usc.imager.software_gain()
        if gain != 1.0:
            capim.data = apply_gains(capim.data, [gain] * 3)
            data_out["native_applied"] = "software-gain"


"""
Sharpen image using a kernel

2023-08-20
This "seemed about right" for 20x
It's not particularly tuned
In general I see shadows going further so shrug maybe should be bigger?

Originally written as a 5x4 kernel by missing commas (ex: -0.50 - 0.25)
The row comments give the intended off center sums: each row was intended
as 5 taps. Symmetric 5x5, DC gain 1 (same as before), centered on 15
"""
SHARP1_KERNEL = np.array([
    [-0.25, -0.50, -0.50, -0.50, -0.25],  # -2
    [-0.50, -0.75, -1.00, -0.75, -0.50],  # -3.5
    [-0.50, -1.00, 15.00, -1.00, -0.50],  # -3.0
    [-0.50, -0.75, -1.00, -0.75, -0.50],  # -3.5
    [-0.25, -0.50, -0.50, -0.50, -0.25],  # -2
])


def sharpen(arr, kernel=SHARP1_KERNEL):
    """
    Filter each channel with kernel, returning the input dtype
    Integer samples are rounded and clipped to the dtype range
    Borders are reflected (OpenCV default)
    """
    return cv2.filter2D(arr, -1, kernel)


class CorrectSharp1Plugin(IPPlugin):
    native_kinds = ("rgb", "gray")

    def __init__(self, log, default_options={}, microscope=None):
        self.kernel = None
        super().__init__(log=log,
                         microscope=microscope,
                         default_options=default_options,
                         need_tmp_dir=True)
        self.kernel = SHARP1_KERNEL

    def _run(self, data_in, data_out, options={}):
        assert self.kernel is not None

        self.verbose and self.log("SHARP1: run")
        fn_out = data_out["image"].get_filename()
        capim = native_capim(options, kinds=self.native_kinds)
        if capim is None:
            arr = read_high_depth(file_input(data_in["image"]), fn_out)
            if arr is not None:
                write_native_file(fn_out, sharpen(arr, self.kernel))
                return
        pil_im = data_in["image"].to_im()
        cv_im = np.array(pil_im.convert('RGB'))[:, :, ::-1].copy()
        result = sharpen(cv_im, self.kernel)
        cv2.imwrite(fn_out, result, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
        # Raw mosaics aren't sharpened: neighbors are different colors
        if capim is not None:
            capim.data = sharpen(capim.data, self.kernel)
            data_out["native"] = True
            data_out["native_applied"] = "correct-sharp1"


"""
VM1 correction plugin, type 1
VM1 has significant spread on blue
Work around this by:
-sharpen blue
-bias image towards red / blue
"""


class CorrectVM1V1Plugin(IPPlugin):
    def __init__(self, log, default_options={}, microscope=None):
        self.kernel = None
        super().__init__(log=log,
                         microscope=microscope,
                         default_options=default_options,
                         need_tmp_dir=True)
        psf_test = [
            1.000,
            2**-3,
            2**-3,
            2**-3,
            2**-3,
            2**-3,
            2**-3,
            2**-4,
            2**-4,
            2**-4,
            2**-4,
            2**-4,
            2**-4,
            2**-5,
            2**-5,
            2**-5,
        ]
        self.kernel = self.psf_to_kernel(psf_test, 9)

    def psf_to_kernel(self, psf, size):
        scalar = 1

        assert size % 2 == 1
        kernel = np.zeros((size, size), dtype=float)
        center = size // 2
        for dx in range(size // 2 + 1):
            for dy in range(size // 2 + 1):
                # print("dx", dx, "dy", dy)
                if dx == 0 or dy == 0:
                    val = -psf[(dx + dy) * scalar]
                # Interpolate
                else:
                    dist = (dx * dx + dy * dy)**0.5 * scalar
                    assert dist >= 1
                    dist1 = int(math.ceil(dist))
                    frac1 = 1.0 - (dist1 - dist)
                    dist0 = dist1 - 1
                    frac0 = 1.0 - frac1
                    val = -(psf[dist0] * frac0 + psf[dist1] * frac1)

                kernel[center + dx][center + dy] = val
                kernel[center + dx][center - dy] = val
                kernel[center - dx][center + dy] = val
                kernel[center - dx][center - dy] = val
        # Center should be weight to make a single positive image
        kernel[center][center] = 0
        kernel[center][center] = -sum(sum(kernel)) + 1
        return kernel

    def _run(self, data_in, data_out, options={}):
        assert self.kernel is not None

        self.verbose and print("VM1-1: run")
        pil_im = data_in["image"].to_im()
        cv_im = np.array(pil_im.convert('RGB'))[:, :, ::-1].copy()

        b, g, r = cv2.split(cv_im)
        corrected_b = b

        # Otherwise getting wrapping...
        b = (np.rint(corrected_b)).astype(float)

        self.verbose and print("kernel sum", sum(sum(self.kernel)))
        self.verbose and print("Running kernel")
        corrected_b = cv2.filter2D(b, -1, self.kernel)
        self.verbose and print("Scaling")
        corrected_b = np.matrix.round(corrected_b * 0.5 + r * 0.25 + g * 0.25)

        corrected_b = np.minimum(corrected_b, 255)
        corrected_b = np.maximum(corrected_b, 0)
        corrected_b = (np.rint(corrected_b)).astype(np.uint8)
        self.verbose and print("size", len(corrected_b), len(corrected_b[0]),
                               corrected_b[0][0].dtype)

        merged = cv2.merge([corrected_b, g, r])
        cv2.imwrite(data_out["image"].get_filename(), merged,
                    [int(cv2.IMWRITE_JPEG_QUALITY), 90])


def text_wh(draw, text, font):
    """
    Pillow 10 removed ImageDraw.textsize() / ImageFont.getsize()
    textbbox() is available since Pillow 8.0
    """
    left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
    return right - left, bottom - top


def append_band(data, band_im):
    """
    Append an 8 bit PIL band below native data
    Values are widened so they come back out exactly from to_rgb8()
    """
    band = np.array(band_im.convert("RGB" if data.ndim == 3 else "L"))
    if data.dtype == np.uint16:
        band = band.astype(np.uint16) * 257
    else:
        band = band.astype(data.dtype)
    return np.concatenate([data, band], axis=0)


def nice_scalebar_um(target_um):
    """
    Pick the "round" scalebar length (1, 2, 5 x 10^n um) closest to target_um
    Closest is judged on a log scale so the result is within
    about 0.63x to 1.6x of the target
    """
    assert target_um > 0
    exp = math.floor(math.log10(target_um))
    candidates = [mant * 10**exp for mant in (1, 2, 5, 10)]
    return min(candidates,
               key=lambda val: abs(math.log10(val) - math.log10(target_um)))


class AnnotateScalebarPlugin(IPPlugin):
    """
    Adds a black band at the bottom of the image containing a scalebar
    Scalebar length is snapped to a round value (ex: 200 um, 0.5 mm)
    """
    # Scalebar is the round value closest to this fraction of image width
    SCALEBAR_WIDTH_FRACTION = 0.15
    # Text to display next to the scalebar. Can be overridden by:
    # microscope.j5 ipp.plugins.annotate-scalebar.text
    # per call options["text"]
    DEFAULT_TEXT = "Labsmore.com"

    native_kinds = ("rgb", "gray")

    def __init__(self, log, default_options={}, microscope=None):
        super().__init__(log=log,
                         microscope=microscope,
                         default_options=default_options,
                         need_tmp_dir=True)
        pconfig = self.usc.ipp.get_plugin("annotate-scalebar")
        self.text = pconfig.get("text", self.DEFAULT_TEXT)
        self.font_path = pconfig.get("font", None)
        if self.font_path is None:
            # Development checkout: fonts/ at project root
            project_path = Path(__file__).resolve().parents[2]
            self.font_path = str(project_path / "fonts" / "Roboto" /
                                 "Roboto-Regular.ttf")
        if not Path(self.font_path).is_file():
            # Plugins are always constructed (get_plugins()) even if unused
            # Don't take down the whole image processing pipeline over a font
            # ex: installed as a package w/o the fonts dir
            self.log(
                f"WARNING: scalebar font {self.font_path} not found, using default font"
            )
            self.font_path = None

    def get_font(self, size):
        if self.font_path:
            return ImageFont.truetype(self.font_path, size)
        try:
            # Pillow >= 10.1: scalable default font
            return ImageFont.load_default(size=size)
        except TypeError:
            return ImageFont.load_default()

    def _run(self, data_in, data_out, options={}):
        pil_im = data_in["image"].to_im()
        if pil_im.mode != "RGB":
            pil_im = pil_im.convert("RGB")
        width, original_height = pil_im.size
        text = options.get("text", self.text)

        scalebar_x_start = int(width * 0.05)
        scalebar_y_start = int(width * 0.01)
        short_line_length = int(width * 0.025)
        # width=0 draws nothing
        line_width = max(1, int(width * 0.005))
        black_rectangle_height = scalebar_height(original_height)
        # Scale font with the band it needs to fit in
        font_size = max(10, int(black_rectangle_height * 0.25))
        additional_text_distance_from_scalebar = font_size

        # TODO: indicate how well calibrated the system is
        um_per_pixel = float(
            options.get("objective_config", {}).get("um_per_pixel", "0"))
        if um_per_pixel > 0.0:
            scalebar_um = nice_scalebar_um(width *
                                           self.SCALEBAR_WIDTH_FRACTION *
                                           um_per_pixel)
            scalebar_length = int(round(scalebar_um / um_per_pixel))
            scale_text = format_mm_3dec(scalebar_um / 1000)
        else:
            scalebar_length = int(width * self.SCALEBAR_WIDTH_FRACTION)
            scale_text = "Missing calibration"
        self.verbose and self.log(
            f"scalebar: um_per_pixel {um_per_pixel}, length {scalebar_length} px => {scale_text}"
        )

        new_image_height = original_height + black_rectangle_height
        modified_image = Image.new("RGB", (width, new_image_height),
                                   color="black")
        modified_image.paste(pil_im, (0, 0))

        draw = ImageDraw.Draw(modified_image)
        font = self.get_font(font_size)
        scalebar_y = new_image_height - black_rectangle_height // 2

        def draw_bar():
            draw.line([
                scalebar_x_start, scalebar_y, scalebar_x_start +
                scalebar_length, scalebar_y
            ],
                      fill="white",
                      width=line_width)
            draw.line([
                scalebar_x_start, scalebar_y - short_line_length,
                scalebar_x_start, scalebar_y + short_line_length
            ],
                      fill="white",
                      width=line_width)
            draw.line([
                scalebar_x_start + scalebar_length,
                scalebar_y - short_line_length,
                scalebar_x_start + scalebar_length,
                scalebar_y + short_line_length
            ],
                      fill="white",
                      width=line_width)

        def draw_scale_text():
            scale_text_width, scale_text_height = text_wh(
                draw, scale_text, font)
            # Centered over the bar, but don't run off the left edge
            scale_text_position = (
                max(
                    line_width, scalebar_x_start +
                    (scalebar_length - scale_text_width) // 2),
                scalebar_y - int(scale_text_height * 1.2) - scalebar_y_start)
            draw.text(scale_text_position, scale_text, font=font, fill="white")

        def draw_text():
            if not text:
                return
            _text_width, text_height = text_wh(draw, text, font)
            additional_text_position = (
                scalebar_x_start + scalebar_length +
                additional_text_distance_from_scalebar,
                scalebar_y - text_height // 2)
            draw.text(additional_text_position, text, font=font, fill="white")

        draw_bar()
        draw_scale_text()
        draw_text()

        modified_image.save(data_out["image"].get_filename(), quality=90)

        # Native data gets the same band, rendered in 8 bit and widened
        capim = native_capim(options, kinds=self.native_kinds)
        if capim is not None and capim.data.shape[:2] == (original_height,
                                                          width):
            band = modified_image.crop(
                (0, original_height, width, new_image_height))
            capim.data = append_band(capim.data, band)
            data_out["native"] = True
            data_out["native_applied"] = "annotate-scalebar"


def get_plugin_ctors():
    # They import IPPlugin from here
    from uscope.imagep.shinestacker import StackShineStackerPlugin

    return {
        "stack-enfuse": StackEnfusePlugin,
        "stack-shinestacker": StackShineStackerPlugin,
        "hdr-enfuse": HDREnfusePlugin,
        "hdr-luminance": HDRLuminancePlugin,
        "stabilization": StabilizationPlugin,
        "correct-ff1": CorrectFF1Plugin,
        "correct-illumination": CorrectFF1Plugin,
        "correct-sharp1": CorrectSharp1Plugin,
        "correct-wb": CorrectWhiteBalancePlugin,
        "correct-vm1v1": CorrectVM1V1Plugin,
        "annotate-scalebar": AnnotateScalebarPlugin,
    }


def get_plugins(log=None, microscope=None):
    return {
        k: v(log=log, microscope=microscope)
        for k, v in get_plugin_ctors().items()
    }
