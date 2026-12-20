from uscope.imager.plugins.aplugin import GstImagerPlugin
from .properties import V4L2GstProperties
from . import encoding as encoding_mod
from .encoding import EncodingSelector
from uscope.v4l2_util import find_device, list_devices
from uscope.imager.camera_check import CameraNotFound, not_found_message
from uscope.imager.plugins.gst_toupcamsrc.resolution import ResolutionSelector

import os
import gi
import cv2
import numpy as np
from PIL import Image

DEFAULT_V4L2_DEVICE = "/dev/video0"

gi.require_version('Gst', '1.0')
gi.require_version('GstBase', '1.0')
gi.require_version('GstVideo', '1.0')

from gi.repository import Gst

Gst.init(None)


def have_v4l2_camera():
    # FIXME: more proper check
    return os.path.exists("/dev/video0")


def describe_v4l2_devices():
    devices = list_devices()
    if not devices:
        return "No v4l2 video devices (/dev/video*) found"
    return "v4l2 video devices found:\n" + "\n".join(
        f"  {device}: {card}" for device, card in devices)


class V4L2ResolutionSelector(ResolutionSelector):
    """
    microscope.j5 native_width / height (scale reference) beat the largest
    mode the camera lists
    """
    def _keep_native(self, imagerj, func):
        native = (imagerj.get("native_width"), imagerj.get("native_height"))
        func()
        if None not in native:
            imagerj["native_width"], imagerj["native_height"] = native

    def configure(self, *args, **kwargs):
        self._keep_native(self.usc_imager.j,
                          lambda: super(V4L2ResolutionSelector, self).
                          configure(*args, **kwargs))

    def apply(self, imagerj, r):
        """
        r may also carry the requested "encoding" (see EncodingSelector)
        """
        self._keep_native(
            imagerj,
            lambda: super(V4L2ResolutionSelector, self).apply(imagerj, r))
        if r.get("encoding") is not None:
            imagerj["v4l2_encoding"] = r["encoding"]


