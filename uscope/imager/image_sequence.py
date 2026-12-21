import os
from PIL import Image
from uscope.imager import pixel_format as pixel_format_mod
from uscope.imager import exif_io
"""
PIL im objects are core
However EXIF and stuff isn't written until end in some API contexts
"""

# Formats written from native depth data when present
NATIVE_EXTENSIONS = (".png", ".tif", ".tiff")


class CapturedImage:
    """
    image: 8 bit RGB PIL image. Always present so legacy consumers work
    data: optional numpy array holding the native depth / raw pixels when the
        capture pixel format is something other than 8 bit RGB
        ex: (h, w, 3) uint16 for 16 bit RGB, (h, w) uint16 for 16 bit sensor raw
    pixel_format: gstreamer format name the frame was captured as (ex: "RGB", "GRAY16_LE")
    bit_depth: significant bits per sample in data (ex: 12). None if unknown
    bayer_pattern: ex "RGGB" for raw captures from a color camera

    Native data conventions (see native_kind())
    -Channel order is RGB (written as BGR by OpenCV, read back the same way)
    -16 bit samples are left (MSB) aligned at any sensor bit depth
    -"rgb" / "gray" data is processed: it is authoritative for .png / .tif and
     image (the preview) is derived from it after processing
    -"raw" data is sensor data (bayer mosaic or unknown CFA). It is never
     resampled or annotated, so a .png / .tif is an intentional raw export
     which may not match the preview. meta["native"] records what was applied
    """
    def __init__(self,
                 image,
                 meta=None,
                 exif_bytes=None,
                 microscope=None,
                 data=None,
                 pixel_format=None,
                 bit_depth=None,
                 bayer_pattern=None):
        self.image = image
        self.meta = meta
        self.exif_bytes = exif_bytes
        self.microscope = microscope
        self.data = data
        self.pixel_format = pixel_format
        self.bit_depth = bit_depth
        self.bayer_pattern = bayer_pattern

    def has_data(self):
        """
        True if there is native depth data beyond the 8 bit RGB image
        """
        return self.data is not None

    def native_kind(self):
        """
        None: no native data
        "rgb": (h, w, 3) processed color
        "gray": (h, w) processed monochrome
        "raw": (h, w) sensor data: bayer mosaic, or a raw pixel format whose
            CFA is unknown. Treated conservatively so a mosaic isn't corrupted
        """
        if self.data is None:
            return None
        if self.data.ndim == 3:
            return "rgb"
        if self.bayer_pattern:
            return "raw"
        if (pixel_format_mod.is_valid(self.pixel_format)
                and pixel_format_mod.is_raw(self.pixel_format)):
            return "raw"
        return "gray"

    def refresh_image(self):
        """
        Derive the 8 bit preview from processed native data
        Raw data is left alone: the preview may have had operations the
        mosaic can't (ex: scaling)
        """
        if self.native_kind() in ("rgb", "gray"):
            self.image = Image.fromarray(
                pixel_format_mod.to_rgb8(self.data,
                                         self.pixel_format,
                                         bayer_pattern=self.bayer_pattern))
        return self.image

    def native_mismatch(self):
        """
        Reason processed native data can't stand in for the preview, else None
        """
        kind = self.native_kind()
        if kind not in ("rgb", "gray"):
            return None
        skipped = (self.meta or {}).get("native", {}).get("skipped")
        if skipped:
            return "unsupported native processing: " + ", ".join(skipped)
        h, w = self.data.shape[:2]
        if (w, h) != tuple(self.image.size):
            return "native %uw x %uh but image %uw x %uh" % (
                w, h, self.image.size[0], self.image.size[1])
        if kind == "rgb" and self.data.shape[2] != 3:
            return "native data has %u channels" % (self.data.shape[2], )
        return None

    def save(self, fn, **kwargs):
        """
        Save the image
        If native depth data is present and the format supports it
        (.png, .tif, .tiff) the full depth data is written
        Otherwise the 8 bit RGB image is written

        Native writes go through OpenCV. EXIF is added afterwards
        meta["save_info"] records what was actually written
        """
        info = {"source": "image", "exif": self.exif_bytes is not None}
        ext = os.path.splitext(fn)[1].lower() if isinstance(
            fn, (str, os.PathLike)) else ""
        if self.data is not None and ext in NATIVE_EXTENSIONS:
            reason = self.native_mismatch()
            if reason:
                raise ValueError(f"Cannot save native image {fn}: {reason}")
            self._save_data(fn)
            exif_io.embed_exif(fn, self.exif_bytes)
            info = {
                "source": "native",
                "kind": self.native_kind(),
                "dtype": str(self.data.dtype),
                "exif": self.exif_bytes is not None,
            }
            self.set_meta_kv("save_info", info)
            return
        if self.exif_bytes is not None:
            kwargs["exif"] = self.exif_bytes
        self.image.save(fn, **kwargs)
        self.set_meta_kv("save_info", info)

    def _save_data(self, fn):
        import cv2
        data = self.data
        if data.ndim == 3:
            # OpenCV wants BGR
            data = data[:, :, ::-1]
        if not cv2.imwrite(fn, data):
            raise IOError(f"Failed to write {fn}")

    def set_meta(self, meta):
        self.meta = meta

    def set_meta_kv(self, k, v):
        if self.meta is None:
            self.meta = {}
        self.meta[k] = v

    def set_exif_bytes(self, exif_bytes):
        # FIXME: maybe better to compute on the fly
        self.exif_bytes = exif_bytes

    def exposure(self):
        # FIXME: maybe better to compute on the fly
        # return self.meta["exposure"]
        return self.microscope.imager.captured_image_exposure(self)

    @staticmethod
    def load(fn, microscope=None):
        # Historically took a glob() result
        if isinstance(fn, (list, tuple)):
            assert len(fn) == 1, fn
            fn = fn[0]
        with open(fn, "rb") as f:
            im_out = Image.open(f)
            im_out.load()
            return CapturedImage(image=im_out, microscope=microscope)


