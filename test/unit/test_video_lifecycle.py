#!/usr/bin/env -S uv run
"""
Web video stream lifecycle: a fake camera whose stream start blocks
(as GstStream.start() does while the camera restarts) must not delay web
control (STOP / jog in the default executor), hold the manager lock
or leak streams on concurrent starts, cancellation, reconnects and shutdown

Run with:
    ./test/unit/test_video_lifecycle.py
or
    ./test/run_unit.py test_video_lifecycle
"""

import os
import shutil
import tempfile

# Keep test data out of the working tree
# Must be set before uscope.config is imported
_TMP_ROOT = tempfile.mkdtemp(prefix="pyuscope-test-video-lifecycle-")
os.environ["PYUSCOPE_DATA_DIR"] = os.path.join(_TMP_ROOT, "data")
os.environ.setdefault("PYUSCOPE_MOCK_LATENCY", "0")

import asyncio
import concurrent.futures
import threading
import time
import types
import unittest
from unittest import mock

from fastapi.testclient import TestClient

from uscope import config as uconfig
from uscope.session import HeadlessSession
from uscope.web.server import make_app
from uscope.web import api, video

API = "/api/v1"
# Something is stuck if it takes this long
TIMEOUT = 10.0


def tearDownModule():
    shutil.rmtree(_TMP_ROOT, ignore_errors=True)


def wait_until(pred, timeout=TIMEOUT):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.01)
    raise AssertionError("Timed out")


async def async_wait_until(pred, timeout=TIMEOUT):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("Timed out")


class FakeCamera:
    """
    Hold restart_lock to fake a camera restart: stream starts wait for it
    """

    def __init__(self):
        self.restart_lock = threading.Lock()
        self.fail_start = False
        self.starts = []
        self.stops = []
        # Threads stream start() / stop() ran in
        self.threads = set()


class FakeStream(video.Stream):

    def __init__(self, manager, options, camera):
        super().__init__(manager, options)
        self.camera = camera

    def start(self):
        self.camera.threads.add(threading.current_thread().name)
        self.camera.starts.append(self)
        # Bounded: a broken test fails instead of hanging
        if not self.camera.restart_lock.acquire(timeout=TIMEOUT):
            raise RuntimeError("test: camera restart never finished")
        self.camera.restart_lock.release()
        if self.camera.fail_start:
            raise RuntimeError("test: start failed")

    def stop(self):
        self.camera.threads.add(threading.current_thread().name)
        self.camera.stops.append(self)


class FakeSession:
    vidpip = None

    def __init__(self):
        self.logs = []

    def log(self, msg):
        self.logs.append(msg)

    def is_planner_running(self):
        return False


class FakeManager(video.VideoManager):

    def __init__(self):
        super().__init__(FakeSession())
        self.camera = FakeCamera()

    def _new_stream(self, options):
        return FakeStream(self, options, self.camera)


def opts(**kwargs):
    return dict(video.DEFAULT_OPTIONS, **kwargs)


def drain_messages(client):
    with client.lock:
        ret = list(client.messages)
        client.messages.clear()
    return ret


class TestVideoWorkers(unittest.TestCase):

    def test_bounded(self):
        workers = video.VideoWorkers(2, name="test-video")
        gate = threading.Event()
        futures = [workers.submit(gate.wait, TIMEOUT) for _i in range(5)]
        self.assertEqual(len(workers.threads), 2)
        self.assertTrue(all(t.daemon for t in workers.threads))
        gate.set()
        for future in futures:
            self.assertTrue(future.result(TIMEOUT))
        self.assertTrue(workers.shutdown(TIMEOUT))
        with self.assertRaises(RuntimeError):
            workers.submit(print)

    def test_shutdown_timeout(self):
        workers = video.VideoWorkers(1, name="test-video")
        gate = threading.Event()
        running = workers.submit(gate.wait, TIMEOUT)
        queued = workers.submit(lambda: "queued")
        tstart = time.monotonic()
        self.assertFalse(workers.shutdown(0.1))
        self.assertLess(time.monotonic() - tstart, 2.0)
        gate.set()
        self.assertTrue(running.result(TIMEOUT))
        # Queued before shutdown: still runs
        self.assertEqual(queued.result(TIMEOUT), "queued")


