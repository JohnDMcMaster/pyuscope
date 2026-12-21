#!/usr/bin/env -S uv run
"""
pushbroom.Sweeper against a fake stage that moves in real time (with backlash
compensation overshoots) and a camera rendering a known sample there
"""

import queue
import threading
import time
import types
import unittest

import cv2
import numpy as np
from PIL import Image

from uscope import pushbroom
from uscope.microscope import MicroscopeStop
from uscope.minimap import Minimap

MM_PER_PIX = 0.01
# Frame size (map pixels)
W = 128
H = 72
# Sample size (map pixels), stage (0, 0) at its lower left
WORLD_W = 700
WORLD_H = 500


class FakeMotion:
    def __init__(self):
        self.status_cbs = []

    def register_status_cb(self, cb):
        self.status_cbs.append(cb)

    def unregister_status_cb(self, cb):
        self.status_cbs.remove(cb)

    def backlash_compensation(self):
        return {"x": -1, "y": -1}

    def get_max_velocities(self):
        return {"x": 3000.0, "y": 3000.0}

    def get_max_accelerations(self):
        return {"x": 15.0, "y": 30.0}


class FakeMotionThread:
    """
    Moves in real time as BacklashMM runs them (compensation -1: moves
    toward + overshoot by the backlash and come back)
    """
    VELOCITY = 20.0
    # Status report period
    DT = 0.01

    def __init__(self, backlash, pos):
        self.motion = FakeMotion()
        self.backlash = backlash
        self.lock = threading.Lock()
        self.motor = dict(pos)
        self.halting = False
        # (start time, src, dst, seconds) of the leg in progress
        self.current = None
        self.queue = queue.Queue()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        while True:
            f, callback, done = self.queue.get()
            try:
                ret = f()
            except BaseException as e:
                ret = e
            if callback:
                callback(None, None, ret)
            if done:
                done.set()

    def update(self):
        """Position now (moving continuously along the current leg)"""
        with self.lock:
            leg = self.current
            if leg is not None:
                t0, src, dst, duration = leg
                f = min(1.0, (time.time() - t0) / duration)
                for k, v in dst.items():
                    self.motor[k] = src[k] + (v - src[k]) * f
            return dict(self.motor)

    def leg(self, pos, velocity):
        src = dict(self.motor)
        dist = max(abs(v - src[k]) for k, v in pos.items())
        with self.lock:
            self.current = (time.time(), src, dict(pos),
                            max(dist / velocity, 1e-3))
        try:
            while True:
                if self.halting:
                    raise MicroscopeStop("halted")
                time.sleep(self.DT)
                motor = self.update()
                for cb in list(self.motion.status_cbs):
                    cb({"pos": motor})
                if all(motor[k] == v for k, v in pos.items()):
                    return
        finally:
            with self.lock:
                self.current = None

    def move(self, pos, velocity):
        velocity = velocity or self.VELOCITY
        over = {
            k: v + self.backlash
            for k, v in pos.items() if v > self.motor[k]
        }
        if over:
            self.leg(dict(pos, **over), velocity)
        self.leg(pos, velocity)
        return dict(self.motor)

    def move_absolute(self,
                      pos,
                      block=False,
                      callback=None,
                      done=None,
                      velocity=None):
        self.queue.put((lambda: self.move(pos, velocity), callback, done))

    def halt_move(self, block=False, callback=None, done=None):
        self.halting = True

        def cancel():
            self.halting = False

        self.queue.put((cancel, callback, done))

    def pos(self):
        done = threading.Event()
        ret = []
        self.queue.put(
            (lambda: dict(self.motor), lambda _c, _a, r: ret.append(r), done))
        done.wait()
        return ret[0]

    def get_pos_cache(self):
        return dict(self.motor)


class FakeImager:
    def __init__(self, motion_thread, world):
        self.motion_thread = motion_thread
        self.world = world

    def get(self, **_kwargs):
        time.sleep(0.004)
        t = time.time()
        pos = self.motion_thread.update()
        return types.SimpleNamespace(image=Image.fromarray(
            frame(self.world, pos["x"], pos["y"])),
                                     t_arrival=t)


class FakeStopEvent:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def poll(self):
        pass


def frame(world, x, y, w=W, h=H):
    """Frame (as taken: image up is +Y) centered at stage x, y"""
    u0 = int(round(x / MM_PER_PIX - w / 2))
    v0 = int(round((WORLD_H * MM_PER_PIX - y) / MM_PER_PIX - h / 2))
    return np.ascontiguousarray(world[v0:v0 + h, u0:u0 + w])


