from uscope.motion.plugins import get_motion_hal
from uscope.motion.hal import AxisExceeded, MotionHAL, MotionCritical, MotionAlarm, MotionHeld
from uscope.threads import CommandThreadBase, CommandThreadDead, SimpleThread
from uscope.microscope import MicroscopeStop

import serial
import sys
import threading
import queue
import time
import datetime
import traceback
'''
Offloads controller processing to another thread (or potentially even process)
Makes it easier to keep RT deadlines and such
However, it doesn't provide feedback completion so use with care
(other blocks until done)
TODO: should block?
'''


class MotionThreadMotion(MotionHAL):
    """
    MotionHAL that proxies to the real HAL owned by a motion thread
    Safe to use from any thread (ex: planner)

    The modifier pipeline (scaling, backlash, soft limits) is applied by the
    real HAL in the motion thread, so none is configured here
    """

    def __init__(self, mt):
        self.mt = mt
        MotionHAL.__init__(self,
                           log=mt.motion.log,
                           verbose=mt.motion.verbose,
                           microscope=self.mt.microscope)

        # Don't re-apply pipeline (scaling, etc)
        self.configure({})

    def axes(self):
        return self.mt.motion.axes()

    def _get_steps_per_mm(self):
        # Mirror the real HAL so that epsilon() etc agree
        return dict(self.mt.motion._steps_per_mm)

    def _get_machine_limits(self):
        limits = self.mt.motion.get_machine_limits()
        return {
            "mins": dict(limits.get("mins", {})),
            "maxs": dict(limits.get("maxs", {})),
        }

    def get_soft_limits(self):
        return self.mt.motion.get_soft_limits()

    def backlash_compensation(self):
        return self.mt.motion.backlash_compensation()

    def home(self, force=False):
        self.mt.home(block=True)

    def _move_absolute(self, pos):
        self.mt.move_absolute(pos, block=True)

    def _move_relative(self, pos):
        self.mt.move_relative(pos, block=True)

    def _pos(self):
        # return self.mt.pos_cache
        return self.mt.pos()

    def settle(self):
        # No hardware to let settle
        pass

    def ar_stop(self):
        pass

    def backlash_disable(self):
        self.mt.backlash_disable(block=True)

    def backlash_enable(self):
        self.mt.backlash_enable(block=True)

    def _get_max_velocities(self):
        # Copy: cache_constants() munges the dict in place
        return dict(self.mt.motion.get_max_velocities())

    def _get_max_accelerations(self):
        return dict(self.mt.motion.get_max_accelerations())

    def jog_rel(self, pos, rate, **kwargs):
        return self.mt.jog_rel(pos, rate)

    def jog_cancel(self):
        return self.mt.jog_cancel()

    def apply_damper(self, damper):
        return self.mt.apply_damper(damper)

    def command(self, command):
        return self.mt.mdi(command, block=True)

    def system_status_ts(self, root_status, status):
        # FIXME: this won't handle jogging quite correctly
        status["idle"] = self.mt.idle.is_set()


"""
Several sources need to periodically send jog commands based on stimulus
Helps decide when to cancel jog
Standard period is 0.2 sec => update every 0.2 to 0.3 seconds
"""


