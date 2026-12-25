from uscope.gui.live_wb import LiveWhiteBalance, Gst
import unittest


class TestLiveWhiteBalance(unittest.TestCase):
    def test_toggle(self):
        pipeline = Gst.Pipeline()
        src = Gst.ElementFactory.make("appsrc")
        src.props.caps = Gst.Caps.from_string(
            "video/x-raw,format=BGRx,width=2,height=2,framerate=1/1")
        wb = LiveWhiteBalance()
        sink = Gst.ElementFactory.make("appsink")
        sink.props.sync = False
        for element in (src, wb, sink):
            pipeline.add(element)
        self.assertTrue(src.link(wb) and wb.link(sink))
        pipeline.set_state(Gst.State.PLAYING)
        self.addCleanup(pipeline.set_state, Gst.State.NULL)
        original = bytes([170, 60, 15, 255] * 4)
        for gains, expected in ((None, original),
                                ([4, 1, .5], bytes([85, 60, 60, 255] * 4)),
                                (None, original)):
            wb.set_gains(gains)
            buffer = Gst.Buffer.new_wrapped(original)
            src.emit("push-buffer", buffer)
            sample = sink.emit("try-pull-sample", Gst.SECOND)
            self.assertIsNotNone(sample)
            self.assertEqual(sample.get_buffer().extract_dup(0, 16), expected)
            self.assertEqual(buffer.extract_dup(0, 16), original)