class Plugin(GstImagerPlugin):
    def name(self):
        return "gst-v4l2src"

    def source_name(self):
        return "v4l2src"

    def get_properties(self):
        return V4L2GstProperties(self.session, plugin=self)

    def device(self, verbose=True):
        """
        /dev/video* of the configured camera
        imager.source_properties.device if set, else first imager.v4l2_name match
        """
        device = self.session.usc.imager.source_properties().get("device")
        if device:
            return device
        # TODO: scrape info one way or the other to identify preferred device
        name = self.session.usc.imager.v4l2_name()
        if not name:
            return DEFAULT_V4L2_DEVICE
        try:
            device = find_device(name)
        except Exception:
            microscope = self.session.microscope
            raise CameraNotFound(
                not_found_message(
                    microscope.name,
                    getattr(microscope, "config_reason", "unknown"),
                    self.name(), f"Config expects v4l2 camera '{name}'.\n" +
                    describe_v4l2_devices())) from None
        if verbose:
            print(f"Camera '{name}': selected {device}")
        return device

    def get_gst_source(self, name=None):
        source = Gst.ElementFactory.make('v4l2src', name)
        assert source is not None
        source.set_property("device", self.device())
        return source

    def probe_resolutions(self):
        """
        Frame sizes the camera offers uncompressed (video/x-raw) and / or as
        MJPEG (image/jpeg), largest first
        Returns {"serial": None, "resolutions": [{"esize", "width", "height", "encodings"}]}
        encodings: see EncodingSelector, preferred first
        """
        from uscope.imager.plugins.gst_toupcamsrc.resolution import (
            CameraNotFound as ResolutionNotFound)
        try:
            device = self.device(verbose=False)
        except CameraNotFound as e:
            raise ResolutionNotFound(str(e))
        source = Gst.ElementFactory.make("v4l2src")
        source.set_property("device", device)
        # READY opens the device without streaming
        if source.set_state(
                Gst.State.READY) == Gst.StateChangeReturn.FAILURE:
            source.set_state(Gst.State.NULL)
            raise ResolutionNotFound(f"v4l2 probe: couldn't open {device}")
        try:
            caps = source.get_static_pad("src").query_caps(None)
        finally:
            source.set_state(Gst.State.NULL)
        sizes = {}
        for i in range(caps.get_size()):
            s = caps.get_structure(i)
            encoding = encoding_mod.CAPS_ENCODINGS.get(s.get_name())
            if encoding is None:
                continue
            okw, w = s.get_int("width")
            okh, h = s.get_int("height")
            # Ranges (stepwise devices) aren't listed
            if okw and okh:
                sizes.setdefault((w, h), set()).add(encoding)
        if not sizes:
            raise ResolutionNotFound(
                f"v4l2 probe: no raw or MJPEG resolutions on {device}")
        resolutions = []
        for w, h in sorted(sizes, key=lambda wh: -wh[0] * wh[1]):
            resolutions.append({
                "esize": None,
                "width": w,
                "height": h,
                "encodings":
                [e for e in encoding_mod.ENCODINGS if e in sizes[(w, h)]],
            })
        return {"serial": None, "resolutions": resolutions}

    def configure_resolution(self, log=None):
        from uscope.imager.plugins.gst_toupcamsrc.resolution import (
            CameraNotFound as ResolutionNotFound)
        log = log or print
        microscope = self.session.microscope
        selector = V4L2ResolutionSelector(
            microscope.usc.imager,
            cache_fn=microscope.usc.bc.argus_cache_fn(),
            model_serial_string=microscope.model_serial_string(),
            log=log)
        try:
            selector.configure(probe_func=self.probe_resolutions,
                               max_esize_func=lambda: None)
        except ValueError as e:
            # Ex: microscope.j5 size the camera doesn't list: keep it fixed
            log(f"WARNING: {e}. Camera resolution can't be changed")

            def no_probe():
                raise ResolutionNotFound("not probed")

            selector.configure(probe_func=no_probe,
                               max_esize_func=lambda: None)
        self._resolution_selector = selector
        encoding = EncodingSelector(
            microscope.usc.imager,
            cache_fn=microscope.usc.bc.argus_cache_fn(),
            model_serial_string=microscope.model_serial_string(),
            log=log)
        encoding.configure(selector.resolutions)
        self._encoding_selector = encoding

    def resolution_selector(self):
        return getattr(self, "_resolution_selector", None)

    def encoding_selector(self):
        return getattr(self, "_encoding_selector", None)

    def get_gst_decoder(self):
        """
        MJPEG: decode to YUY2, the format of uncompressed captures
        (see gst_decode_image())
        """
        selector = self.encoding_selector()
        if selector is None:
            return []
        active = selector.active()
        how = selector.how()
        raw_w, raw_h = self.session.usc.imager.raw_wh()
        if how == "fallback":
            print("WARNING: camera doesn't offer %s at %ux%u" %
                  (encoding_mod.label(selector.requested()), raw_w, raw_h))
        print("Camera stream: %s %ux%u (%s)" %
              (encoding_mod.label(active), raw_w, raw_h, how))
        if active != "mjpeg":
            return []
        ret = []
        for factory, caps in (
            ("capsfilter", "image/jpeg,width=%u,height=%u" % (raw_w, raw_h)),
            ("jpegdec", None),
            ("videoconvert", None),
            ("capsfilter", "video/x-raw,format=YUY2"),
        ):
            element = Gst.ElementFactory.make(factory)
            assert element is not None, (
                f"gstreamer element {factory} not found (install gstreamer1.0-plugins-good)"
            )
            if caps:
                element.props.caps = Gst.Caps(caps)
            ret.append(element)
        return ret

    def camera_not_found_detail(self, source):
        device = source.get_property("device")
        return f"Could not open {device}.\n" + describe_v4l2_devices()

    def probe_camera(self, source):
        return {
            "device": source.get_property("device"),
            "card": source.get_property("device-name"),
        }

    def detect_sources(self):
        print("FIXME")
        return []
        '''
        # Fallback to generic gst-v4l2 if there is an unknown camera
        if glob.glob("/dev/video*"):
            verbose and print("ADS: found /dev/video device")
            return "gst-v4l2src"
        '''

    def gst_decode_image(self, image_dict):
        buf = image_dict["bytes"]
        width = image_dict["width"]
        height = image_dict["height"]

        w = width
        h = height
        shape = (h, w, 2)
        yuv = np.frombuffer(buf, dtype=np.uint8)
        yuv = yuv.reshape(shape)
        rgba = cv2.cvtColor(yuv, cv2.COLOR_YUV2RGBA_YUYV)
        rgb = cv2.cvtColor(rgba, cv2.COLOR_RGBA2RGB)
        return Image.fromarray(rgb)