class TestManagerLifecycle(unittest.TestCase):

    def setUp(self):
        self.manager = FakeManager()
        self.camera = self.manager.camera

    def tearDown(self):
        if self.camera.restart_lock.locked():
            self.camera.restart_lock.release()
        self.manager.close(timeout=TIMEOUT)

    def run_async(self, coro):
        asyncio.run(asyncio.wait_for(coro, 30.0))

    def test_restart_doesnt_block_control(self):
        """
        Slow stream starts: STOP / jog in a small default executor still
        dispatch right away, manager isn't locked
        """
        m = self.manager
        n = m.MAX_STREAMS * 2

        async def run():
            loop = asyncio.get_running_loop()
            # Video work in here would starve STOP
            loop.set_default_executor(
                concurrent.futures.ThreadPoolExecutor(max_workers=1))
            clients = [
                video.VideoClient(loop, opts(width=100 + 10 * i))
                for i in range(n)
            ]
            self.camera.restart_lock.acquire()
            try:
                subs = [
                    asyncio.ensure_future(
                        m.subscribe_async(client, client.options))
                    for client in clients
                ]
                await async_wait_until(
                    lambda: len(self.camera.starts) == m.MAX_STREAMS)
                stops = []
                for _i in range(5):
                    tstart = time.monotonic()
                    await asyncio.wait_for(
                        loop.run_in_executor(None, stops.append, "stop"), 1.0)
                    self.assertLess(time.monotonic() - tstart, 0.5)
                # Manager lock not held during start
                status = await asyncio.wait_for(
                    loop.run_in_executor(None, m.status), 1.0)
                self.assertEqual(len(status["streams"]), m.MAX_STREAMS)
                self.assertFalse(any(sub.done() for sub in subs))
                self.assertLessEqual(len(m.workers.threads),
                                     m.workers.max_workers)
            finally:
                self.camera.restart_lock.release()
            await asyncio.gather(*subs)
            # Never more streams than MAX_STREAMS, even while starting
            self.assertEqual(len(self.camera.starts), m.MAX_STREAMS)
            self.assertEqual(
                sum(len(s.clients) for s in m.streams.values()), n)
            for client in clients:
                self.assertIn(client.stream, m.streams.values())
            self.assertTrue(
                all(
                    name.startswith("web-video")
                    for name in self.camera.threads), self.camera.threads)

        self.run_async(run())

    def test_concurrent_starts_share(self):
        m = self.manager

        async def run():
            loop = asyncio.get_running_loop()
            clients = [video.VideoClient(loop, opts()) for _i in range(10)]
            self.camera.restart_lock.acquire()
            try:
                subs = [
                    asyncio.ensure_future(
                        m.subscribe_async(client, client.options))
                    for client in clients
                ]
                await async_wait_until(lambda: len(self.camera.starts) == 1)
                await asyncio.sleep(0.05)
            finally:
                self.camera.restart_lock.release()
            await asyncio.gather(*subs)
            self.assertEqual(len(self.camera.starts), 1)
            stream = self.camera.starts[0]
            self.assertEqual(len(stream.clients), len(clients))
            for client in clients:
                self.assertIs(client.stream, stream)
                types = [msg["type"] for msg in drain_messages(client)]
                self.assertEqual(types, ["config"])
            # Started: joins right away
            client = video.VideoClient(loop, opts())
            await asyncio.wait_for(m.subscribe_async(client, client.options),
                                   1.0)
            self.assertIs(client.stream, stream)
            for client in clients + [client]:
                m.unsubscribe(client)
            await async_wait_until(lambda: self.camera.stops == [stream])
            self.assertEqual(m.streams, {})

        self.run_async(run())

    def test_reconnects_during_restart(self):
        """
        Clients come and go (cancelled subscribe + unsubscribe) while the
        stream starts: one start, stays for the client left, no leaks
        """
        m = self.manager

        async def run():
            loop = asyncio.get_running_loop()
            self.camera.restart_lock.acquire()
            try:
                keeper = video.VideoClient(loop, opts())
                keep = asyncio.ensure_future(
                    m.subscribe_async(keeper, keeper.options))
                gone = []
                for i in range(20):
                    client = video.VideoClient(loop, opts())
                    sub = asyncio.ensure_future(
                        m.subscribe_async(client, client.options))
                    await asyncio.sleep(0)
                    sub.cancel()
                    m.unsubscribe(client)
                    gone.append(client)
                await asyncio.gather(sub, return_exceptions=True)
                self.assertEqual(len(m.workers.threads), 1)
            finally:
                self.camera.restart_lock.release()
            await keep
            self.assertEqual(len(self.camera.starts), 1)
            stream = self.camera.starts[0]
            await async_wait_until(lambda: stream.pending == 0)
            self.assertEqual(stream.clients, {keeper})
            for client in gone:
                self.assertIsNone(client.stream)
            self.assertEqual(self.camera.stops, [])
            m.unsubscribe(keeper)
            await async_wait_until(lambda: self.camera.stops == [stream])
            self.assertEqual(m.streams, {})

        self.run_async(run())

    def test_all_cancelled_stops(self):
        """
        Every subscriber left while starting: stopped once started
        """
        m = self.manager

        async def run():
            loop = asyncio.get_running_loop()
            self.camera.restart_lock.acquire()
            try:
                client = video.VideoClient(loop, opts())
                sub = asyncio.ensure_future(
                    m.subscribe_async(client, client.options))
                await async_wait_until(lambda: len(self.camera.starts) == 1)
                sub.cancel()
                m.unsubscribe(client)
                with self.assertRaises(asyncio.CancelledError):
                    await sub
            finally:
                self.camera.restart_lock.release()
            stream = self.camera.starts[0]
            await async_wait_until(lambda: self.camera.stops == [stream])
            self.assertEqual(m.streams, {})
            self.assertEqual(stream.clients, set())
            self.assertIsNone(client.stream)

        self.run_async(run())

    def test_start_failure(self):
        m = self.manager

        async def run():
            loop = asyncio.get_running_loop()
            keeper = video.VideoClient(loop, opts(width=200))
            await m.subscribe_async(keeper, keeper.options)
            old = keeper.stream
            self.camera.fail_start = True
            clients = [video.VideoClient(loop, opts()) for _i in range(3)]
            results = await asyncio.gather(*[
                m.subscribe_async(client, opts())
                for client in clients + [keeper]
            ],
                                           return_exceptions=True)
            for result in results:
                self.assertIsInstance(result, video.VideoUnavailable)
            # Keeps its stream
            self.assertIs(keeper.stream, old)
            self.assertEqual(list(m.streams.values()), [old])
            self.assertEqual(self.camera.stops, [])
            # Next try: a new start
            self.camera.fail_start = False
            await m.subscribe_async(clients[0], clients[0].options)
            self.assertEqual(len(m.streams), 2)

        self.run_async(run())

    def test_closest_is_current(self):
        """
        MAX_STREAMS reached and the closest stream is the client's own
        """
        m = self.manager
        m.MAX_STREAMS = 1

        async def run():
            loop = asyncio.get_running_loop()
            client = video.VideoClient(loop, opts(width=100))
            await m.subscribe_async(client, client.options)
            stream = client.stream
            got = await m.subscribe_async(client, opts(width=200))
            self.assertEqual(got["width"], 100)
            self.assertIs(client.stream, stream)
            self.assertEqual(stream.clients, {client})
            await asyncio.sleep(0.05)
            self.assertEqual(self.camera.stops, [])

        self.run_async(run())

    def test_close_during_restart(self):
        m = self.manager

        async def run():
            loop = asyncio.get_running_loop()
            self.camera.restart_lock.acquire()
            try:
                client = video.VideoClient(loop, opts())
                sub = asyncio.ensure_future(
                    m.subscribe_async(client, client.options))
                await async_wait_until(lambda: len(self.camera.starts) == 1)
                tstart = time.monotonic()
                self.assertFalse(await loop.run_in_executor(
                    None, m.close, 0.1))
                self.assertLess(time.monotonic() - tstart, 2.0)
            finally:
                self.camera.restart_lock.release()
            with self.assertRaises(video.VideoUnavailable):
                await sub
            # Started after close: detached anyway
            stream = self.camera.starts[0]
            await async_wait_until(lambda: self.camera.stops == [stream])
            self.assertEqual(m.streams, {})
            with self.assertRaises(video.VideoUnavailable):
                await m.subscribe_async(video.VideoClient(loop, opts()),
                                        opts())
            await async_wait_until(
                lambda: not any(t.is_alive() for t in m.workers.threads))

        self.run_async(run())