class TestSweeper(unittest.TestCase):
    def setUp(self):
        rng = np.random.default_rng(4)
        noise = rng.normal(128, 60, (WORLD_H, WORLD_W, 3))
        self.world = np.clip(cv2.GaussianBlur(noise, (0, 0), 1.5), 0,
                             255).astype(np.uint8)

    def sweeper(self, rows, backlash, start):
        mt = FakeMotionThread(backlash, start)
        session = types.SimpleNamespace(
            motion_thread=mt,
            imager=FakeImager(mt, self.world),
            resolution_selector=lambda: None,
        )
        args = {
            "rows": rows,
            "direction": -1,
            "velocity": 2.0,
            "mm_per_pix": MM_PER_PIX,
            "downscaler": Minimap(MM_PER_PIX),
            "x_view": W * MM_PER_PIX,
            "latency": 0.0,
        }
        return pushbroom.Sweeper(session, args, log=lambda _s: None), mt

    def check_pastes(self, pastes):
        """
        Each strip is about where the sample has it: frame shifts run a bit
        short (phase correlation bias), 2 pixels
        """
        self.assertTrue(pastes)
        for strip, x, y in pastes:
            h, w = strip.shape[:2]
            best = None
            for du in range(-5, 6):
                for dv in range(-5, 6):
                    want = frame(self.world, x + du * MM_PER_PIX,
                                 y - dv * MM_PER_PIX, w, h)
                    err = np.abs(want.astype(int) - strip).mean()
                    if best is None or err < best[0]:
                        best = (err, du, dv)
            self.assertLessEqual(abs(best[1]), 2, (x, y, best))
            self.assertLessEqual(abs(best[2]), 2, (x, y, best))

    def run_sweep(self, row, backlash, start, stop_at=None):
        """Return (row result, frames passed to on_frame)"""
        sweeper, mt = self.sweeper([row], backlash, start)
        results = []
        seen = []

        def on_frame(i, row, small, along):
            seen.append(along)
            d = 1 if row["end"] > row["start"] else -1
            return (stop_at is not None and along is not None
                    and d * (along - stop_at) > 0)

        sweeper.run(FakeStopEvent(), results.append, on_frame)
        self.assertEqual(len(results), 1)
        return results[0], seen, mt

    def test_halt_x(self):
        """+X (against the compensation) stopped early"""
        row = {"y": 2.5, "start": 1.0, "end": 6.0}
        start = {"x": 0.6, "y": 2.5}
        result, seen, mt = self.run_sweep(row, 0.05, start, stop_at=3.0)
        # Start frame first, at the row start
        self.assertEqual(seen[0], 1.0)
        self.assertTrue(row["halted"])
        # End where it stopped, a bit past the request: halted in the
        # backlash overshoot leg
        self.assertEqual(row["end"], mt.motor["x"])
        self.assertGreater(row["end"], 3.0)
        self.assertLess(row["end"], 3.3)
        self.check_pastes(result["pastes"])
        self.assertIn("stopped early", result["log"])

    def test_halt_y(self):
        """+Y sweep stopped early: frames placed along Y"""
        row = {"axis": "y", "x": 3.0, "start": 1.0, "end": 4.5}
        start = {"x": 3.0, "y": 0.6}
        result, _seen, mt = self.run_sweep(row, 0.05, start, stop_at=3.0)
        self.assertTrue(row["halted"])
        self.assertEqual(row["end"], mt.motor["y"])
        self.assertGreater(row["end"], 3.0)
        self.assertLess(row["end"], 3.3)
        for _strip, x, _y in result["pastes"]:
            self.assertEqual(x, 3.0)
        self.check_pastes(result["pastes"])

    def test_full_x(self):
        """-X (with the compensation) to the end"""
        row = {"y": 2.0, "start": 4.0, "end": 1.0}
        result, _seen, mt = self.run_sweep(row, 0.05, {"x": 4.5, "y": 2.0})
        self.assertNotIn("halted", row)
        self.assertEqual(row["end"], 1.0)
        self.check_pastes(result["pastes"])

    def test_on_frame_raises(self):
        """The sweep is halted, not left running"""
        row = {"y": 2.5, "start": 1.0, "end": 6.0}
        sweeper, mt = self.sweeper([row], 0.0, {"x": 1.0, "y": 2.5})

        def on_frame(i, row, small, along):
            if along is not None and along > 2.0:
                raise ValueError("boom")

        with self.assertRaises(ValueError):
            sweeper.run(FakeStopEvent(), lambda _r: None, on_frame)
        mt.pos()
        self.assertLess(mt.motor["x"], 3.0)

    def test_camera(self):
        """
        Lowest resolution still filling map frames (128 pixels), put back
        after, also when the sweep fails
        """
        from test_camera_hold import FakeSelector, LIP_VM2
        row = {"y": 2.5, "start": 1.0, "end": 6.0}
        sweeper, mt = self.sweeper([row], 0.0, {"x": 1.0, "y": 2.5})
        session = sweeper.session
        selector = FakeSelector(session, LIP_VM2, (3840, 2160))
        sets = []

        def set_camera_resolution(wh, persist=True, allow_busy=()):
            sets.append((wh, persist))
            selector.override = wh

        session.resolution_selector = lambda: selector
        session.set_camera_resolution = set_camera_resolution
        session.usc = types.SimpleNamespace(imager=types.SimpleNamespace(
            cropped_wh=lambda: (selector.selected_wh()[0] * 3 // 4,
                                selector.selected_wh()[1])))

        def on_frame(i, row, small, along):
            self.assertEqual(selector.selected_wh(), (640, 360))
            if along is not None and along > 2.0:
                raise ValueError("boom")

        with self.assertRaises(ValueError):
            sweeper.run(FakeStopEvent(), lambda _r: None, on_frame)
        self.assertEqual(sets, [((640, 360), False), (None, False)])


class TestHelpers(unittest.TestCase):
    def test_stopping_distance(self):
        motion = FakeMotion()
        # lip-vm2: halted at 4.664 mm/s stopped 0.97 mm on
        self.assertAlmostEqual(pushbroom.stopping_distance(motion, 4.664, "x"),
                               0.97,
                               delta=0.03)
        self.assertAlmostEqual(pushbroom.stopping_distance(motion, 2.0, "y"),
                               2.0 * pushbroom.HALT_LATENCY + 4.0 / 60.0)

    def test_sweep_velocity(self):
        motion = FakeMotion()
        motion.get_max_velocities = lambda: {"x": 600.0, "y": 120.0}
        self.assertEqual(pushbroom.sweep_velocity(motion, 1.0, 4.0), 4.0)
        # mm / min: the slowest axis swept
        self.assertEqual(
            pushbroom.sweep_velocity(motion, 1.0, 4.0, ("x", "y")), 2.0)
        self.assertEqual(pushbroom.sweep_velocity(motion, 1.0, None), 10.0)


if __name__ == "__main__":
    unittest.main()
