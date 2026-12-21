"""
Pushbroom imaging: sweep rows grabbing frames as fast as the camera delivers
and place them by image shifts fused with stage status
Map resolution only (see uscope/minimap.py): frames are a little blurred

Used by the minimap tab (explore) and die setup (rough die mosaic)
session: ArgusCommon or HeadlessSession
"""

from uscope.minimap import (PositionTimeline, PushbroomRow, fit_latency,
                            frame_shifts, fuse_positions, pushbroom_gray,
                            pushbroom_resolution, pushbroom_time)

import math
import threading
import time

import numpy as np

# Vibration from the move to the start of a row
TSETTLE = 0.2
# Camera resolution switch (lip-vm2: 0.3 - 0.5 s measured)
TCAMERA = 0.5
# Use a row's latency fit if frames dead reckon within this many fields of view
FIT_MAX_ERR = 0.05
# Correlate / fit latency rounds per row
FIT_PASSES = 2
# Narrower frames can't be correlated reliably: place by stage status
FIT_MIN_PIX = 32
# Frame shifts further than this (fraction of width) from the stage's are
# image correlation failures
MAX_RESIDUAL = 0.1


def sweep_velocity(motion, fov_w, fovs):
    """
    Sweep velocity (mm / sec)
    fovs: fields of view per second, None => axis max
    """
    # GRBL convention: mm / min
    vmax = motion.get_max_velocities()["x"] / 60.0
    if fovs is None:
        return vmax
    return min(fovs * fov_w, vmax)


def sweep_direction(motion):
    """
    Sweep the way moves take up backlash so frames line up with still frames
    Compensated moves the other way overshoot at full speed
    """
    return motion.backlash_compensation().get("x") or -1


def camera_wh(session, x_view, mm_per_pix):
    """Resolution pushbroom would switch the camera to, or None"""
    selector = session.resolution_selector()
    if selector is None or not selector.can_select():
        return None
    min_w = int(math.ceil(x_view / mm_per_pix))
    return pushbroom_resolution([(r["width"], r["height"])
                                 for r in selector.resolutions],
                                tuple(selector.selected_wh()),
                                session.usc.imager.cropped_wh()[0], min_w)


def estimate(session, rows, velocity, camera):
    """
    Seconds: moves as the motion controller and backlash compensation
    will run them, still frames, camera resolution switch
    camera: camera_wh()
    """
    motion = session.motion_thread.motion
    pos = session.motion_thread.get_pos_cache()
    if not pos or "x" not in pos or "y" not in pos:
        pos = {"x": rows[0]["start"], "y": rows[0]["y"]}
    # Still frames at each end of a row (at the starting latency guess)
    still = TSETTLE + session.usc.imager.frame_latency()
    t = pushbroom_time(rows, pos, velocity, motion.estimate_move_time,
                       2 * still)
    if camera is not None:
        t += 2 * TCAMERA
    return t


