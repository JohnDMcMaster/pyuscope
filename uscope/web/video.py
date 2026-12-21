"""
Live video for web clients: binary JPEG frames over /api/v1/video

Clients asking for the same options (size, quality, fps) share a stream
Streams only exist while they have clients

GStreamer pipeline: a branch is attached to the running pipeline's tee
(after videoconvert if the front end has one, else the raw tee):
    tee ! queue (leaky) ! videoscale ! capsfilter ! videoconvert ! capsfilter (I420) ! jpegenc ! appsink
Probes on the queue sink pad
-drop frames above the requested rate. Wall clock instead of videorate:
 some sources (ex: toupcamsrc) don't timestamp frames
-follow caps changes (camera restart with a new resolution / crop) by updating the scaled size
The branch stays linked while the camera restarts: it stops / starts with the pipeline

No pipeline (ex: mock imager): a thread grabs frames from the imager at a low rate

Each client only keeps the latest frame: slow clients drop frames instead of lagging

Camera work (stream start / stop: may wait out a camera restart) runs in the
manager's own bounded workers, never in the event loop's default executor
used by web control (jog, STOP)
"""

from uscope.web.events import json_safe

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from collections import deque
from io import BytesIO
import asyncio
import anyio
import concurrent.futures
import json
import queue
import threading
import time
import traceback

router = APIRouter()

# Client selectable, clamped to the caps
DEFAULT_OPTIONS = {
    # Max frame size. Aspect ratio is kept, never upscaled
    "width": 1024,
    "height": 1024,
    # JPEG quality
    "quality": 70,
    "fps": 10.0,
}
OPTION_CAPS = {
    "width": (64, 1920),
    "height": (64, 1920),
    "quality": (10, 95),
    "fps": (0.5, 30.0),
}
# While a scan or snapshot runs: leave the CPU to capture / processing
BUSY_FPS = 2.0
# Imager.get() is a full capture: keep it slow
FALLBACK_MAX_FPS = 2.0
# VideoManager.close(): max wait for video workers (ex: stuck camera restart)
CLOSE_TIMEOUT = 5.0


class VideoUnavailable(RuntimeError):
    """
    Stream couldn't start or was shut down while starting
    """
    pass


def parse_options(options, updates, strict=True):
    """
    Returns options updated with updates, clamped to OPTION_CAPS
    strict: unknown keys are an error (else ignored: ex: query string token)
    Raises ValueError
    """
    ret = dict(options)
    for k, v in updates.items():
        if k not in OPTION_CAPS:
            if strict:
                raise ValueError(f"Unknown video option {k!r}")
            continue
        try:
            v = float(v)
        except (TypeError, ValueError):
            raise ValueError(f"Video option {k}: expected a number, got {v!r}")
        if v != v:
            raise ValueError(f"Video option {k}: expected a number")
        vmin, vmax = OPTION_CAPS[k]
        v = min(vmax, max(vmin, v))
        ret[k] = v if k == "fps" else int(v)
    return ret


def options_key(options):
    return (options["width"], options["height"], options["quality"],
            round(options["fps"], 3))


def options_distance(a, b):
    """
    How different two option sets look to a client (0: same)
    """
    ret = 0.0
    for k, (vmin, vmax) in OPTION_CAPS.items():
        ret += abs(a[k] - b[k]) / (vmax - vmin)
    return ret


class VideoClient:
    """
    One websocket. Holds the latest frame (older unsent frames are dropped)
    and control messages (JSON, sent in order before the next frame)
    offer_*() are thread safe, next() runs in the client's event loop
    """

    def __init__(self, loop, options=None):
        self.loop = loop
        self.options = dict(options or DEFAULT_OPTIONS)
        self.stream = None
        # Unsubscribed: don't subscribe again (late subscribe() call)
        self.closed = False
        self.lock = threading.Lock()
        self.event = asyncio.Event()
        self.frame = None
        self.messages = deque()
        # Close the websocket with this reason
        self.close_reason = None
        self.wake_pending = False
        self.frames_offered = 0
        self.frames_dropped = 0

    def _wake(self):
        # Caller holds self.lock
        if self.wake_pending:
            return
        self.wake_pending = True
        try:
            self.loop.call_soon_threadsafe(self.event.set)
        except RuntimeError:
            # Loop closed
            pass

    def offer_frame(self, frame):
        with self.lock:
            if self.frame is not None:
                self.frames_dropped += 1
            self.frame = frame
            self.frames_offered += 1
            self._wake()

    def offer_message(self, msg):
        with self.lock:
            self.messages.append(msg)
            self._wake()

    def offer_close(self, reason):
        with self.lock:
            self.close_reason = reason
            self._wake()

    async def next(self):
        """
        Returns (messages, frame or None, close reason or None)
        """
        while True:
            await self.event.wait()
            self.event.clear()
            with self.lock:
                self.wake_pending = False
                messages = list(self.messages)
                self.messages.clear()
                frame = self.frame
                self.frame = None
                close_reason = self.close_reason
            if messages or frame is not None or close_reason:
                return messages, frame, close_reason


