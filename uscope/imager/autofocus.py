import contextlib
import time

import cv2 as cv
import numpy as np
from uscope.imager.camera_hold import camera_hold
from uscope.imagep.util import RC_CONST
from uscope.microscope import StopEvent

# Median blur kernel (pixels) at the user's camera resolution
# Scaled down with the binning when autofocus lowers it
BLUR = 9
# Scored part of the frame: the center, this fraction of each side
SCORE_FRACTION = 1 / 3
# Coarse passes: pixels across the short side of the scored region
COARSE_MIN_PIX = 100
# Fine passes: camera pixels per optical resolution element (Nyquist)
FINE_PIX_PER_RES = 2.0
# Frames arriving within this many frame periods of the stage settling may
# have been exposed before (lip-vm2 3840x2160: 2 frames, 640x360: 1)
FRAME_LAG = 2
# Back to back frames timed to measure the frame period
FRAME_PROBE = 3
# Samples per pass (see coarse_parameters() / fine_parameters())
PASS_SAMPLES = 7


class AutofocusError(Exception):
    """
    Autofocus could not pick a position (ex: flat / saturated sweep)
    """
    pass


def scaled_blur(binning):
    """
    BLUR for frames binning times smaller than the user's (odd, 1 => none)
    """
    return 2 * int(round((BLUR / binning - 1) / 2)) + 1


def focus_score(im_pil, blur=BLUR):
    """
    Sharpness of the center of a PIL image
    Laplacian variance relative to brightness: auto exposure changing
    during a sweep doesn't move the peak
    """
    width, height = im_pil.size
    left = (width - width * SCORE_FRACTION) / 2
    top = (height - height * SCORE_FRACTION) / 2
    im_pil = im_pil.crop((left, top, width - left, height - top))
    image = np.array(im_pil)[:, :, ::-1].copy()
    if blur > 1:
        image = cv.medianBlur(image, blur)
    laplacian = cv.Laplacian(image, cv.CV_64F)
    return laplacian.var() / max(float(image.mean()), 1.0)**2


def score_images(images_iter, log=None, verbose=False, blur=BLUR):
    """
    Return [(key, score), ...] in iteration order: every sample is kept
    blur: median blur kernel, see scaled_blur()
    """
    if not log:

        def log(s):
            print(s)

    samples = []
    verbose and log(" AF choose")
    for fni, (imagek, im_pil) in enumerate(images_iter):
        score = focus_score(im_pil, blur=blur)
        verbose and log("  AF choose %u (%0.6f): %0.3f" % (fni, imagek, score))
        samples.append((imagek, score))
    return samples


def optical_resolution(na):
    """mm, Rayleigh criterion at 400 nm (as the focus step size)"""
    return RC_CONST * 400 / (2 * na) / 1e6


def autofocus_resolutions(modes, base_wh, base_cropped_wh, x_view, na):
    """
    Lowest camera resolutions good enough for each pass
    modes: [(w, h), ...] binned modes of base_wh, see binned_resolutions()
    base_cropped_wh: frame size after crop at base_wh
    x_view: field of view width (mm) of the cropped frame
    Coarse: COARSE_MIN_PIX across the scored region
    Fine: that and pixels no bigger than the optical resolution /
        FINE_PIX_PER_RES
    Return (coarse (w, h), fine (w, h)), never above base_wh
    """
    base_wh = tuple(base_wh)

    def cropped(wh):
        scale = wh[0] / base_wh[0]
        return base_cropped_wh[0] * scale, base_cropped_wh[1] * scale

    modes = [tuple(wh) for wh in modes if wh[0] <= base_wh[0]] or [base_wh]
    coarse = [
        wh for wh in modes
        if min(cropped(wh)) * SCORE_FRACTION >= COARSE_MIN_PIX
    ]
    pix_max = optical_resolution(na) / FINE_PIX_PER_RES
    fine = [wh for wh in coarse if x_view / cropped(wh)[0] <= pix_max]
    return (min(coarse) if coarse else max(modes),
            min(fine) if fine else max(modes))


