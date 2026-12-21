"""
Temporary camera resolution for fast frames (autofocus, minimap explore,
pushbroom): binned modes of the selected one so the field of view stays
Qt free

Session interface used (ArgusCommon, HeadlessSession, see SessionGeometry):
    resolution_selector(), set_camera_resolution(), imager, usc
"""

import threading
import time

import numpy as np

# Cameras re-adjust exposure / gain after a restart (HY-800B auto exposure:
# ~3 % brightness steps every 0.2 s for 0.7 - 1.2 s, then wanders +- 3 %)
# Settled: back to the brightness before the switch, within SETTLE_TOL
# (fraction), two frames in a row
SETTLE_TOL = 0.03
# ... or steady (within SETTLE_TOL) this long: binned modes can be brighter
SETTLE_HOLD = 0.5
# Give up waiting (seconds)
SETTLE_MAX = 2.0
# Switch + settle estimate until one was measured (lip-vm2: 0.3 - 0.55 s
# switch, settled 0.7 s later)
TSWITCH = 1.0
# Busy reasons a hold may switch through (see GstImagerPipeline.geometry_busy()):
# autofocus switches its own resolution
ALLOW_BUSY = ("autofocus", )

_holds_lock = threading.Lock()


def binned_resolutions(resolutions, wh):
    """
    Camera modes seeing the same field of view as wh, no bigger, largest
    first: same aspect ratio and evenly dividing the largest such mode.
    Others may see a different part of the sensor (field of view isn't
    recalculated per resolution)
    resolutions: [(w, h), ...] the camera can select
    Empty if wh itself isn't a binned mode
    """
    cw, ch = wh
    same = [(w, h) for w, h in resolutions if w * ch == h * cw]
    if not same:
        return []
    biggest = max(same)[0]
    if biggest % cw:
        return []
    return sorted([(w, h) for w, h in same if w <= cw and biggest % w == 0],
                  reverse=True)


def frame_luma(image):
    """Mean brightness of a PIL image (subsampled)"""
    factor = max(1, min(image.size) // 64)
    return float(np.asarray(image.reduce(factor).convert("L")).mean())


class CameraHold:
    """
    Temporary camera resolution switches, put back when the outermost hold
    exits: nested holds (ex: XY3P autofocusing three corners) don't switch
    back and forth
    No-op if the camera can't select resolution (ex: picam2, mock)
    Get the session's with camera_hold()

    with camera_hold(session) as hold:
        hold.switch(wh, log)
    """
    def __init__(self, session):
        self.session = session
        self.lock = threading.Lock()
        self.depth = 0
        # (selector override, (w, h), log) to put back, None if not switched
        self.restore = None
        # Seconds a switch takes, settling included (running average: settling
        # varies, ex: lip-vm2 0.7 - 2.4 s)
        self.tswitch = TSWITCH

    def __enter__(self):
        with self.lock:
            self.depth += 1
        return self

    def __exit__(self, *_args):
        with self.lock:
            self.depth -= 1
            if self.depth:
                return False
            restore, self.restore = self.restore, None
        if restore is None:
            return False
        override, wh, log = restore
        selector = self.selector()
        if selector is None or tuple(selector.selected_wh()) == wh:
            return False
        try:
            before = self.luma()
            self.session.set_camera_resolution(override,
                                               persist=False,
                                               allow_busy=ALLOW_BUSY)
            self.wait_settled(log, before)
        except Exception as e:
            log("ERROR: failed to restore camera resolution %ux%u: %s" %
                (wh[0], wh[1], e))
        return False

    def selector(self):
        """ResolutionSelector if the camera can switch now, else None"""
        selector = self.session.resolution_selector()
        if selector is None or not selector.can_select():
            return None
        return selector

    def current_wh(self):
        return tuple(self.selector().selected_wh())

    def base_wh(self):
        """Resolution the hold puts back (the user's choice)"""
        with self.lock:
            if self.restore is not None:
                return self.restore[1]
        return self.current_wh()

    def resolutions(self):
        """
        Modes to pick from: binned_resolutions() of base_wh()
        Empty if the camera can't switch
        """
        selector = self.selector()
        if selector is None:
            return []
        return binned_resolutions([(r["width"], r["height"])
                                   for r in selector.resolutions],
                                  self.base_wh())

    def cropped_wh(self, wh):
        """Frame size (after crop) at camera resolution wh"""
        cw = self.current_wh()[0]
        crop_w, crop_h = self.session.usc.imager.cropped_wh()
        return (crop_w * wh[0] / cw, crop_h * wh[0] / cw)

    def switch(self, wh, log, what="camera"):
        """
        Switch to wh and wait for frames to settle, inside the hold
        wh: (w, h), None to keep the current one
        Logs and keeps the current resolution if the camera refuses (ex:
        recording)
        Returns True if switched
        """
        assert self.depth > 0, "switch() outside of the hold"
        selector = self.selector()
        if wh is None or selector is None:
            return False
        wh = tuple(wh)
        current = tuple(selector.selected_wh())
        if wh == current:
            return False
        with self.lock:
            if self.restore is None:
                self.restore = (selector.override, current, log)
        tstart = time.time()
        before = self.luma()
        try:
            self.session.set_camera_resolution(wh,
                                               persist=False,
                                               allow_busy=ALLOW_BUSY)
        except Exception as e:
            log("%s: keeping camera at %ux%u: %s" %
                (what, current[0], current[1], e))
            return False
        self.wait_settled(log, before)
        dt = time.time() - tstart
        self.tswitch = (self.tswitch + dt) / 2
        log("%s: camera %ux%u (was %ux%u, %0.2f s)" %
            (what, wh[0], wh[1], current[0], current[1], dt))
        return True

    def luma(self):
        return frame_luma(self.session.imager.get().image)

    def wait_settled(self, log, before):
        """
        Grab frames (at the new resolution, see GstImager) until their
        brightness settles
        before: brightness before the switch
        """
        tstart = time.time()
        history = []
        while time.time() - tstart < SETTLE_MAX:
            capim = self.session.imager.get()
            t = getattr(capim, "t_arrival", None) or time.time()
            history.append((t, frame_luma(capim.image)))
            if len(history) >= 2 and all(
                    abs(luma - before) <= SETTLE_TOL * max(before, 1.0)
                    for _t, luma in history[-2:]):
                return
            if history[0][0] > t - SETTLE_HOLD:
                continue
            recent = [luma for tl, luma in history if tl >= t - SETTLE_HOLD]
            if max(recent) - min(recent) <= SETTLE_TOL * max(recent):
                return
        log("WARNING: camera brightness still changing %0.1f s after switching resolution"
            % (SETTLE_MAX, ))


def camera_hold(session):
    """The session's CameraHold"""
    with _holds_lock:
        hold = getattr(session, "_camera_hold", None)
        if hold is None:
            hold = CameraHold(session)
            session._camera_hold = hold
        return hold