class Stream:
    """
    Frames at one set of options, fanned out to clients
    """

    def __init__(self, manager, options):
        self.manager = manager
        self.session = manager.session
        self.options = dict(options)
        self.clients = set()
        self.lock = threading.Lock()
        # Camera frame size (after crop) and the size sent
        self.source_wh = None
        self.frame_wh = None
        self.frames = 0
        self.error = None
        # Below: VideoManager state, under manager.lock
        # Resolved once start() returned (exception: start failed)
        self.started = concurrent.futures.Future()
        # Clients waiting for start(): keep it from being stopped
        self.pending = 0
        # start() succeeded
        self.running = False
        # Out of manager.streams (unused, failed, shutdown): stopped once started
        self.retired = False

    def max_wh(self):
        return self.options["width"], self.options["height"]

    def fps(self):
        if self.manager.busy():
            return min(self.options["fps"], BUSY_FPS)
        return self.options["fps"]

    def info(self):
        """
        Message sent to clients when the geometry changes
        source: full camera image (ex: to map a click to a stage position)
        """
        return {
            "type": "info",
            "source_width": self.source_wh[0] if self.source_wh else None,
            "source_height": self.source_wh[1] if self.source_wh else None,
            "width": self.frame_wh[0] if self.frame_wh else None,
            "height": self.frame_wh[1] if self.frame_wh else None,
        }

    def add_client(self, client):
        with self.lock:
            self.clients.add(client)
            if self.source_wh is not None:
                client.offer_message(self.info())

    def remove_client(self, client):
        with self.lock:
            self.clients.discard(client)
            return len(self.clients)

    def _clients(self):
        with self.lock:
            return list(self.clients)

    def set_geometry(self, source_wh, frame_wh):
        source_wh = tuple(source_wh)
        frame_wh = tuple(frame_wh)
        if (source_wh, frame_wh) == (self.source_wh, self.frame_wh):
            return
        self.source_wh = source_wh
        self.frame_wh = frame_wh
        info = self.info()
        for client in self._clients():
            client.offer_message(info)

    def publish(self, frame):
        self.frames += 1
        for client in self._clients():
            client.offer_frame(frame)

    def failed(self, error):
        """
        Unusable: clients reconnect and get a new stream
        """
        # Can be reported by several streaming threads at once
        with self.lock:
            if self.error is not None:
                return
            self.error = error
        self.manager.log(f"Video: stream failed: {error}")
        self.manager.stream_failed(self)
        for client in self._clients():
            client.offer_close("video stream failed")

    def status(self):
        return {
            "options": dict(self.options),
            "clients": len(self.clients),
            "source_width": self.source_wh[0] if self.source_wh else None,
            "source_height": self.source_wh[1] if self.source_wh else None,
            "width": self.frame_wh[0] if self.frame_wh else None,
            "height": self.frame_wh[1] if self.frame_wh else None,
            "frames": self.frames,
            "error": self.error,
        }

    def start(self):
        raise NotImplementedError()

    def stop(self):
        raise NotImplementedError()