class FakeWebSocket:
    """
    Feeds events_rx() messages. receive() returns them in order, then
    waits for more
    """

    def __init__(self):
        self.incoming = asyncio.Queue()
        self.sent = []

    def send_text(self, text):
        self.incoming.put_nowait({"type": "websocket.receive", "text": text})

    async def receive(self):
        return await self.incoming.get()

    async def send_json(self, msg):
        self.sent.append(msg)


class TestEventsStop(unittest.TestCase):
    """
    {"type": "stop"} on /events (api.events_rx) never waits for the default
    executor (ex: busy with video / jog work)
    """

    def test_stop_with_executor_blocked(self):
        stopped = threading.Event()
        ctx = types.SimpleNamespace(
            jogger=mock.Mock(),
            session=types.SimpleNamespace(
                log=lambda msg: None,
                microscope=types.SimpleNamespace(stop=stopped.set)))
        release = threading.Event()

        async def run():
            loop = asyncio.get_running_loop()
            executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            loop.set_default_executor(executor)
            blocked = loop.run_in_executor(None, release.wait, TIMEOUT)
            ws = FakeWebSocket()
            rx = asyncio.ensure_future(api.events_rx(ws, ctx, "owner"))
            try:
                ws.send_text('{"type": "stop"}')
                await async_wait_until(stopped.is_set, timeout=2.0)
                self.assertFalse(blocked.done())
                ctx.jogger.release.assert_called_once_with("owner")
                # Still serving the socket
                ws.send_text('{"type": "ping"}')
                await async_wait_until(lambda: ws.sent)
                self.assertEqual(ws.sent, [{"type": "pong"}])
            finally:
                release.set()
                rx.cancel()
                await asyncio.gather(rx, blocked, return_exceptions=True)

        asyncio.run(asyncio.wait_for(run(), 30.0))

    def test_invalid_json(self):
        ctx = types.SimpleNamespace(jogger=mock.Mock(), session=None)

        async def run():
            ws = FakeWebSocket()
            rx = asyncio.ensure_future(api.events_rx(ws, ctx, "owner"))
            try:
                for text in ("{", "[1]", '{"type": "ping"}'):
                    ws.send_text(text)
                await ws.incoming.put({
                    "type": "websocket.receive",
                    "bytes": b"\xff\xfe"
                })
                await async_wait_until(lambda: len(ws.sent) == 4)
            finally:
                rx.cancel()
                await asyncio.gather(rx, return_exceptions=True)
            self.assertEqual([m["type"] for m in ws.sent],
                             ["error", "error", "pong", "error"])
            self.assertIn("malformed JSON", ws.sent[0]["detail"])

        asyncio.run(asyncio.wait_for(run(), 30.0))


