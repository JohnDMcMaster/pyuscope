"""
Headless microscope session
Qt free counterpart of ArgusCommon (uscope/gui/common.py)
Provides the session interface used by the scripting engine (see uscope/scripting.py)

imager=
    None: camera from the microscope config (gst-* sources run a GstImagerPipeline)
    "mock": MockImager (no camera)
    Imager instance: used as is
"""

from uscope.config import get_bc
from uscope.microscope import Microscope
from uscope.motion.thread import SimpleMotionThread
from uscope.imagep.thread import SimpleImageProcessingThreadBase
from uscope.imager.imager import MockImager
from uscope.imager.geometry import SessionGeometry
from uscope.imager.properties import MockImagerProperties
from uscope.imager.thread import SimpleImagerControlThread
from uscope.planner.xy3p import XY3PPlanner
from uscope.scan_runner import ScanRunner, complete_hconfigs
from uscope.subsystem import Subsystem
from uscope.threads import ShutdownPhase
from uscope import operations
from uscope import snapshot

import json5
import os
import threading
import time
import traceback


class SessionSubsystem(Subsystem):
    """
    High level status as reported by Argus' ACSubsystem
    """

    def __init__(self, session):
        self.session = session
        super().__init__(session.microscope)

    def name(self):
        return "session"

    def system_status_ts(self, root_status, status):
        root_status["taking_snapshot"] = self.session.is_taking_snapshot()
        root_status["planner"] = self.session.planner_progress_ts()
        root_status["autofocusing"] = bool(
            self.session.image_processing_thread
            and self.session.image_processing_thread.autofocus_running)