class FallbackStream(Stream):
    """
    No gstreamer pipeline: poll the imager
    No wait_imaging_ok(): frames may be mid move
    """

    def __init__(self, manager, options):
        super().__init__(manager, options)
        self.thread = None
        self.stop_event = threading.Event()

    def start(self):
        self.thread = threading.Thread(target=self.run_loop,
                                       name="web-video-fallback",
                                       daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=5.0)
            self.thread = None

    def grab(self):
        im = self.session.imager.get()
        # CapturedImage, else {name: PIL} (see Imager.get())
        if hasattr(im, "image"):
            im = im.image
        elif isinstance(im, dict):
            im = next(iter(im.values()))
        source_wh = im.size
        im = im.copy()
        im.thumbnail(self.max_wh())
        if im.mode != "RGB":
            im = im.convert("RGB")
        f = BytesIO()
        im.save(f, format="JPEG", quality=self.options["quality"])
        self.set_geometry(source_wh, im.size)
        return f.getvalue()

    def run_loop(self):
        logged_error = False
        while not self.stop_event.is_set():
            tstart = time.monotonic()
            period = 1.0 / min(self.fps(), FALLBACK_MAX_FPS)
            try:
                self.publish(self.grab())
                logged_error = False
            except Exception as e:
                if not logged_error:
                    self.manager.log(f"Video: frame grab failed: {e}")
                    traceback.print_exc()
                    logged_error = True
                period = max(period, 1.0)
            self.stop_event.wait(max(0.0,
                                     period - (time.monotonic() - tstart)))


class GstStream(Stream):
    """
    Branch on the running gstreamer pipeline
    """
    # Allow a little early so a source at 2x the requested rate isn't halved
    RATE_TOLERANCE = 0.2

    def __init__(self, manager, options):
        super().__init__(manager, options)
        self.vidpip = self.session.vidpip
        self.bin = None
        self.tee = None
        self.tee_pad = None
        self.scale_capsfilter = None
        self.convert_capsfilter = None
        self.queue_src = None
        self.next_t = 0.0

    def start(self):
        from uscope.gst_util import Gst

        with self.vidpip.restart_lock:
            self.tee = self.vidpip.tee_vc or self.vidpip.tee_raw
            assert self.tee, "video pipeline not setup"
            self.bin = self.create_bin()
            self.vidpip.player.add(self.bin)
            request_pad = getattr(self.tee, "request_pad_simple",
                                  None) or self.tee.get_request_pad
            self.tee_pad = request_pad("src_%u")
            try:
                # Activate the sink before the live tee can push into it.
                # A push into an inactive pad can return FLUSHING upstream.
                if not self.bin.sync_state_with_parent():
                    raise RuntimeError("Failed to start video branch")
                if self.tee_pad.link(self.bin.get_static_pad(
                        "sink")) != Gst.PadLinkReturn.OK:
                    raise RuntimeError("Failed to link video branch to tee")
            except Exception:
                self.teardown()
                raise

    def create_bin(self):
        from uscope.gst_util import Gst
        from uscope.imager.gst_recorder import make_element

        vbin = PreviewBin(on_error=self.failed)
        elements = []

        def add(factory, props=None):
            element = make_element(factory, props)
            vbin.add(element)
            elements.append(element)
            return element

        # Leaky: never stall the tee (capture, other consumers)
        queue = add(
            "queue", {
                "leaky": "downstream",
                "max-size-buffers": "1",
                "max-size-bytes": "0",
                "max-size-time": "0",
            })
        add("videoscale")
        self.scale_capsfilter = add("capsfilter")
        # Scale before converting: much less to convert at high resolution
        add("videoconvert")
        self.convert_capsfilter = add("capsfilter",
                                      {"caps": "video/x-raw,format=I420"})
        add("jpegenc", {"quality": str(self.options["quality"])})
        appsink = add(
            "appsink",
            {
                "emit-signals": "true",
                "drop": "true",
                "max-buffers": "1",
                "sync": "false",
                # Don't make a PLAYING pipeline wait for us to preroll
                "async": "false",
                "enable-last-sample": "false",
            })
        appsink.connect("new-sample", self.on_new_sample)
        for src, dst in zip(elements, elements[1:]):
            if not src.link(dst):
                raise RuntimeError(f"Failed to link {src.get_name()} => "
                                   f"{dst.get_name()}")

        caps = self.tee.get_static_pad("sink").get_current_caps()
        if caps and caps.get_size():
            self.on_caps(caps)
        else:
            self.set_scale_caps(*self.max_wh())

        sinkpad = queue.get_static_pad("sink")
        sinkpad.add_probe(Gst.PadProbeType.BUFFER, self.rate_probe)
        sinkpad.add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, self.caps_probe)
        self.queue_src = queue.get_static_pad("src")
        vbin.add_pad(Gst.GhostPad.new("sink", sinkpad))
        return vbin

    def stop(self):
        from uscope.gst_util import Gst

        with self.vidpip.restart_lock:
            if self.bin is None:
                return
            unlinked = threading.Event()

            def idle_probe(pad, _info):
                # Tee isn't pushing to us: safe to unlink
                peer = pad.get_peer()
                if peer is not None:
                    pad.unlink(peer)
                unlinked.set()
                return Gst.PadProbeReturn.REMOVE

            self.tee_pad.add_probe(Gst.PadProbeType.IDLE, idle_probe)
            # Fires right away unless a buffer is being pushed
            unlinked.wait(2.0)
            self.teardown()

    def teardown(self):
        from uscope.gst_util import Gst

        vbin = self.bin
        tee_pad = self.tee_pad
        self.bin = None
        self.tee_pad = None
        if tee_pad is not None:
            peer = tee_pad.get_peer()
            if peer is not None:
                tee_pad.unlink(peer)
        if vbin is not None:
            vbin.set_state(Gst.State.NULL)
            if vbin.get_parent() is not None:
                self.vidpip.player.remove(vbin)
        if tee_pad is not None:
            self.tee.release_request_pad(tee_pad)

    def set_scale_caps(self, width, height):
        from uscope.gst_util import Gst

        self.scale_capsfilter.props.caps = Gst.Caps(
            f"video/x-raw,width={width},height={height},pixel-aspect-ratio=1/1"
        )

    def on_caps(self, caps):
        from uscope.imager.gst_recorder import fit_wh

        s = caps.get_structure(0)
        ok_w, width = s.get_int("width")
        ok_h, height = s.get_int("height")
        if not (ok_w and ok_h):
            return
        frame_wh = fit_wh(width, height, self.max_wh())
        if frame_wh != self.frame_wh:
            self.set_scale_caps(*frame_wh)
        self.set_geometry((width, height), frame_wh)

    """
    Streaming threads
    """

    def caps_probe(self, _pad, info):
        from uscope.gst_util import Gst

        event = info.get_event()
        if event.type == Gst.EventType.CAPS:
            # Before the queue: the new size is set before videoscale sees the caps
            self.on_caps(event.parse_caps())
        return Gst.PadProbeReturn.OK

    def rate_probe(self, _pad, _info):
        from uscope.gst_util import Gst

        # A failed branch would return its error to the tee and stop the camera
        ret = self.queue_src.get_last_flow_return()
        if ret not in (Gst.FlowReturn.OK, Gst.FlowReturn.FLUSHING):
            if self.error is None:
                self.manager.run_async(self.failed, f"video branch: {ret}")
            return Gst.PadProbeReturn.DROP
        now = time.monotonic()
        period = 1.0 / self.fps()
        if now + period * self.RATE_TOLERANCE < self.next_t:
            return Gst.PadProbeReturn.DROP
        self.next_t = max(self.next_t + period, now)
        return Gst.PadProbeReturn.OK

    def on_new_sample(self, appsink):
        from uscope.gst_util import Gst

        sample = appsink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK
        buf = sample.get_buffer()
        self.publish(buf.extract_dup(0, buf.get_size()))
        return Gst.FlowReturn.OK