class TestRouteDuringRestart(unittest.TestCase):
    """
    Full app (mock imager): video websockets come and go while the camera
    restarts. STOP and jog on /events still dispatch
    """

    @classmethod
    def setUpClass(cls):
        # Cached per microscope name
        uconfig.usc = None
        cls.session = HeadlessSession(microscope_name="mock-grbl",
                                      imager="mock",
                                      argus_state=False)
        cls.app = make_app(cls.session)
        cls.manager = cls.app.state.web.video
        cls.camera = FakeCamera()
        cls.manager._new_stream = lambda options: FakeStream(
            cls.manager, options, cls.camera)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        if cls.camera.restart_lock.locked():
            cls.camera.restart_lock.release()
        cls.client.__exit__(None, None, None)
        cls.session.shutdown()

    def events_roundtrip(self, ws, msg):
        """
        Send msg then a ping: returns the time until the pong
        """
        tstart = time.monotonic()
        ws.send_json(msg)
        ws.send_json({"type": "ping"})
        while True:
            reply = ws.receive_json()
            self.assertNotEqual(reply["type"], "error", reply)
            if reply["type"] == "pong":
                return time.monotonic() - tstart

    def test_stop_during_restart(self):
        camera = self.camera
        with self.client.websocket_connect(API + "/video?width=320") as vws, \
                self.client.websocket_connect(API + "/events") as ews:
            self.assertEqual(ews.receive_json()["type"], "hello")
            camera.restart_lock.acquire()
            held = True
            try:
                # Reconnects while it starts
                for i in range(8):
                    with self.client.websocket_connect(
                            API + "/video?width=%u" % (400 + 10 * i)):
                        pass
                with self.client.websocket_connect(API +
                                                   "/video?width=640") as ws2:
                    wait_until(lambda: len(camera.starts) >= 2)
                    dt = self.events_roundtrip(ews, {
                        "type": "jog",
                        "axes": {
                            "x": 0.1
                        }
                    })
                    self.assertLess(dt, 2.0)
                    dt = self.events_roundtrip(ews, {"type": "stop"})
                    self.assertLess(dt, 2.0)
                    camera.restart_lock.release()
                    held = False
                    msg = ws2.receive_json()
                    self.assertEqual(msg["type"], "config")
                    # At MAX_STREAMS, even starting branches count and the
                    # server negotiates the closest size instead of a fifth.
                    self.assertIn(msg["options"]["width"],
                                  [640] + list(range(400, 480, 10)))
            finally:
                # Not if locked(): that may be a stream starting
                if held:
                    camera.restart_lock.release()
            msg = vws.receive_json()
            self.assertEqual(msg["type"], "config")
            self.assertEqual(msg["options"]["width"], 320)
            # Video still answers
            vws.send_json({"type": "ping"})
            self.assertEqual(vws.receive_json()["type"], "pong")
        wait_until(lambda: not self.manager.streams)
        # Every stream that started got stopped
        wait_until(lambda: len(camera.stops) == len(camera.starts))

    def test_disconnect_during_encode(self):
        """
        Client leaves while a frame is being encoded: the late frame is
        dropped without error and the stream stops
        """
        camera = self.camera
        encoding = threading.Event()
        release = threading.Event()
        errors = []
        with self.client.websocket_connect(API + "/video?width=330") as ws:
            self.assertEqual(ws.receive_json()["type"], "config")
            stream, = self.manager.streams.values()
            client, = stream.clients

            def encode():
                encoding.set()
                release.wait(TIMEOUT)
                try:
                    stream.publish(b"late frame")
                except Exception as e:
                    errors.append(e)

            encoder = threading.Thread(target=encode, daemon=True)
            encoder.start()
            self.assertTrue(encoding.wait(TIMEOUT))
            stream.publish(b"frame")
            self.assertEqual(ws.receive_bytes(), b"frame")
        wait_until(lambda: client.closed and stream not in self.manager.
                   streams.values())
        release.set()
        encoder.join(TIMEOUT)
        self.assertFalse(encoder.is_alive())
        self.assertEqual(errors, [])
        self.assertIsNone(client.stream)
        self.assertNotIn(client, stream.clients)
        self.assertIsNone(client.frame)
        wait_until(lambda: stream in camera.stops)
        # A fresh connection still streams
        with self.client.websocket_connect(API + "/video?width=330") as ws:
            self.assertEqual(ws.receive_json()["type"], "config")
            stream2, = self.manager.streams.values()
            self.assertIsNot(stream2, stream)
            stream2.publish(b"again")
            self.assertEqual(ws.receive_bytes(), b"again")
        wait_until(lambda: not self.manager.streams)


if __name__ == "__main__":
    unittest.main()
