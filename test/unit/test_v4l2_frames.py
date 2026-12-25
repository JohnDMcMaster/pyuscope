"""Reject damaged UVC frames at the source, ahead of all consumers."""

import unittest
from unittest.mock import Mock

from uscope.imager.plugins.gst_v4l2src_hy800b.aplugin import Gst, Plugin


class TestV4L2Frames(unittest.TestCase):
    def test_corrupt_between_good_frames(self):
        plugin = Plugin(Mock())
        for run, mode in enumerate((None, "raw", "mjpeg"), 1):
            with self.subTest(mode=mode):
                if mode:
                    plugin._encoding_selector = Mock()
                    plugin._encoding_selector.active.return_value = mode
                    plugin.session.usc.imager.raw_wh.return_value = (1280, 960)
                chain = plugin.get_gst_decoder()
                guard = chain[0]
                self.assertEqual(guard.get_factory().get_name(), "identity")
                pipeline = Gst.Pipeline()
                source = Gst.ElementFactory.make("appsrc")
                sink = Gst.ElementFactory.make("appsink")
                sink.props.sync = False
                for element in (source, guard, sink):
                    pipeline.add(element)
                self.assertTrue(source.link(guard) and guard.link(sink))
                pipeline.set_state(Gst.State.PLAYING)
                try:
                    for n in range(3):
                        frame = Gst.Buffer.new_wrapped(bytes([n]))
                        if n == 1:
                            frame.set_flags(Gst.BufferFlags.CORRUPTED)
                        source.emit("push-buffer", frame)
                    source.emit("end-of-stream")
                    for n in (0, 2):
                        sample = sink.emit("try-pull-sample", Gst.SECOND)
                        self.assertIsNotNone(sample)
                        self.assertEqual(sample.get_buffer().extract_dup(0, 1),
                                         bytes([n]))
                    self.assertIsNone(sink.emit("try-pull-sample", Gst.SECOND))
                    self.assertEqual(plugin.frame_counts, (run, 3 * run))
                finally:
                    pipeline.set_state(Gst.State.NULL)