def _make_preview_bin_class():
    from uscope.gst_util import Gst

    class PreviewBin(Gst.Bin):
        """
        Keeps preview errors from reaching the pipeline bus
        (the video pipeline shuts down on any error)
        """

        def __init__(self, on_error):
            super().__init__()
            self.on_error = on_error

        def do_handle_message(self, message):
            if message.type == Gst.MessageType.ERROR:
                err, debug = message.parse_error()
                # Streaming thread: can't tear ourselves down here
                threading.Thread(target=self.on_error,
                                 args=(f"{err} ({debug})", ),
                                 daemon=True).start()
                return
            Gst.Bin.do_handle_message(self, message)

    return PreviewBin


_preview_bin_class = None


def PreviewBin(on_error):
    # Deferred: mock imager sessions don't need gstreamer
    global _preview_bin_class
    if _preview_bin_class is None:
        _preview_bin_class = _make_preview_bin_class()
    return _preview_bin_class(on_error)


class VideoWorkers:
    """
    Bounded pool for blocking video work (stream start / stop)
    Separate from the event loop's default executor: web jog / STOP never
    wait behind a camera restart
    Daemon threads: a stuck camera can't hang process exit
    """

    def __init__(self, max_workers, name="web-video"):
        self.max_workers = max_workers
        self.name = name
        self.lock = threading.Lock()
        self.queue = queue.SimpleQueue()
        self.threads = []
        self.closed = False

    def submit(self, fn, *args):
        """
        Returns a concurrent.futures.Future
        Raises RuntimeError after shutdown()
        """
        future = concurrent.futures.Future()
        with self.lock:
            if self.closed:
                raise RuntimeError("video workers shut down")
            self.queue.put((future, fn, args))
            if len(self.threads) < self.max_workers:
                thread = threading.Thread(
                    target=self.run,
                    name=f"{self.name}-{len(self.threads)}",
                    daemon=True)
                self.threads.append(thread)
                thread.start()
        return future

    def run(self):
        while True:
            item = self.queue.get()
            if item is None:
                return
            future, fn, args = item
            if not future.set_running_or_notify_cancel():
                continue
            try:
                result = fn(*args)
            except BaseException as e:
                future.set_exception(e)
            else:
                future.set_result(result)

    def shutdown(self, timeout):
        """
        Queued work still runs. Waits up to timeout
        Returns True if all workers exited
        """
        with self.lock:
            self.closed = True
            threads = list(self.threads)
        for _thread in threads:
            self.queue.put(None)
        deadline = time.monotonic() + timeout
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        return not any(thread.is_alive() for thread in threads)