"""
One or more images intended to composite into a single output image snapshot

Can include:
-Single image
-Stack
-HDR image series
"""

# ended up going a different architecture
# may revisit later
'''
class ImageSequence:
    def __init__(self,
                 captured_images=None,
                 captured_image=None,
                 n_expected=None,
                 hdr=False,
                 stack=False,
                 meta=None):
        type_ = None
        if captured_image is not None:
            assert captured_images is None
            type_ = "single"
            images = [captured_image]
        elif hdr:
            type_ = "hdr"
        elif stack:
            type_ = "stack"
        assert images is not None or n_expected is not None
        if self.n_expected is not None and images is not None:
            captured_images = []
        self._captured_images = captured_images
        self.n_expected = n_expected
        assert type_ in ("single", "hdr", "stack")
        self._type = type_
        self.meta = meta

        self._all_images_event = threading.Event()
        if self.have_all_images():
            self._all_images_event.set()

    def type_(self):
        return self._type

    def is_hdr(self):
        return self.type == "hdr"

    def is_stack(self):
        return self.type == "stack"

    def have_all_images(self):
        if self.n_expected is None:
            return True
        return len(self.captured_images) == self.n_expected

    def wait_all_images(self, timeout=None):
        if timeout is None:
            # TODO: get a better estimate from somewhere
            timeout = self.n_expected * 1.2
        self._all_images_event.wait(timeout=timeout)

    def add_captured_image(self, captured_image, meta={}):
        if self.n_expected is not None:
            assert self.n_expected < len(self.captured_images)

        self._captured_image.append(captured_image)
        if self.have_all_images():
            self._all_images.set()

    def captured_images(self):
        assert self.have_all_images()
        return self._images

    def captured_image(self):
        assert self.have_all_images()
        assert len(self._images) == 1
        return self._images[0]

    def image(self):
        """
        Return PIL object for a single / simple capture
        """
        return self.captured_image().image()
'''