def autofocus_plan(current_wh,
                   coarse_wh,
                   fine_wh,
                   base_wh,
                   frame_time,
                   tswitch,
                   restore,
                   samples=PASS_SAMPLES):
    """
    Camera resolution for the (coarse, fine) passes: the quickest of
    staying put or switching, a switch costs tswitch seconds
    coarse_wh / fine_wh: lowest usable, see autofocus_resolutions()
    frame_time(wh): seconds each sample spends on frames at wh,
        None if unknown => stay at current_wh
    restore: the camera goes back to base_wh afterwards (switch counted)
    """
    current_wh = tuple(current_wh)
    if frame_time is None:
        return current_wh, current_wh
    fines = {tuple(fine_wh)}
    # Already fine enough: no need to go anywhere for the fine pass
    if current_wh >= tuple(fine_wh):
        fines.add(current_wh)
    best = None
    for f in fines:
        for c in {tuple(coarse_wh), f, current_wh}:
            if c > f:
                continue
            switches = (c != current_wh) + (f != c)
            if restore:
                switches += f != tuple(base_wh)
            t = switches * tswitch + samples * (frame_time(c) + frame_time(f))
            key = (t, switches, c != current_wh)
            if best is None or key < best[0]:
                best = (key, (c, f))
    return best[1]


def best_run(scores, strict=True):
    """
    Return (first, last) indices of the highest scoring run of samples
    Ties are kept: adjacent equal maxima form one run
    strict: raise AutofocusError if there is no single peak:
        every sample scores the same (ex: blank or saturated images)
        or the maximum occurs at separated positions
    Otherwise the first highest run is used
    """
    best = max(scores)
    indices = [i for i, score in enumerate(scores) if score == best]
    if strict:
        if min(scores) == best:
            raise AutofocusError(
                "flat focus sweep (blank or saturated images?)")
        if indices[-1] - indices[0] + 1 != len(indices):
            raise AutofocusError(
                "ambiguous focus sweep: separated equal peaks")
    last = indices[0]
    while last + 1 < len(scores) and scores[last + 1] == best:
        last += 1
    return indices[0], last


def choose_best_image(images_iter,
                      log=None,
                      verbose=False,
                      strict=False,
                      blur=BLUR):
    """
    Return (key, index) of the sharpest image
    Equal scores resolve to the middle of the highest run
    strict: see best_run()
    blur: see score_images()
    """
    samples = score_images(images_iter, log=log, verbose=verbose, blur=blur)
    first, last = best_run([score for _k, score in samples], strict=strict)
    fni = (first + last) // 2
    k = samples[fni][0]
    verbose and (log or print)(" AF choose winner: %s" % k)
    return k, fni