class Sweeper:
    """
    Image rows (see uscope.minimap.pushbroom_rows()) on the calling thread
    args:
        rows, direction, velocity (mm / sec), mm_per_pix (map)
        downscaler: Minimap (only downscale() is used)
        x_view: field of view width (mm)
        latency: starting camera latency guess (seconds)
    """
    def __init__(self, session, args, log=None):
        self.session = session
        self.args = args
        self.log = log or session.microscope.log

    def grab(self, frames):
        args = self.args
        capim = self.session.imager.get(recover_errors=False, timeout=5.0)
        # Mock imagers don't timestamp frames
        t = capim.t_arrival or time.time()
        w, h = capim.image.size
        fov_w = args["x_view"]
        frames.append((t, args["downscaler"].downscale(capim.image, fov_w,
                                                       fov_w * h / w)))

    def still(self, frames, latency):
        """
        Grab until a frame exposed after the stage stopped arrives
        latency: best estimate so far (fit to the last row)
        """
        t_still = time.time() + TSETTLE + max(latency, 0.0)
        while True:
            self.grab(frames)
            if frames[-1][0] >= t_still:
                return

    def move(self, row):
        """Start moving to the start of a row. Return a function to wait for it"""
        done = threading.Event()
        result = []
        self.session.motion_thread.move_absolute(
            {
                "x": row["start"],
                "y": row["y"]
            },
            callback=lambda _command, _args, ret: result.append(ret),
            done=done)

        def wait():
            done.wait()
            if result and isinstance(result[0], BaseException):
                raise result[0]

        return wait

    def sweep(self, se, row, latency):
        """
        Sweep one row, return [(arrival time, map resolution frame), ...]
        The first and last frames are still at the row's start / end
        """
        frames = []
        self.still(frames, latency)
        # Frames from before were exposed while moving to the row
        del frames[:-1]
        done = threading.Event()
        result = []
        self.session.motion_thread.move_absolute(
            {"x": row["end"]},
            velocity=self.args["velocity"],
            callback=lambda _command, _args, ret: result.append(ret),
            done=done)
        while not done.is_set():
            self.grab(frames)
        if isinstance(result[0], BaseException):
            raise result[0]
        se.poll()
        self.still(frames, latency)
        return frames

    def place(self, frames, timeline, row, latency):
        """
        Stage x of each frame (None if unknown)
        Return (xs, latency, latency fit (latency, error mm) or None,
        frame shifts dropped as aliased or None if frames weren't correlated)
        """
        args = self.args
        mm_per_pix = args["mm_per_pix"]
        times = [t for t, _small in frames]

        def from_timeline(latency):
            ret = []
            for t in times:
                xy = timeline.at(t - latency)
                ret.append(None if xy is None else xy[0])
            return ret

        width = frames[0][1].shape[1]
        if width < FIT_MIN_PIX:
            return from_timeline(latency), latency, None, None
        grays = [pushbroom_gray(small) for _t, small in frames]
        # Steady speed shifts don't depend on latency but speeding up / slowing
        # down do: refine the guess so they don't alias
        for _i in range(FIT_PASSES):
            xs = []
            for x in from_timeline(latency):
                if x is None:
                    x = xs[-1] if xs else row["start"]
                xs.append(x)
            expected = [-(b - a) / mm_per_pix for a, b in zip(xs, xs[1:])]
            shifts = frame_shifts(grays,
                                  expected,
                                  max_residual=MAX_RESIDUAL * width)
            fit = fit_latency(times, shifts, timeline, mm_per_pix,
                              row["start"], row["end"])
            if fit is None or fit[1] > FIT_MAX_ERR * args["x_view"]:
                fit = None
                break
            latency = fit[0]
        xs, dropped = fuse_positions(from_timeline(latency), shifts,
                                     mm_per_pix, row["start"], row["end"])
        return xs, latency, fit, dropped

    def pastes(self, frames, xs, row):
        """[(strip, x, y), ...] to paste for a swept row"""
        mm_per_pix = self.args["mm_per_pix"]
        placed = [(x, small) for x, (_t, small) in zip(xs, frames)
                  if x is not None]
        if not placed:
            return []
        width = placed[0][1].shape[1]
        strips = PushbroomRow(row["start"], row["end"], self.args["direction"])
        ret = []
        y = row["y"]
        for i, col0, col1 in strips.strips([x for x, _small in placed], width,
                                           mm_per_pix):
            x, small = placed[i]
            # Strip center relative to the frame center
            x += ((col0 + col1) / 2 - width / 2) * mm_per_pix
            ret.append((np.ascontiguousarray(small[:, col0:col1]), x, y))
        return ret

    def run(self, se, on_row):
        """
        Sweep each row of args["rows"]
        on_row(row result): called after each row is placed, result:
            i, n, row, pastes [(strip, x, y), ...], log (text)
            May append to args["rows"] (ex: until the area is covered)
            Return False to stop after this row
        Raises MicroscopeStop on se
        """
        rows = self.args["rows"]
        timeline = PositionTimeline()

        def motion_status(motion_status):
            pos = motion_status.get("pos", {})
            if "x" in pos and "y" in pos:
                timeline.add(time.time(), pos)

        motion = self.session.motion_thread.motion
        motion.register_status_cb(motion_status)
        latency = self.args["latency"]
        restore_wh = None
        try:
            with se:
                restore_wh = self.camera()
                wait_move = self.move(rows[0])
                i = 0
                while i < len(rows):
                    row = rows[i]
                    wait_move()
                    se.poll()
                    frames = self.sweep(se, row, latency)
                    # Still at the end of the row until the next move
                    timeline.hold(time.time())
                    # Place this row's frames while moving to the next
                    moving = i + 1 < len(rows)
                    if moving:
                        wait_move = self.move(rows[i + 1])
                    xs, latency, fit, dropped = self.place(
                        frames, timeline, row, latency)
                    result = {
                        "i":
                        i,
                        "n":
                        len(rows),
                        "row":
                        row,
                        "pastes":
                        self.pastes(frames, xs, row),
                        "log":
                        "pushbroom row %u / %u: %u frames (%s), latency %0.3f s (%s)"
                        %
                        (i + 1, len(rows), len(frames), "stage status only"
                         if dropped is None else "%u image shifts dropped" %
                         (dropped, ), latency, "fit error %0.1f um" %
                         (fit[1] * 1000, ) if fit else "not fit, using last"),
                    }
                    if on_row(result) is False:
                        if moving:
                            wait_move()
                        break
                    i += 1
                    if not moving and i < len(rows):
                        wait_move = self.move(rows[i])
        finally:
            motion.unregister_status_cb(motion_status)
            if restore_wh is not None:
                try:
                    self.session.set_camera_resolution(restore_wh[0],
                                                       persist=False)
                except Exception as e:
                    self.log("pushbroom: failed to restore camera resolution: %s"
                             % (e, ))

    def camera(self):
        """
        Temporarily switch to the lowest camera resolution that still fills
        map frames: higher frame rate => smaller steps between frames
        Return (resolution to restore, ) or None if not switched
        """
        session = self.session
        selector = session.resolution_selector()
        if selector is None or not selector.can_select():
            return None
        current = tuple(selector.selected_wh())
        wh = camera_wh(session, self.args["x_view"], self.args["mm_per_pix"])
        if wh is None:
            return None
        restore = selector.override
        try:
            session.set_camera_resolution(wh, persist=False)
        except Exception as e:
            self.log("pushbroom: keeping camera at %ux%u: %s" %
                     (current[0], current[1], e))
            return None
        self.log("pushbroom: camera %ux%u (was %ux%u)" %
                 (wh[0], wh[1], current[0], current[1]))
        return (restore, )