class VideoManager:
    """
    Streams by options
    subscribe_async() / unsubscribe() don't block on the camera: streams start
    and stop in video workers. Concurrent subscribers to a starting stream
    share its start
    """
    # More distinct option sets share the closest existing stream
    MAX_STREAMS = 4

    def __init__(self, session):
        self.session = session
        self.lock = threading.Lock()
        # options_key() => Stream (including streams still starting)
        self.streams = {}
        self.closed = False
        # A start per stream at most, plus room for stops
        self.workers = VideoWorkers(self.MAX_STREAMS + 2)

    def mode(self):
        return "gst" if self.session.vidpip is not None else "fallback"

    def log(self, msg):
        self.session.log(msg)

    def busy(self):
        session = self.session
        if session.is_planner_running():
            return True
        operations = getattr(session, "operations", None)
        if operations is not None and any(
                op["kind"] in ("die_setup", "scan", "source", "autofocus")
                for op in operations.status()):
            return True
        taking_snapshot = getattr(session, "is_taking_snapshot", None)
        return bool(taking_snapshot and taking_snapshot())

    def run_async(self, fn, *args):
        """
        fn(*args) in a video worker. Never blocks the caller
        (ex: streaming thread, event loop)
        """
        try:
            self.workers.submit(fn, *args)
        except RuntimeError:
            # Shut down: still finish (ex: detach a branch)
            threading.Thread(target=fn, args=args, daemon=True).start()

    def _new_stream(self, options):
        """
        Not started. Called with self.lock held: no blocking calls
        """
        if self.session.vidpip is not None:
            return GstStream(self, options)
        return FallbackStream(self, options)

    def _start_stream(self, stream):
        """
        Video worker. Slow: GstStream waits out a camera restart (restart_lock)
        """
        with self.lock:
            cancelled = stream.retired
        if cancelled:
            # Ex: shutdown while queued
            self._start_finished(stream,
                                 VideoUnavailable("video stream cancelled"))
            return
        try:
            stream.start()
        except Exception as e:
            traceback.print_exc()
            self._start_finished(stream, e)
            return
        self._start_finished(stream)

    def _start_finished(self, stream, error=None):
        with self.lock:
            if error is None:
                stream.running = True
                # Retired while starting (ex: shutdown): nobody else stops it
                stop = stream.retired
            else:
                if stream.error is None:
                    stream.error = f"start failed: {error}"
                self._retire(stream)
                stop = False
        if error is not None and not isinstance(error, VideoUnavailable):
            self.log(f"Video: stream start failed: {error}")
        if stop:
            stream.stop()
        # Waiters attach (or fail) in _attach()
        if error is None:
            stream.started.set_result(None)
        else:
            stream.started.set_exception(error)

    def _retire(self, stream):
        """
        Caller holds self.lock. Takes stream out of service
        Returns True if the caller should stop it
        (not started yet: _start_finished() does)
        """
        key = options_key(stream.options)
        if self.streams.get(key) is stream:
            del self.streams[key]
        if stream.retired:
            return False
        stream.retired = True
        return stream.running

    def _subscribe(self, client, options):
        """
        Move client to a stream for options (created if needed)
        and send it a config message
        Doesn't block on the camera: a new stream starts in a video worker
        Returns a concurrent.futures.Future: the options of the stream it got
        (VideoUnavailable: the stream couldn't start, client keeps its stream)
        """
        options = dict(options)
        done = concurrent.futures.Future()
        with self.lock:
            if self.closed:
                done.set_exception(VideoUnavailable("video shut down"))
                return done
            if client.closed:
                done.set_result(options)
                return done
            old = client.stream
            if old is not None and not old.retired and options_key(
                    old.options) == options_key(options):
                client.offer_message({
                    "type": "config",
                    "options": dict(old.options)
                })
                done.set_result(dict(old.options))
                return done
            stream = self.streams.get(options_key(options))
            # Starting streams count too
            if stream is None and len(self.streams) >= self.MAX_STREAMS:
                stream = min(
                    self.streams.values(),
                    key=lambda s: options_distance(s.options, options))
            new = stream is None
            if new:
                stream = self._new_stream(options)
                self.streams[options_key(options)] = stream
            stream.pending += 1
        if new:
            try:
                self.workers.submit(self._start_stream, stream)
            except RuntimeError as e:
                # Shut down since the check above
                self._start_finished(stream, VideoUnavailable(str(e)))
        # Right away if already started
        stream.started.add_done_callback(
            lambda _f: self._attach(client, stream, done))
        return done

    def _attach(self, client, stream, done):
        """
        stream started (or failed to): move client to it
        Runs in the thread that finished the start, or the subscriber's
        Always resolves done, even if the subscriber is gone (cancelled)
        """
        to_stop = []
        try:
            with self.lock:
                stream.pending -= 1
                # Never retired for lack of clients while pending:
                # failed or shut down
                if stream.retired:
                    raise VideoUnavailable(stream.error or
                                           "video stream stopped")
                old = client.stream
                if client.closed:
                    # Unsubscribed while it started
                    if not stream.clients and not stream.pending and self._retire(
                            stream):
                        to_stop.append(stream)
                elif old is not stream:
                    if old is not None and self._remove_client(old, client):
                        to_stop.append(old)
                    client.stream = stream
                    client.options = dict(stream.options)
                    client.offer_message({
                        "type": "config",
                        "options": dict(stream.options)
                    })
                    # Then info (if known)
                    stream.add_client(client)
                else:
                    # Ex: MAX_STREAMS: closest stream is the one it has
                    client.offer_message({
                        "type": "config",
                        "options": dict(stream.options)
                    })
                options = dict(stream.options)
            for s in to_stop:
                self.run_async(s.stop)
            done.set_result(options)
        except BaseException as e:
            done.set_exception(e)

    def subscribe(self, client, options):
        """
        Blocking subscribe (call from a worker thread)
        Returns the options of the stream it got
        """
        return self._subscribe(client, options).result()

    async def subscribe_async(self, client, options):
        """
        Returns the options of the stream it got
        Cancelling the caller doesn't cancel the subscription:
        unsubscribe() to undo it
        """
        future = self._subscribe(client, options)
        return await asyncio.shield(asyncio.wrap_future(future))

    def _remove_client(self, stream, client):
        """
        Caller holds self.lock
        Returns True if the stream should be stopped
        """
        if stream.remove_client(client) or stream.pending:
            return False
        return self._retire(stream)

    def unsubscribe(self, client):
        """
        Doesn't block: an unused stream stops in a video worker
        """
        with self.lock:
            client.closed = True
            stream = client.stream
            client.stream = None
            if stream is None:
                return
            stop = self._remove_client(stream, client)
        if stop:
            self.run_async(stream.stop)

    def stream_failed(self, stream):
        with self.lock:
            stop = self._retire(stream)
        if stop:
            self.run_async(stream.stop)

    def settings(self):
        mode = self.mode()
        # Highest rate actually delivered
        if mode == "fallback":
            max_fps = FALLBACK_MAX_FPS
        else:
            max_fps = OPTION_CAPS["fps"][1]
        caps = {k: list(v) for k, v in OPTION_CAPS.items()}
        return {
            "mode": mode,
            "max_fps": max_fps,
            "defaults": dict(DEFAULT_OPTIONS),
            "caps": caps,
            "busy_fps": BUSY_FPS,
        }

    def status(self):
        with self.lock:
            streams = [stream.status() for stream in self.streams.values()]
        return dict(self.settings(), streams=streams)

    def close(self, timeout=CLOSE_TIMEOUT):
        """
        Stops all streams. Waits up to timeout for video work
        (ex: a start waiting out a camera restart stops its stream when done)
        Returns True if all video work finished
        """
        with self.lock:
            self.closed = True
            streams = list(self.streams.values())
            to_stop = [stream for stream in streams if self._retire(stream)]
        for stream in to_stop:
            self.run_async(stream.stop)
        ret = self.workers.shutdown(timeout)
        if not ret:
            self.log("Video: shutdown timed out (camera busy?)")
        return ret