class Autofocus:
    """
    session: lets autofocus lower the camera resolution (see CameraHold)
        None: frames at the current resolution (ex: a scan owns the camera)
    """

    # FIXME: pass in a Microscope object w/ correct / thread safe objects
    def __init__(self,
                 microscope,
                 move_absolute,
                 pos,
                 imager,
                 kinematics,
                 log,
                 poll=None,
                 session=None):
        self.microscope = microscope
        self.session = session
        self.log = log
        self.move_absolute = move_absolute
        self.pos = pos
        self.imager = imager
        self.kinematics = kinematics
        self.poll = poll
        # Last auto_focus_pass() peak touched the first or last image
        self.last_at_end = False
        # Which: "first", "last" or None
        self.last_end = None
        # CameraHold while coarse() runs, None if not switching
        self.hold = None
        # Resolution the user picked / frames are at
        self.base_wh = None
        self.frame_wh = None
        self.blur = BLUR
        # Frame period (seconds) at frame_wh, None if frames aren't timestamped
        self.frame_period = None
        # Seconds scoring a frame took
        self.tscore = 0.0

    def move_absolute_wait(self, pos):
        self.move_absolute(pos, block=True)
        self.kinematics.wait_autofocus()

    def settled_image(self):
        """
        Image exposed after the stage settled (call right after
        move_absolute_wait()): frames still in the pipeline may predate it
        """
        lag = FRAME_LAG * (self.frame_period or 0.0)
        tsettled = time.time()
        while True:
            capim = self.imager.get()
            t = getattr(capim, "t_arrival", None)
            if t is None or t >= tsettled + lag:
                return capim.image

    def measure_frames(self):
        """
        Frame period and scoring time at the current resolution
        """
        times = []
        image = None
        for _i in range(FRAME_PROBE):
            capim = self.imager.get()
            image = capim.image
            t = getattr(capim, "t_arrival", None)
            if t is None:
                break
            times.append(t)
        self.frame_period = min(np.diff(times)) if len(times) > 1 else None
        tstart = time.time()
        focus_score(image, blur=self.blur)
        self.tscore = time.time() - tstart

    def frame_time(self):
        """Seconds each sample spends on frames at the current resolution"""
        return FRAME_LAG * self.frame_period + self.tscore

    def use_camera(self, wh):
        """
        Frames at camera resolution wh from here on (None: current)
        Scoring follows the binning
        """
        # Not controlling the camera (see plan_camera())
        if self.base_wh is None:
            return
        switched = self.hold.switch(wh, self.log, "autofocus")
        self.frame_wh = self.hold.current_wh()
        self.blur = scaled_blur(self.base_wh[0] / self.frame_wh[0])
        if switched:
            self.measure_frames()

    def plan_camera(self, objective_config):
        """
        Camera resolution for the (coarse, fine) passes, (None, None) to keep
        the current one
        """
        self.base_wh = None
        self.blur = BLUR
        self.measure_frames()
        hold = self.hold
        na = objective_config.get("na")
        x_view = objective_config.get("x_view")
        if hold is None or not na or not x_view:
            return None, None
        modes = hold.resolutions()
        if not modes:
            return None, None
        self.base_wh = hold.base_wh()
        current = hold.current_wh()
        self.frame_wh = current
        coarse, fine = autofocus_resolutions(modes, self.base_wh,
                                             hold.cropped_wh(self.base_wh),
                                             x_view, na)
        frame_time = None
        if self.frame_period is not None:
            t_current = self.frame_time()
            frame_time = lambda wh: t_current * (wh[0] * wh[1]) / (current[
                0] * current[1])
        # Nested (ex: XY3P corners): the outer hold puts it back once
        restore = hold.depth == 1
        ret = autofocus_plan(current, coarse, fine, self.base_wh, frame_time,
                             hold.tswitch, restore)
        self.log(
            "autofocus: camera %ux%u coarse, %ux%u fine (usable %ux%u / %ux%u, frames %s, switch %0.2f s)"
            % (ret[0] + ret[1] + coarse + fine +
               ("unknown" if self.frame_period is None else "%0.3f s" %
                (self.frame_time(), ), hold.tswitch)))
        return ret

    def z_limits(self):
        """
        Configured (min, max) Z soft limits, either may be None
        """
        motion = getattr(self.microscope, "motion", None)
        if motion is None:
            return None, None
        limits = motion.get_soft_limits()
        return limits["mins"].get("z"), limits["maxs"].get("z")

    def check_z_limits(self, lo, hi):
        """
        Refuse a sweep before moving rather than fail part way through
        """
        zmin, zmax = self.z_limits()
        if (zmin is not None and lo < zmin) or (zmax is not None
                                                and hi > zmax):
            raise AutofocusError(
                "autofocus sweep %0.6f to %0.6f exceeds Z limits %s to %s" %
                (lo, hi, zmin, zmax))

    def auto_focus_pass(self,
                        se,
                        step_size,
                        step_pm,
                        move_target=True,
                        start_pos=None):
        """
        Raises AutofocusError, without moving to a result, if the sweep
        is out of Z limits or has no single peak
        """

        # Very basic short range
        if start_pos is None:
            start_pos = self.pos()["z"]
        steps = step_pm * 2 + 1
        self.check_z_limits(start_pos - step_pm * abs(step_size),
                            start_pos + step_pm * abs(step_size))

        # Doing generator allows easier to process images as movement is done / settling
        def gen_images():
            for focusi in range(steps):
                se.poll()
                if self.poll:
                    self.poll()
                # FIXME: use backlash compensation direction here
                target_pos = start_pos + -(focusi - step_pm) * step_size
                0 and self.log("autofocus round %u / %u: try %0.6f" %
                               (focusi + 1, steps, target_pos))
                self.move_absolute_wait({"z": target_pos})
                yield target_pos, self.settled_image()

        se.poll()
        if self.poll:
            self.poll()
        samples = score_images(gen_images(), blur=self.blur)
        first, last = best_run([score for _k, score in samples])
        fni = (first + last) // 2
        target_pos = samples[fni][0]
        self.log("autofocus: set %0.6f at %u / %u" %
                 (target_pos, fni + 1, steps))
        if first == 0:
            self.last_end = "first"
        elif last == steps - 1:
            self.last_end = "last"
        else:
            self.last_end = None
        self.last_at_end = self.last_end is not None
        se.poll()
        if self.poll:
            self.poll()
        if move_target:
            self.move_absolute_wait({"z": target_pos})
        return target_pos

    def calc_die_normal_step(self, objective_config):
        na = objective_config["na"]
        # convert nm to mm
        resolution400 = RC_CONST * 400 / (2 * na) / 1e6
        machine_epsilon = self.kinematics.microscope.motion.epsilon()["z"]
        ideal_move = resolution400 * 3.5
        # Now round to nearest machine step
        # Don't go below machine min step size
        steps = max(1, round(ideal_move / machine_epsilon))
        rounded_move = steps * machine_epsilon
        return rounded_move

    def coarse_parameters(self, objective_config):
        base_step = self.calc_die_normal_step(objective_config)
        return {
            "step_size": base_step * 3,
            "step_pm": 3,
        }

    def fine_parameters(self, objective_config):
        base_step = self.calc_die_normal_step(objective_config)
        return {
            "step_size": base_step,
            "step_pm": 3,
        }

    def coarse(self, objective_config, max_extend=2):
        """
        max_extend: coarse passes to add, centered on the best position,
            while the best image is at the end of the range
        On AutofocusError return to the starting Z then re-raise
        On STOP (MicroscopeStop) or any other error leave Z where it is
        """
        hold = camera_hold(
            self.session) if self.session else contextlib.nullcontext()
        with StopEvent(self.microscope) as se, hold:
            self.hold = hold if self.session else None
            start_z = self.pos()["z"]
            try:
                self._coarse(se, objective_config, max_extend, start_z)
            except AutofocusError as e:
                self.log("autofocus: failed: %s" % (e, ))
                # Never travel once STOP was requested
                se.poll()
                if self.poll:
                    self.poll()
                if self.pos()["z"] != start_z:
                    self.log("autofocus: returning to start %0.6f" %
                             start_z)
                    self.move_absolute_wait({"z": start_z})
                raise

    def _coarse(self, se, objective_config, max_extend, start_z):
        # MVP intended for 20x
        # 2 um is standard focus step size
        self.log("autofocus: coarse")
        cameras = self.plan_camera(objective_config)
        self.use_camera(cameras[0])
        parameters = self.coarse_parameters(objective_config)
        coarse_z = self.auto_focus_pass(se,
                                        step_size=parameters["step_size"],
                                        step_pm=parameters["step_pm"],
                                        move_target=False,
                                        start_pos=start_z)
        direction = self.last_end
        for _ in range(max_extend):
            # Only keep going the same way: the other side was already swept
            if self.last_end is None or self.last_end != direction:
                break
            self.log("autofocus: best at the end of the range, extending")
            coarse_z = self.auto_focus_pass(se,
                                            step_size=parameters["step_size"],
                                            step_pm=parameters["step_pm"],
                                            move_target=False,
                                            start_pos=coarse_z)
        self.log("autofocus: fine")
        self.use_camera(cameras[1])
        parameters = self.fine_parameters(objective_config)
        self.auto_focus_pass(se,
                             step_size=parameters["step_size"],
                             step_pm=parameters["step_pm"],
                             start_pos=coarse_z)
        self.log("autofocus: done")


