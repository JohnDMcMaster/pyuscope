"""White balance on the Argus display branch, downstream of the capture tee."""

import cv2
import gi
import numpy as np

gi.require_version("Gst", "1.0")
gi.require_version("GstBase", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import Gst, GstBase, GstVideo

Gst.init(None)


class LiveWhiteBalance(GstBase.BaseTransform):
    __gsttemplates__ = tuple(
        Gst.PadTemplate.new(name, direction, Gst.PadPresence.ALWAYS,
                            Gst.Caps.from_string("video/x-raw,format=BGRx"))
        for name, direction in (("sink", Gst.PadDirection.SINK),
                                ("src", Gst.PadDirection.SRC)))

    def __init__(self):
        super().__init__()
        self.set_in_place(True)
        self.set_gains(None)

    def set_gains(self, rgb):
        if rgb is None:
            self.set_passthrough(True)
            self.lut = None
            return
        # Replace the entire table in one assignment for the streaming thread.
        gains = [*reversed(rgb), 1.0]
        table = np.arange(256)[:, None] * gains
        self.lut = np.rint(table).clip(0, 255).astype(np.uint8).reshape(256, 1, 4)
        self.set_passthrough(False)

    def do_set_caps(self, incaps, outcaps):
        self.info = GstVideo.VideoInfo.new_from_caps(incaps)
        return True

    def do_transform_ip(self, buffer):
        lut = self.lut
        if lut is None:
            return Gst.FlowReturn.OK
        info = self.info
        ok, mapping = buffer.map(Gst.MapFlags.READ | Gst.MapFlags.WRITE)
        if not ok:
            return Gst.FlowReturn.ERROR
        try:
            pixels = np.ndarray((info.height, info.width, 4), dtype=np.uint8,
                                buffer=mapping.data, strides=(info.stride[0], 4, 1))
            cv2.LUT(pixels, lut, dst=pixels)
        finally:
            buffer.unmap(mapping)
        return Gst.FlowReturn.OK