"""
Routes
"""


def parse_message(message):
    """
    Returns the dict in an ASGI websocket.receive message
    Raises ValueError
    """
    text = message.get("text")
    if text is None:
        raise ValueError("expected a JSON text message")
    try:
        msg = json.loads(text)
    except ValueError:
        raise ValueError("invalid JSON")
    if not isinstance(msg, dict):
        raise ValueError("expected object")
    return msg


@router.get("/video")
def get_video(request: Request):
    """
    Video settings and active streams. Frames: websocket on the same URL
    """
    return json_safe(request.app.state.web.video.status())


async def video_rx(ws, client, manager):
    while True:
        message = await ws.receive()
        if message["type"] == "websocket.disconnect":
            raise WebSocketDisconnect(message.get("code", 1000),
                                      message.get("reason"))
        try:
            msg = parse_message(message)
            mtype = msg.get("type")
            if mtype == "config":
                updates = {k: v for k, v in msg.items() if k != "type"}
                options = parse_options(client.options, updates)
                await manager.subscribe_async(client, options)
            elif mtype == "ping":
                client.offer_message({"type": "pong"})
            else:
                raise ValueError(f"Unknown message type {mtype!r}")
        except (ValueError, VideoUnavailable) as e:
            # VideoUnavailable: keeps its current stream
            client.offer_message({"type": "error", "detail": str(e)})


