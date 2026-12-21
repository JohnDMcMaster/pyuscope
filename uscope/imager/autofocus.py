import cv2 as cv
import numpy as np
from uscope.imagep.util import RC_CONST
from uscope.microscope import StopEvent


class AutofocusError(Exception):
    """
    Autofocus could not pick a position (ex: flat / saturated sweep)
    """
    pass


def score_images(images_iter, log=None, verbose=False):
    """
    Return [(key, score), ...] in iteration order: every sample is kept
    """
    take_center = True

    if not log:

        def log(s):
            print(s)

    samples = []
    verbose and log(" AF choose")
    for fni, (imagek, im_pil) in enumerate(images_iter):

        def get_score(image, blur=9):
            filtered = cv.medianBlur(image, blur)
            laplacian = cv.Laplacian(filtered, cv.CV_64F)
            return laplacian.var()

        def image_pil2cv(im):
            return np.array(im)[:, :, ::-1].copy()

        if take_center:
            width, height = im_pil.size

            left = (width - width / 3) / 2
            top = (height - height / 3) / 2
            right = (width + width / 3) / 2
            bottom = (height + height / 3) / 2

            # Crop the center of the image
            im_pil = im_pil.crop((left, top, right, bottom))

        im_cv = image_pil2cv(im_pil)
        score = get_score(im_cv)
        verbose and log("  AF choose %u (%0.6f): %0.3f" % (fni, imagek, score))
        samples.append((imagek, score))
    return samples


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


def choose_best_image(images_iter, log=None, verbose=False, strict=False):
    """
    Return (key, index) of the sharpest image
    Equal scores resolve to the middle of the highest run
    strict: see best_run()
    """
    samples = score_images(images_iter, log=log, verbose=verbose)
    first, last = best_run([score for _k, score in samples], strict=strict)
    fni = (first + last) // 2
    k = samples[fni][0]
    verbose and (log or print)(" AF choose winner: %s" % k)
    return k, fni


class Autofocus:
    # FIXME: pass in a Microscope object w/ correct / thread safe objects
    def __init__(self,
                 microscope,
                 move_absolute,
                 pos,
                 imager,
                 kinematics,
                 log,
                 poll=None):
        self.microscope = microscope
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

    def move_absolute_wait(self, pos):
        self.move_absolute(pos, block=True)
        self.kinematics.wait_autofocus()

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
                im_pil = self.imager.get().image
                yield target_pos, im_pil

        se.poll()
        if self.poll:
            self.poll()
        samples = score_images(gen_images())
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
        with StopEvent(self.microscope) as se:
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