class HeadlessSession(SessionGeometry):
    # How often to poll imager properties (ex: exposure under auto exposure)
    IMAGER_POLL_PERIOD = 0.5

    def __init__(self,
                 microscope_name=None,
                 imager=None,
                 imager_config=None,
                 argus_state=True,
                 log=None):
        """
        imager_config: dict overriding the microscope config's imager section
            ex: {"source": "gst-toupcamsrc", "width": 5440, "height": 3648}
        argus_state: start with the objective / global scalar Argus last saved
            for this microscope. Read only: never written back
        """
        self._log = log
        self._log_listeners = []
        self.bc = get_bc()
        self.microscope = Microscope(name=microscope_name,
                                     make_motion=False,
                                     make_imager=False,
                                     configure=False,
                                     log=self.log)
        self.usc = self.microscope.usc
        if imager_config:
            self.usc.imager.j.update(imager_config)
        self.motion_thread = None
        self.image_processing_thread = None
        self.imager_control_thread = None
        self.vidpip = None
        self.imager = None
        self.imager_properties = None
        self._imager_poll_thread = None
        self._imager_poll_stop = threading.Event()
        self.scan_runner = ScanRunner(self, scan_dir=self.scan_dir())
        # Last ScriptingPlugin.planner_set_xy3p_corners() (no GUI to show it)
        self.planner_xy3p_corners = None
        self.xy3p = None
        # One snapshot at a time
        self._snapshot_lock = threading.Lock()

        try:
            self._init_threads(imager)
        except Exception:
            self.shutdown()
            raise

        self.objective_state = self.microscope.objective_state
        self.objective_state.reload()
        if argus_state:
            self.load_argus_state()
        # Crop may be per objective / changed by calibration
        self.objective_state.add_listener(lambda _config: self.apply_crop())
        self.apply_crop()
        self.microscope.image_save_extension = self.image_save_extension
        self.microscope.add_subsystem(SessionSubsystem(self))
        self.xy3p = XY3PPlanner(self)

    def load_argus_state(self):
        """
        Apply the objective state Argus saved for this microscope (if any)
        """
        fn = self.bc.argus_cache_fn()
        if not os.path.exists(fn):
            return
        try:
            with open(fn, "r") as f:
                cachej = json5.load(f)
        except Exception as e:
            self.log(f"WARNING: ignoring invalid Argus state {fn}: {e}")
            return
        entry = cachej.get("microscopes",
                           {}).get(self.microscope.model_serial_string())
        if not entry or "objective" not in entry:
            return
        self.objective_state.cache_sn_load(entry, migrate=False)
        self.log("Argus state: objective %s, global scalar %s" %
                 (self.objective_state.name(),
                  self.objective_state.global_scalar or 1.0))

    def _init_imager(self, imager):
        """
        Returns the imager
        Property model is setup once the microscope is configured
        """
        if imager is None and self.usc.imager.source().startswith("gst-"):
            # Deferred: pulls in gstreamer
            from uscope.imager.gst_pipeline import GstImagerPipeline
            from uscope.imager.gst_imager import GstImager

            self.log(f"Imager: {self.usc.imager.source()}")
            self.vidpip = GstImagerPipeline(self, log=self.log)
            self.vidpip.setupGst()
            self.vidpip.run()
            self._wait_vidpip_playing()
            self.imager_properties = self.vidpip.imager_aplugin.get_properties(
            )
            return GstImager(self)

        if imager is None or imager == "mock":
            width, height = self.usc.imager.final_wh()
            imager = MockImager(width=width, height=height)
        elif isinstance(imager, str):
            raise ValueError(f"Unknown imager {imager}")
        self.imager_properties = MockImagerProperties(self)
        return imager

    def _wait_vidpip_playing(self, tries=3):
        # Cameras (ex: toupcam) occasionally error on the first frames after open
        for tryi in range(tries):
            try:
                self.vidpip.wait_playing()
                return
            except Exception as e:
                if tryi == tries - 1:
                    raise
                self.log(f"WARNING: {e}. Restarting video pipeline")
                self.vidpip.recover_video_crash()

    def _init_threads(self, imager):
        self.motion_thread = SimpleMotionThread(self.microscope)
        self.motion = self.motion_thread.motion
        self.microscope.set_motion(self.motion)
        self.microscope.motion_thread = self.motion_thread
        self.microscope.stop_register(self.motion_thread,
                                      self.motion_thread.stop_now)

        self.imager = self._init_imager(imager)
        self.imager.microscope = self.microscope
        self.microscope.set_imager(self.imager)

        self.microscope.configure()

        self.motion_thread.start()
        tstart = time.time()
        while not self.motion_thread.running.is_set():
            if time.time() - tstart > 5.0:
                raise Exception("Motion thread failed to start")
            time.sleep(0.01)
        self.motion_thread.command("update_pos_cache", block=True)

        self.microscope.set_motion_ts(self.motion_thread.get_planner_motion())
        self.microscope.set_imager_ts(self.imager)
        self.microscope.set_kinematics_ts(self.microscope.kinematics)

        self.image_processing_thread = SimpleImageProcessingThreadBase(
            self.microscope)
        self.image_processing_thread.start()
        self.imager_control_thread = SimpleImagerControlThread(self.microscope)
        self.imager_control_thread.start()

        self.imager_properties.setup()
        self.imager.device_restarted()
        if self.vidpip:
            # Read back the camera state, then apply microscope / user calibration
            self.imager_properties.update_by_reading()
            self.imager_properties.cal_load()
            self._imager_poll_thread = threading.Thread(
                target=self._imager_poll_loop, name="imager-poll", daemon=True)
            self._imager_poll_thread.start()

    def _imager_poll_loop(self):
        """
        Keep the property cache (image metadata) current
        and recover from camera crashes
        """
        while not self._imager_poll_stop.wait(self.IMAGER_POLL_PERIOD):
            try:
                # Not while the source is being replaced (reconfigure_geometry())
                with self.vidpip.restart_lock:
                    if not self.vidpip.ok:
                        self.log(
                            "WARNING: video pipeline crashed. Attempting restart"
                        )
                        self.recover_video_crash()
                    else:
                        self.imager_properties.update_by_reading()
            except Exception as e:
                self.log(f"WARNING: imager poll failed: {e}")
                traceback.print_exc()

    def recover_video_crash(self):
        prop_cache = self.imager_properties.get_prop_cache()
        self.vidpip.recover_video_crash()
        self.imager_properties.recover_video_crash(prop_cache)

    def log(self, msg=""):
        if self._log:
            self._log(msg)
        else:
            print(msg)
        # Microscope logs before the runner exists
        scan_runner = getattr(self, "scan_runner", None)
        if scan_runner:
            scan_runner.scan_log_write(msg + "\n")
        for listener in list(self._log_listeners):
            try:
                listener(msg)
            except Exception:
                traceback.print_exc()

    def add_log_listener(self, listener):
        """
        listener(msg) is called for every log message, from any thread
        """
        self._log_listeners.append(listener)

    def remove_log_listener(self, listener):
        self._log_listeners.remove(listener)

    def shutdown(self):
        # Let a running scan stop before the threads it relies on
        if self.scan_runner.is_running():
            self.microscope.stop()
            self.scan_runner.join(timeout=10.0)
        self._imager_poll_stop.set()
        if self._imager_poll_thread:
            self._imager_poll_thread.join(timeout=2.0)
            self._imager_poll_thread = None
        for thread in (self.imager_control_thread,
                       self.image_processing_thread, self.motion_thread):
            if thread is None or thread.ident is None:
                continue
            for phase in (ShutdownPhase.INITIAL, ShutdownPhase.FINAL):
                thread.shutdown_request(phase)
            thread.shutdown_join(timeout=3.0)
        if self.motion_thread is not None and self.motion_thread in self.microscope.stops:
            self.microscope.stop_unregister(self.motion_thread)
        if self.vidpip:
            self.vidpip.stop()
        if self.microscope.motion is not None:
            try:
                self.microscope.motion.close()
            except Exception as e:
                print(f"WARNING: motion close failed: {e}")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.shutdown()

    """
    Session interface
    """

    def objective_config(self):
        return self.objective_state.config()

    def get_active_objective(self):
        return self.objective_state.name()

    def set_active_objective(self, objective):
        self.objective_state.select(objective)

    def image_save_extension(self):
        return self.usc.imager.save_extension()

    def set_um_per_pixel_raw_1x(self, val):
        self.objective_state.set_um_per_pixel_raw_1x(val)

    def apply_capture_format_override(self, fmt):
        self.imager.set_capture_format(fmt)

    def capture_format_changed(self, fmt):
        # Raw formats round the crop to even pixels
        self.apply_crop()

    def scan_dir(self):
        return self.bc.get_scan_dir()

    def snapshot_dir(self):
        # Shared with Argus
        ret = self.usc.usj.get("apps", {}).get("argus", {}).get("snapshot_dir")
        return ret or self.bc.get_snapshot_dir()

    def take_snapshot(self, user="snapshot", extension=None, **kwargs):
        """
        Name, capture and save a snapshot into snapshot_dir()
        extension: default image_save_extension()
        kwargs: see uscope.snapshot.take_snapshot()
        Returns the CapturedImage, meta["save_filename"] is the file written
        """
        if extension is None:
            extension = self.image_save_extension()
        kwargs.setdefault("qr_regex", self.bc.qr_regex())
        with self._snapshot_lock:
            return snapshot.take_snapshot(self.microscope,
                                          user=user,
                                          extension=extension,
                                          parent=self.snapshot_dir(),
                                          **kwargs)

    def is_taking_snapshot(self):
        return self._snapshot_lock.locked()

    def planner_progress_ts(self):
        return self.scan_runner.progress_ts()

    def is_planner_running(self):
        return self.scan_runner.is_running()

    def reserve_script(self, job, parent=None):
        """
        Held while a script runs: refuses web commands, scans etc meanwhile
        """
        return operations.for_session(self).reserve(
            "script", f"{type(job).__name__} is running", parent=parent)

    def run_planner_hconfigs(self, hconfigs, parent=None):
        """
        Run scans in the background, one after another
        Each hconfig["callback_done"](result=...) is called when it finishes
        Stops at the first scan that doesn't complete ok
        parent: the script's reservation (see reserve_script()). Refused
            requests complete with {"result": "busy"}
        """
        if parent is None:
            # Web scans are admitted by the web API
            self.scan_runner.run(hconfigs)
            return
        hconfigs = list(hconfigs)
        try:
            op = operations.for_session(self).reserve("scan",
                                                      "A scan is starting",
                                                      parent=parent)
        except operations.OperationBusy as e:
            complete_hconfigs(hconfigs, {"result": "busy", "reason": str(e)})
            return
        # Through startup, like Argus (gui/scan_service.py)
        with op:
            self.scan_runner.run(hconfigs)

    def set_planner_xy3p_corners(self, corners):
        self.planner_xy3p_corners = dict(corners)
        self.xy3p.set_corners(corners)
        for name, pos in corners.items():
            self.log("XY3P %s: %s" %
                     (name, self.usc.motion.format_positions(pos)))