async def video_tx(ws, client):
    while True:
        messages, frame, close_reason = await client.next()
        for msg in messages:
            await ws.send_json(msg)
        if close_reason:
            # 1011: server error. Clients reconnect
            await ws.close(code=1011, reason=close_reason)
            return
        if frame is not None:
            await ws.send_bytes(frame)


@router.websocket("/video")
async def video(ws: WebSocket):
    """
    Query parameters (optional, also settable later): width, height (max frame size),
    quality (JPEG), fps. Clamped to the server caps (see GET /video)

    Server => client:
    binary: a JPEG frame. Only the latest frame is kept per client:
        frames are dropped if the client can't keep up
    text (JSON, "type" key):
    config: {"options"} effective options (on connect and after a config request)
    info: {"source_width", "source_height", "width", "height"} camera image size
        (after crop) and frame size. On connect and when the camera geometry changes
    error: {"detail"}
    pong
    Closed with 1011 if the stream fails: reconnect

    Client => server (JSON):
    {"type": "config", "width"?, "height"?, "quality"?, "fps"?}
    {"type": "ping"}
    """
    ctx = ws.app.state.web
    manager = ctx.video
    await ws.accept()
    try:
        options = parse_options(DEFAULT_OPTIONS, ws.query_params, strict=False)
    except ValueError as e:
        await ws.send_json({"type": "error", "detail": str(e)})
        await ws.close(code=1008)
        return
    loop = asyncio.get_running_loop()
    client = VideoClient(loop, options)
    tasks = []
    try:
        try:
            await manager.subscribe_async(client, options)
        except Exception as e:
            if not isinstance(e, VideoUnavailable):
                traceback.print_exc()
            await ws.send_json({
                "type": "error",
                "detail": f"video unavailable: {e}"
            })
            await ws.close(code=1011)
            return
        tasks = [
            asyncio.ensure_future(video_rx(ws, client, manager)),
            asyncio.ensure_future(video_tx(ws, client)),
        ]
        done, _pending = await asyncio.wait(
            tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            exc = task.exception()
            if exc and not isinstance(exc, WebSocketDisconnect):
                raise exc
    except WebSocketDisconnect:
        pass
    finally:
        for task in tasks:
            task.cancel()
        # Doesn't block: also safe while this handler is being cancelled
        manager.unsubscribe(client)
        # Don't leave the tasks running past the handler
        with anyio.CancelScope(shield=True):
            await asyncio.gather(*tasks, return_exceptions=True)