class JogController:

    def __init__(self, motion_thread, period):
        self.motion_thread = motion_thread
        self.period = period
        self.jogging = False
        self.dts = []
        self.tlast = None
        self.slow_jogs = 0

    def update(self, axes):
        # XXX: adjust jogging based on actual loop time instead of estimated?
        tthis = time.time()
        period = self.period
        this_dt = None
        if self.tlast is not None:
            this_dt = tthis - self.tlast
            if this_dt < self.period:
                """
                looks like qt can undershoot period maybe depending on how events stack up
                assert 0, f"JOG: actual loop time {dt} is less than estimated period {self.period}. GRBL jog queue may overflow"
                JOG WARNING: actual loop time 0.16197466850280762 is less than estimated period 0.2. GRBL jog queue may overflow
                JOG WARNING: actual loop time 0.189927339553833 is less than estimated period 0.2. GRBL jog queue may overflow
                JOG WARNING: actual loop time 0.18992257118225098 is less than estimated period 0.2. GRBL jog queue may overflow
                """
                0 and print(
                    f"JOG WARNING: actual loop time {this_dt} is less than estimated period {self.period}. GRBL jog queue may overflow"
                )
            if this_dt > 1.5 * self.period:
                self.slow_jogs += 1
                1 and print(
                    f"JOG WARNING: actual loop time {this_dt} is significantly larger than estimated period {self.period}. Jogging may stutter"
                )

            # Try to figure out the typical loop time
            # Take the median over the last few measurements
            self.dts.append(this_dt)
            if len(self.dts) > 5:
                self.dts = self.dts[1:]
            # take median dt
            dt = sorted(self.dts)[len(self.dts) // 2]

            period = dt

        # Controller died: nothing to jog. dead reports why
        motion = self.motion_thread.motion
        if motion is None:
            self.jogging = False
            return
        # Most of the time these will be 0
        for axis, value in list(axes.items()):
            if motion.is_zero(axis, value):
                del axes[axis]

        if len(axes):
            # XXX: what if it starts dropping commands?
            # print(self._jog_queue)
            # print("JC: submit", time.time(), this_dt)
            # TODO: consider squishing them into valid range
            for axis, value in axes.items():
                assert -1 <= value <= +1, f"bad jog value {axis} : {value}"
            self.motion_thread.jog_fractioned_lazy(axes, period=period)
            self.jogging = True
        # Was jogging but no longer?
        elif self.jogging:
            # print("JC: cancel", time.time())
            # Unclear which of these is better
            # If jogs are queued up its better to force a stop?
            # Could make it slightly less responsive if you are zero crossing
            # but the queue was going to go through there anyway
            # However the queue is also processed quickly, so a jog cancel
            # should be quick
            # self.motion_thread.jog_cancel()
            # stop will cause lots of weird side affects
            # do the cleaner jog cancel which should execute soon enough
            self.motion_thread.jog_cancel()
            self.jogging = False

        self.tlast = tthis

    def pause(self):
        self.tlast = None


class MotionThreadBase(CommandThreadBase):

    def __init__(self, microscope):
        super().__init__(microscope)
        if self.microscope.bc.check_threads():
            print("Motion thread init (main thread): %s" %
                  (threading.get_ident(), ))
        self.motion = None
        self.normal_running = threading.Event()
        self.normal_running.set()
        self.lock = threading.Event()
        # Let main gui get the last position from a different thread
        # It can request updates
        self._pos_cache = None
        # Not _stop: would shadow threading.Thread._stop() (breaks join())
        self._stop_lock = threading.Lock()
        self._stop_requested = False
        self._estop = False
        # XXX: add config directive
        self.allow_motion_reboot = False
        self._jog_enabled = True
        # Last MotionAlarm (see alarm()). Cleared by alarm_recover()
        self._alarm = None
        self._alarm_recovering = False
        # Diagnostics (see diagnostics()). Written here, read from GUI
        self._diag_lock = threading.Lock()
        self._tstart = time.time()
        self.diagnostics_reset(controller=False)

        # Seed state / refuse to start without motion
        self.init_motion()

    def log(self, msg=""):
        print(msg)

    def init_motion(self):
        self.motion = get_motion_hal(usc=self.microscope.usc,
                                     log=self.log,
                                     microscope=self.microscope)

    def log_info(self, block=False):
        self.command("log_info", block=block)

    def setRunning(self, running):
        if running:
            self.normal_running.set()
        else:
            self.normal_running.clear()

    def wait_idle(self, timeout=None):
        """
        Wait for the command queue to drain
        Returns False on timeout or if the thread died
        """
        tstart = time.time()
        while True:
            if self.idle.is_set() or self.dead is not None:
                return self.dead is None
            if timeout is not None and time.time() - tstart > timeout:
                return False
            time.sleep(0.05)

    def pos(self):
        # XXX: this caused crashes but I'm not sure why
        # Just offload to the thread to avoid this special case
        if 0:
            self.lock.set()
            ret = self.motion.pos()
            self.lock.clear()
            return ret
        else:
            return self.command("pos", block=True)

    def mdi(self, cmd, block=False):
        return self.command("mdi", cmd, block=block)

    # Set at beginning / end of scan
    # Silently drops all jog commands while set
    # Lazy way of being sure nothing gets through
    # XXX: there might be race conditions with stop()
    # need to rethink this a bit
    def jog_enable(self, val):
        self._jog_enabled = val
        if not val:
            # A jog may still be active (ex: user holding a key when a scan
            # starts). Its release cancel may be dropped, so cancel here
            # (queued ahead of whatever move comes next)
            self.jog_cancel()

    def jog_fractioned(self, axes, period=1.0):
        """
        An easier to use command using fractions of max velocity
        Each axis should be in scale 0 to 1
        Where 1 represents a jog at max velocity
        timeout: if you want
        """
        self.command("jog_fractioned", axes, period)

    def jog_fractioned_lazy(self, axes, period):
        # WARNING: GRBL controller will queue
        # so with relative jogs be careful
        # Also update_pos_cache() may queue up
        # So just prevent excessive queueing
        if self.qsize() < 4:
            self.jog_fractioned(axes, period)
        else:
            print("WARNING: drop jog on backing up queue")
            self._diag_inc("jogs_dropped_queue_full")

    def jog_rel(self, pos, rate):
        self.command("jog_rel", pos, rate)

    def jog_abs(self, pos, rate):
        self.command("jog_abs", pos, rate)

    def jog_abs_lazy(self, pos, rate):
        """
        Only jog if events haven't already stacked up high
        """
        if self.qsize() < 1:
            self.command("jog_abs", pos, rate)

    def jog_cancel(self):
        self.command("jog_cancel")

    def halt_move(self, block=False, callback=None, done=None):
        """
        Thread safe: end the move in progress early (ex: a sweep that has
        imaged enough). Unlike stop(), queued commands still run
        The move ends with MicroscopeStop and the next move takes up backlash
        again. Completes (block / callback / done) once the stage has stopped
        """
        with self._stop_lock:
            motion = self.motion
            if motion is not None:
                motion.cancel_motion()
        if motion is not None:
            motion.async_stop()
        # Waits for the stage to stop. GRBL: also releases the jog cancel freeze
        self.command("jog_cancel", block=block, callback=callback, done=done)

    def get_jog_controller(self, period):
        return JogController(self, period=period)

    def stop(self):
        self._request_stop()

    def _request_stop(self, emergency=False, interrupt=False):
        # Publish cancellation before an out-of-band cancel can produce Idle.
        # Never wait on a running move or on any command callback here.
        with self._stop_lock:
            if emergency:
                self._estop = True
            else:
                self._stop_requested = True
            motion = self.motion
            if motion is not None:
                motion.cancel_motion()
        if interrupt and motion is not None:
            motion.async_stop()

    def stop_now(self):
        """
        Thread safe: also interrupt a move the thread is currently blocked on
        Ex: user STOP button (see Microscope.stop())
        """
        self._request_stop(interrupt=True)

    def estop(self):
        self._request_stop(emergency=True, interrupt=True)

    def home(self, block=False):
        self.command("home", block=block)

    def backlash_disable(self, block=False):
        self.command("backlash_disable", block=block)

    def backlash_enable(self, block=False):
        self.command("backlash_enable", block=block)

    def move_absolute(self,
                      pos,
                      block=False,
                      callback=None,
                      done=None,
                      velocity=None):
        """
        velocity: mm / sec instead of the default move rate
        """
        args = (pos, ) if velocity is None else (pos, {"velocity": velocity})
        self.command("move_absolute",
                     *args,
                     block=block,
                     callback=callback,
                     done=done)

    def move_relative(self, pos, block=False, callback=None):
        self.command("move_relative", pos, block=block, callback=callback)

    def update_pos_cache(self):
        # Recovery can home for minutes: don't pile up polls behind it
        if self._alarm_recovering:
            return
        self.command("update_pos_cache")

    def alarm(self):
        """
        Thread safe: None if the controller isn't in an alarm
        Otherwise dict:
            message: what happened
            limit_pins: active limit switch inputs (ex: "Y"), may be empty
            recover: name of the alarm_recover() action (ex: "Re-home")
            recovering: alarm_recover() in progress
        """
        motion = self.motion
        if motion is None:
            return None
        latched = self._alarm
        state = motion.alarm_state()
        if latched is None and state is None:
            return None
        messages = []
        if latched:
            messages.append(latched["message"])
        if state and state["message"] not in messages:
            messages.append(state["message"])
        return {
            "message": ". ".join(messages),
            "limit_pins": state["limit_pins"] if state else "",
            "recover": motion.alarm_recover_name(),
            "recovering": self._alarm_recovering,
        }

    def alarm_recover(self, block=False, callback=None):
        """
        Clear an alarm (ex: re-home)
        Caller should confirm with the user first: the stage may move
        """

        # Also called if the command is discarded (ex: queue_clear())
        def done(command, args, ret):
            self._alarm_recovering = False
            if callback:
                callback(command, args, ret)

        self._alarm_recovering = True
        self.command("alarm_recover", block=block, callback=done)

    def _alarm_latch(self, e, command):
        self.motion.jog_forget()
        self.motion.invalidate_modifiers()
        if self._alarm is None or self._alarm["message"] != str(e):
            self.log(f"MOTION ALARM: {e}")
        self._alarm = {"time": time.time(), "message": str(e)}
        self._diag_inc("alarms")
        self._diag_event("alarm", command=command, error=str(e))
        # Queued jogs / moves were requested before the alarm
        self.queue_clear(exception=e)

    def apply_damper(self, damper, block=False, callback=None):
        self.command("apply_damper", damper, block=block, callback=callback)

    def machine_state(self, callback=None):
        """
        Query controller settings / offsets in between other motion commands
        callback(command, args, ret_or_exception) is called in the motion thread
        """
        self.command("machine_state", callback=callback)

    def machine_state_cache(self):
        """
        Last known controller state (thread safe, no controller I/O)
        None if not supported or the motion controller is dead
        """
        motion = self.motion
        if motion is None:
            return None
        return motion.machine_state_cache()

    def _diag_inc(self, k, n=1):
        with self._diag_lock:
            self._diag["counters"][k] = self._diag["counters"].get(k, 0) + n

    def _diag_event(self, k, **kwargs):
        with self._diag_lock:
            kwargs["time"] = time.time()
            self._diag["last"][k] = kwargs

    def diagnostics(self):
        """
        Thread safe: motion thread counters + controller counters (or None)
        """
        with self._diag_lock:
            ret = {
                "tstart": self._tstart,
                "treset": self._diag["treset"],
                "counters": dict(self._diag["counters"]),
                "last": dict(
                    (k, dict(v)) for k, v in self._diag["last"].items()),
            }
        ret["queue_depth"] = self.qsize()
        ret["idle"] = self.idle.is_set()
        ret["dead"] = None if self.dead is None else str(self.dead)
        motion = self.motion
        ret["controller"] = None if motion is None else motion.diagnostics()
        return ret

    def diagnostics_reset(self, controller=True):
        with self._diag_lock:
            self._diag = {"treset": time.time(), "counters": {}, "last": {}}
        motion = self.motion
        if controller and motion is not None:
            motion.diagnostics_reset()

    def qsize(self):
        return self.queue.qsize()

    def queue_clear(self, exception=None):
        """
        Discard queued commands
        Their callers are failed with exception so blocking callers wake up
        """
        if exception is None:
            exception = MicroscopeStop("Motion stopped")
        while True:
            try:
                command, args, command_done = self.queue.get(block=False)
            except queue.Empty:
                break
            if command_done:
                command_done(command, args, exception)

    def get_planner_motion(self):
        return MotionThreadMotion(self)

    def shutdown(self):
        self.running.clear()

    def _jog_allowed(self):
        # Controller would refuse anyway. Already reported => drop quietly
        if self._alarm is not None:
            self._diag_inc("jogs_dropped_alarm")
            return False
        if not self._jog_enabled:
            self.log("WARNING: jog disabled, dropping jog")
            self._diag_inc("jogs_dropped_disabled")
            return False
        return True

    def _jog_rel(self, *args, **kwargs):
        if self._jog_allowed():
            self.motion.jog_rel(*args, **kwargs)

    def _jog_abs(self, *args, **kwargs):
        if self._jog_allowed():
            self.motion.jog_abs(*args, **kwargs)

    def _jog_fractioned(self, *args, **kwargs):
        if self._jog_allowed():
            self.motion.jog_fractioned(*args, **kwargs)

    def _jog_cancel(self, *args, **kwargs):
        # Always honored: dropping it would leave the HAL thinking it is
        # jogging (and refusing moves)
        self.motion.jog_cancel()

    def get_pos_cache(self):
        return self._pos_cache

    def _motion_died(self, e):
        """
        The motion controller had an unrecoverable error
        Fail everything that is waiting on us so nothing hangs
        """
        self.log(f"ERROR: motion thread crashed with critical error: "
                 f"{type(e).__name__}: {e}")
        print("ERROR: motion controller crashed w/ critical error",
              file=sys.stderr)
        traceback.print_exc()
        # Before motion = None: pollers read dead as the cause
        self.dead = CommandThreadDead(f"Motion controller dead: {e}")
        try:
            self.motion.close()
        except Exception:
            pass
        self.motion = None
        self.fail_pending(self.dead)

    def _handle_stop(self):
        with self._stop_lock:
            if not (self._stop_requested or self._estop):
                return False
            command = "estop" if self._estop else "stop"
            self._stop_requested = self._estop = False
        self._diag_inc(command + "s")
        try:
            if command == "estop":
                self.motion.estop()
            else:
                self.motion.stop()
            self.motion.invalidate_modifiers()
        except MotionAlarm as e:
            self._alarm_latch(e, command)
        except Exception as e:
            self._diag_inc("critical_errors")
            self._diag_event("critical_error",
                             command=command,
                             error=f"{type(e).__name__}: {e}")
            self._motion_died(MotionCritical(f"{command} failed: {e}"))
        else:
            self.queue_clear()
        return True

    def run(self):
        if self.microscope.bc.check_threads():
            print("Motion thread started: %s" % (threading.get_ident(), ))
        self.motion.update_check_thread()
        self.motion.check_thread_safety()
        self.running.set()
        self.idle.clear()
        self.motion.on()

        def motion_status(status):
            # print("register_status_cb: via motion-status: %s" % (status,))
            self._pos_cache = status["pos"]

        self.motion.register_status_cb(motion_status)

        try:
            while self.running.is_set():
                self.lock.set()

                if not self.motion:
                    if not self.allow_motion_reboot:
                        self.log("Fatal error: motion controller is dead")
                        break
                    else:
                        # See if its back...
                        try:
                            self.init_motion()
                            self.motion.on()
                            self.dead = None
                            self._diag_inc("reconnects")
                        except Exception as e:
                            self.log(
                                "Failed to reboot motion controller :( %s" %
                                (str(e), ))
                            time.sleep(3)
                        continue

                if self._handle_stop():
                    continue

                if not self.normal_running.is_set():
                    self.normal_running.wait(0.1)
                    continue
                try:
                    self.lock.clear()
                    (command, args, command_done) = self.queue.get(True, 0.1)
                except queue.Empty:
                    self.idle.set()
                    continue
                finally:
                    self.lock.set()

                self.idle.clear()
                # STOP may have arrived during queue.get(). Take the generation
                # and check admission atomically with respect to _request_stop.
                with self._stop_lock:
                    stopped = self._stop_requested or self._estop
                    generation = self.motion.cancel_generation()
                if stopped:
                    self._handle_stop()
                    if command_done:
                        command_done(
                            command, args, self.dead
                            or MicroscopeStop("Motion stopped"))
                    continue

                def default(*args):
                    raise Exception("Bad command %s" % (command, ))

                # AxisExceeded (soft limit) is logged below and handed to
                # the caller. Previously it was swallowed here which made a
                # blocking caller (ex: planner) believe the move succeeded
                # and image the wrong location
                def move_absolute(pos, *args):
                    self.motion.move_absolute(pos, *args)
                    return self.motion.pos()

                def move_relative(pos):
                    self.motion.move_relative(pos)
                    return self.motion.pos()

                def update_pos_cache():
                    pos = self.motion.pos()
                    self._pos_cache = pos
                    # print("register_status_cb: via update_pos_cache: %s" % (pos,))

                def alarm_recover():
                    self.motion.alarm_recover()
                    if self._alarm is not None:
                        self.log("Motion alarm cleared")
                    self._alarm = None

                self.verbose and print("")
                self.verbose and print(
                    "process @ %s" %
                    datetime.datetime.now(datetime.timezone.utc).isoformat())
                if 0 and command not in ("update_pos_cache", "pos"):
                    print("running", command, args)
                #print 'cnc thread: dispatch %s' % command
                # Maybe I should just always emit the pos
                f = {
                    'update_pos_cache': update_pos_cache,
                    'move_absolute': move_absolute,
                    'move_relative': move_relative,
                    'jog_rel': self._jog_rel,
                    'jog_abs': self._jog_abs,
                    'jog_fractioned': self._jog_fractioned,
                    'jog_cancel': self._jog_cancel,
                    'pos': self.motion.pos,
                    'home': self.motion.home,
                    'backlash_disable': self.motion.backlash_disable,
                    'backlash_enable': self.motion.backlash_enable,
                    # 'stop': self.motion.stop,
                    # 'estop': self.motion.estop,
                    'unestop': self.motion.unestop,
                    'mdi': self.motion.command,
                    'log_info': self.motion.log_info,
                    'apply_damper': self.motion.apply_damper,
                    'machine_state': self.motion.machine_state,
                    'alarm_recover': alarm_recover,
                }.get(command, default)
                tstart = time.time()
                # Either the return value or the exception that was raised
                # Always handed to command_done so blocking callers wake up
                ret = None
                try:
                    try:
                        with self.motion.cancel_scope(generation):
                            ret = f(*args)
                            self.motion.check_cancelled()
                    # Lost the controller (ex: USB unplugged): won't recover
                    except (serial.SerialException, OSError) as e:
                        raise MotionCritical(
                            f"Motion controller I/O error: {e}") from e
                # Depending on the motion controller this may be a bad idea
                # Only some of them retain the old coordinate system / may need re-home
                except MotionCritical as e:
                    self._diag_inc("critical_errors")
                    self._diag_event("critical_error",
                                     command=command,
                                     error=f"{type(e).__name__}: {e}")
                    # Mark dead before waking the caller so that it observes
                    # a consistent state
                    self._motion_died(e)
                    if command_done:
                        command_done(command, args, e)
                    continue
                # Ex: limit switch hit. Controller is fine but needs the user
                except MotionAlarm as e:
                    self._alarm_latch(e, command)
                    ret = e
                except MicroscopeStop as e:
                    ret = e
                # Operator feed hold: not a fault, they resume it
                except MotionHeld as e:
                    self.log(f"Motion command held: {command}: {e}")
                    self._diag_inc("held")
                    self._diag_event("held", command=command, error=str(e))
                    self.motion.jog_forget()
                    ret = e
                except AxisExceeded as e:
                    # Expected / routine: ex soft limit trimmed a jog
                    self.log(f"Motion command failed: {e}")
                    self._diag_inc("axis_exceeded")
                    self._diag_event("axis_exceeded",
                                     command=command,
                                     error=str(e))
                    ret = e
                except Exception as e:
                    self.log(f"WARNING: motion thread crashed: {command}: "
                             f"{type(e).__name__}: {e}")
                    print("WARNING: motion thread crashed", file=sys.stderr)
                    traceback.print_exc()
                    self._diag_inc("exceptions")
                    self._diag_event("exception",
                                     command=command,
                                     error=f"{type(e).__name__}: {e}")
                    ret = e
                dt = time.time() - tstart
                with self._diag_lock:
                    counters = self._diag["counters"]
                    counters["processed"] = counters.get("processed", 0) + 1
                    self._diag["last"]["command"] = {
                        "time": time.time(),
                        "command": command,
                        "duration": dt,
                    }
                    counters["max_command_ms"] = max(
                        counters.get("max_command_ms", 0), int(dt * 1000))
                # motion command update_pos_cache completed in 0.006439208984375
                # motion command jog_fractioned completed in 0.021370649337768555
                # motion command update_pos_cache completed in 0.21372413635253906
                # motion command jog_fractioned completed in 0.27429747581481934
                # why does this sometimes take much longer?
                0 and print(f"motion command {command} completed in",
                            time.time() - tstart)

                # Finish a STOP that interrupted this command before waking
                # its caller: anything it queues in response must survive
                self._handle_stop()
                if command_done:
                    command_done(command, args, ret)

        finally:
            self.running.clear()
            if self.motion:
                try:
                    self.motion.stop()
                except Exception as e:
                    print(f"WARNING: motion stop at thread exit failed: {e}")
            # Anything still queued / arriving later must not hang
            if self.dead is None:
                self.fail_pending(CommandThreadDead("Motion thread exited"))


class SimpleMotionThread(MotionThreadBase, SimpleThread):

    def __init__(self, microscope):
        SimpleThread.__init__(self)
        MotionThreadBase.__init__(self, microscope)