class AutoStacker:
    def __init__(self, microscope):
        self.microscope = microscope

    """
        I've found roughly a 3 to 4x multiplier on resolution is a good rule of thumb
        Results in a decent chip image without excessive pictures
        Example: 20x objective is 0.42 NA and I use a 2 um step size
        Resolution @ 400 nm: 1.22 * 400 / (2 * 0.42) = 581 nm
        2000 / 581 = 3.44
        Let's target a ballpark and then round based on machine step size
        Better to round down or to nearest step?
        """

    def calc_die_normal_step(self, objective_config):
        na = objective_config["na"]
        # convert nm to mm
        resolution400 = RC_CONST * 400 / (2 * na) / 1e6
        machine_epsilon = self.microscope.motion.epsilon()["z"]
        ideal_move = resolution400 * 3.5
        # Now round to nearest machine step
        # Don't go below machine min step size
        steps = max(1, round(ideal_move / machine_epsilon))
        rounded_move = steps * machine_epsilon
        return rounded_move

    def calc_die_parameters(self,
                            objective_config,
                            distance_mult=1,
                            step_mult=1):
        """
            For a typical chip
            Assumes very planar with layers at around 1 um vertical spacing
            Might not apply to other things
            """
        normal_step = self.calc_die_normal_step(objective_config)
        normal_steps = 3
        # We calculated per step, but GUI displays a range
        # Normalize the baseline to total distance
        pm_distance = normal_steps * normal_step * distance_mult
        pm_steps = normal_steps * step_mult
        return {
            "pm_distance": pm_distance,
            "pm_steps": pm_steps,
        }
