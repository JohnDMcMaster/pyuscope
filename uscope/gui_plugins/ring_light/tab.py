"""
Ring light tab (see __init__.py)

Lighting: all on, an arc of LEDs at a position, or all off (set exposure on
the Imager tab while watching the live view)
Rotation capture: step the arc around the ring, one snapshot per position,
then write everything to <snapshot dir>/<date>_ring_rotate/:
    frame_NN.jpg                full resolution frames
    annotated/                  animation frames (ring diagram, angle)
    <date>_ring_rotate.gif/.mp4
    analysis/                   post processing maps (see analysis.py), optional
The MP4 holds the sweep repeated "Loop video" times; the GIF loops forever
Exposure is held for the whole run (auto exposure is turned off during the
run and restored after) so brightness changes come from the lighting angle
"""

import math
import os
import shutil
import subprocess
import threading

import cv2
import numpy as np
from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QGridLayout,
    QGroupBox,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from uscope.gui.scripting import QtScriptHost
from .analysis import RotationAnalysis
from uscope.gui.widgets import ArgusTab
from uscope.scripting import ScriptJob
from uscope.snapshot import snapshot_fn
from uscope.threads import ShutdownPhase

COLORS = {
    "white": (255, 255, 255),
    "warm white": (255, 160, 64),
    "red": (255, 0, 0),
    "green": (0, 255, 0),
    "blue": (0, 0, 255),
}
STEPS = (24, 12, 8, 6, 4)
# Lighting modes
OFF, ALL, ARC = "off", "all", "arc"
# Status poll period in _poll_misc() ticks (200 ms)
STATUS_TICKS = 15


def arc(nleds, center, width):
    """width LEDs (1 based) centred on center, wrapping around the ring"""
    half = width // 2
    return [((center - 1 + k) % nleds) + 1 for k in range(-half, width - half)]


def arc_pixels(nleds, lit, rgb):
    return [tuple(rgb) if n in lit else (0, 0, 0) for n in range(1, nleds + 1)]


def led_angle_image(n, nleds, led1_deg, clockwise):
    """Image angle of LED n: degrees counterclockwise from image right"""
    step = 360.0 / nleds * (n - 1)
    return led1_deg - step if clockwise else led1_deg + step


def annotate(img, lit, nleds, led1_deg, clockwise, text):
    """Ring diagram (lit LEDs highlighted) and a label, top left, in place"""
    s = max(1.0, img.shape[1] / 960.0)
    r = int(40 * s)
    cx = cy = int(r + 16 * s)
    cv2.circle(img, (cx, cy), int(r + 12 * s), (0, 0, 0), -1, cv2.LINE_AA)
    cv2.circle(img, (cx, cy), r, (90, 90, 90), 1, cv2.LINE_AA)
    for n in range(1, nleds + 1):
        a = math.radians(led_angle_image(n, nleds, led1_deg, clockwise))
        p = (int(cx + r * math.cos(a)), int(cy - r * math.sin(a)))
        on = n in lit
        cv2.circle(img, p, int((6 if on else 4) * s),
                   (80, 230, 255) if on else (110, 110, 110), -1, cv2.LINE_AA)
    scale = 0.65 * s
    (tw, th), base = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, scale, 1)
    x, y = int(cx + r + 24 * s), int(16 * s + th)
    cv2.rectangle(img, (x - int(6 * s), y - th - int(6 * s)),
                  (x + tw + int(6 * s), y + base + int(4 * s)), (0, 0, 0), -1)
    cv2.putText(img, text, (x, y), cv2.FONT_HERSHEY_SIMPLEX, scale,
                (255, 255, 255), 1, cv2.LINE_AA)


def write_animations(pattern, frames, stem, fps, gif, mp4, log, loops=1):
    """
    pattern: ffmpeg input pattern of the annotated frames
    frames: the same frames as BGR arrays (PIL GIF fallback without ffmpeg)
    loops: times the sweep is repeated in the MP4 (the GIF loops forever)
    Returns the files written
    """
    ret = []
    ffmpeg = shutil.which("ffmpeg")
    if gif:
        fn = stem + ".gif"
        if ffmpeg:
            subprocess.run([
                ffmpeg, "-y", "-loglevel", "error", "-framerate",
                str(fps), "-i", pattern, "-vf",
                "split[a][b];[a]palettegen=stats_mode=full[p];"
                "[b][p]paletteuse=dither=sierra2_4a", "-loop", "0", fn
            ],
                           check=True)
        else:
            from PIL import Image
            ims = [Image.fromarray(f[:, :, ::-1]) for f in frames]
            ims[0].save(fn,
                        save_all=True,
                        append_images=ims[1:],
                        duration=int(1000 / fps),
                        loop=0)
        ret.append(fn)
    if mp4:
        if ffmpeg:
            fn = stem + ".mp4"
            subprocess.run([
                ffmpeg, "-y", "-loglevel", "error", "-stream_loop",
                str(max(1, loops) - 1),
                "-framerate",
                str(fps), "-i", pattern, "-vf",
                "pad=ceil(iw/2)*2:ceil(ih/2)*2", "-c:v", "libx264",
                "-pix_fmt", "yuv420p", "-crf", "18", fn
            ],
                           check=True)
            ret.append(fn)
        else:
            log("ffmpeg not found: no MP4")
    return ret


class RotationJob(ScriptJob):
    """
    Background capture of one lighting angle sweep
    ring / lock: the tab's lmled VLR and the lock serializing access to it
    out_dir: created, holds every output file
    """
    def __init__(self, session, host, ring, lock, settings, out_dir):
        super().__init__(session, host=host)
        self.ring = ring
        self.lock = lock
        self.settings = settings
        self.out_dir = out_dir
        self.files = []
        self._restore_auto_exposure = False

    def run_job(self):
        s = self.settings
        nleds = self.ring.NLEDS
        out_dir = self.out_dir
        stem = os.path.join(out_dir, os.path.basename(out_dir))
        analysis = RotationAnalysis() if s["analyze"] else None
        anim_dir = os.path.join(out_dir, "annotated")
        os.makedirs(anim_dir)
        self.log("Writing to %s" % out_dir)

        if self.imager_get_auto_exposure():
            exposure = self.imager_get_exposure()
            self.imager_set_auto_exposure(False)
            if exposure is not None:
                self.imager_set_exposure(exposure)
            self._restore_auto_exposure = True
            self.log("Auto exposure off for the run, exposure held at %s" %
                     (exposure, ))

        with self.lock:
            self.ring.set_brightness(s["brightness"])
            self.ring.enable()
        frames = []
        steps = s["steps"]
        for i in range(steps):
            self.check_running()
            center = 1 + (s["start"] - 1 + round(i * nleds / steps)) % nleds
            lit = arc(nleds, center, s["width"])
            with self.lock:
                self.ring.set_pixels(arc_pixels(nleds, lit, s["rgb"]))
            # Frames already in the pipeline were exposed with the last arc
            self.sleep(s["settle"])
            im = self.image()
            bgr = cv2.cvtColor(np.asarray(im.convert("RGB")),
                               cv2.COLOR_RGB2BGR)
            cv2.imwrite(os.path.join(out_dir, "frame_%02d.jpg" % i), bgr,
                        [cv2.IMWRITE_JPEG_QUALITY, 95])
            if analysis is not None:
                analysis.add(
                    bgr,
                    led_angle_image(center, nleds, s["led1_deg"],
                                    s["clockwise"]))
            h, w = bgr.shape[:2]
            if s["anim_width"] and w > s["anim_width"]:
                bgr = cv2.resize(bgr,
                                 (s["anim_width"], s["anim_width"] * h // w),
                                 interpolation=cv2.INTER_AREA)
            deg = (center - 1) * 360.0 / nleds
            text = "LEDs %u-%u  %3.0f deg" % (lit[0], lit[-1], deg)
            if len(lit) == 1:
                text = "LED %u  %3.0f deg" % (lit[0], deg)
            annotate(bgr, lit, nleds, s["led1_deg"], s["clockwise"], text)
            cv2.imwrite(os.path.join(anim_dir, "%02d.jpg" % i), bgr,
                        [cv2.IMWRITE_JPEG_QUALITY, 95])
            frames.append(bgr)
            self.host.progress((i + 1) / (steps + 1),
                               "Position %u / %u" % (i + 1, steps))

        with self.lock:
            self.ring.set_all((0, 0, 0))
        self.host.progress(steps / (steps + 1), "Writing animation")
        self.files = write_animations(os.path.join(anim_dir, "%02d.jpg"),
                                      frames, stem, s["fps"], s["gif"],
                                      s["mp4"], self.log,
                                      loops=s["loops"])
        if analysis is not None:
            self.host.progress(steps / (steps + 1), "Post processing")
            maps = analysis.write(os.path.join(out_dir, "analysis"))
            self.log("Wrote %u maps to %s" %
                     (len(maps), os.path.join(out_dir, "analysis")))
        for fn in self.files:
            self.log("Wrote %s" % fn)
        self.host.progress(1.0, "Done")

    def cleanup(self):
        self._restore_imaging()

    def stop_cleanup(self):
        # The tab restores the selected lighting when the job is done
        self._restore_imaging()

    def _restore_imaging(self):
        if self._restore_auto_exposure:
            self._restore_auto_exposure = False
            self.imager_set_auto_exposure(True)
            self.log("Auto exposure restored")


class RingLightTab(ArgusTab):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.ring = None
        self.lock = threading.Lock()
        self.job = None
        self.host = None
        self._poll_ticks = 0

    """
    UI
    """

    def _initUI(self):
        self.host = QtScriptHost(parent=self)
        self.host.log_sig.connect(self._log)
        self.host.progress_sig.connect(self._on_progress)
        self.host.done_sig.connect(self._done)

        layout = QVBoxLayout()
        intro = QLabel(
            "Labsmore VLR-USB ring light. Light the ring (All on / Arc) and set "
            "the exposure on the Imager tab, then capture a rotation: one "
            "snapshot per arc position, saved with a GIF / MP4 to the "
            "snapshot directory.")
        intro.setWordWrap(True)
        layout.addWidget(intro)
        layout.addWidget(self._device_group())
        layout.addWidget(self._pattern_group())
        layout.addWidget(self._capture_group())
        layout.addStretch()
        inner = QWidget()
        inner.setLayout(layout)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(inner)
        outer = QVBoxLayout()
        outer.addWidget(scroll)
        self.setLayout(outer)

    def _device_group(self):
        group = QGroupBox("Device")
        layout = QGridLayout()
        self.device_l = QLabel("Not connected")
        layout.addWidget(self.device_l, 0, 0)
        self.connect_pb = QPushButton("Reconnect")
        self.connect_pb.clicked.connect(self._connect)
        layout.addWidget(self.connect_pb, 0, 1)
        self.status_l = QLabel("")
        layout.addWidget(self.status_l, 1, 0, 1, 2)
        layout.setColumnStretch(0, 1)
        group.setLayout(layout)
        return group

    def _pattern_group(self):
        group = QGroupBox("Lighting")
        layout = QGridLayout()
        row = 0

        layout.addWidget(QLabel("Color"), row, 0)
        self.color_cb = QComboBox()
        self.color_cb.addItems(list(COLORS))
        layout.addWidget(self.color_cb, row, 1)
        layout.addWidget(QLabel("Brightness"), row, 2)
        self.bright_sb = QSpinBox()
        self.bright_sb.setRange(1, 255)
        self.bright_sb.setValue(255)
        layout.addWidget(self.bright_sb, row, 3)
        row += 1

        layout.addWidget(QLabel("Arc width (LEDs)"), row, 0)
        self.width_sb = QSpinBox()
        self.width_sb.setRange(1, 24)
        self.width_sb.setValue(3)
        self.width_sb.setToolTip(
            "Adjacent LEDs lit together. Wider is brighter but less "
            "directional. 24 lights the whole ring")
        layout.addWidget(self.width_sb, row, 1)
        row += 1

        layout.addWidget(QLabel("Position (center LED)"), row, 0)
        self.pos_slider = QSlider(Qt.Horizontal)
        self.pos_slider.setRange(1, 24)
        self.pos_slider.setValue(1)
        layout.addWidget(self.pos_slider, row, 1, 1, 2)
        self.pos_l = QLabel()
        layout.addWidget(self.pos_l, row, 3)
        row += 1

        self.mode_group = QButtonGroup(self)
        self.mode_group.setExclusive(True)
        self.mode_pbs = {}
        for col, (mode, label, tip) in enumerate((
            (ALL, "All on", "Every LED, color and brightness above"),
            (ARC, "Arc", "Only the arc: width and position above"),
            (OFF, "All off", "LEDs dark and LED power off"),
        )):
            pb = QPushButton(label)
            pb.setCheckable(True)
            pb.setToolTip(tip)
            self.mode_group.addButton(pb)
            self.mode_pbs[mode] = pb
            layout.addWidget(pb, row, col + 1)
        self.mode_pbs[OFF].setChecked(True)
        self.mode_group.buttonClicked.connect(self._pattern_changed)
        row += 1

        layout.addWidget(QLabel("LED 1 in image at (deg)"), row, 0)
        self.led1_sb = QSpinBox()
        self.led1_sb.setRange(-180, 359)
        self.led1_sb.setValue(0)
        self.led1_sb.setToolTip(
            "Where LED 1 lights the target from, degrees counterclockwise "
            "from image right. Orients the ring diagram and the post "
            "processing direction maps")
        layout.addWidget(self.led1_sb, row, 1)
        self.cw_cb = QCheckBox("LED numbers run clockwise")
        layout.addWidget(self.cw_cb, row, 2, 1, 2)

        self.color_cb.currentIndexChanged.connect(self._pattern_changed)
        for w in (self.bright_sb, self.width_sb, self.pos_slider):
            w.valueChanged.connect(self._pattern_changed)
        self._update_pos_label()
        group.setLayout(layout)
        return group

    def _capture_group(self):
        group = QGroupBox("Rotation capture")
        layout = QGridLayout()
        row = 0

        layout.addWidget(QLabel("Positions"), row, 0)
        self.steps_cb = QComboBox()
        for steps in STEPS:
            self.steps_cb.addItem("%u (%g deg steps)" % (steps, 360 / steps),
                                  steps)
        layout.addWidget(self.steps_cb, row, 1)
        layout.addWidget(QLabel("Settle (s)"), row, 2)
        self.settle_sb = QDoubleSpinBox()
        self.settle_sb.setRange(0.0, 10.0)
        self.settle_sb.setSingleStep(0.1)
        self.settle_sb.setValue(0.6)
        self.settle_sb.setToolTip(
            "Wait after changing the LEDs before each snapshot: the camera "
            "pipeline holds a few frames exposed with the previous arc. "
            "Increase for long exposures")
        layout.addWidget(self.settle_sb, row, 3)
        row += 1

        layout.addWidget(QLabel("Animation width (px)"), row, 0)
        self.anim_w_sb = QSpinBox()
        self.anim_w_sb.setRange(0, 8000)
        self.anim_w_sb.setSingleStep(80)
        self.anim_w_sb.setValue(960)
        self.anim_w_sb.setToolTip("0: full resolution")
        layout.addWidget(self.anim_w_sb, row, 1)
        layout.addWidget(QLabel("Frames / s"), row, 2)
        self.fps_sb = QSpinBox()
        self.fps_sb.setRange(1, 30)
        self.fps_sb.setValue(6)
        layout.addWidget(self.fps_sb, row, 3)
        row += 1

        self.gif_cb = QCheckBox("GIF")
        self.gif_cb.setChecked(True)
        layout.addWidget(self.gif_cb, row, 0)
        self.mp4_cb = QCheckBox("MP4")
        self.mp4_cb.setChecked(True)
        layout.addWidget(self.mp4_cb, row, 1)
        layout.addWidget(QLabel("Loop video (times)"), row, 2)
        self.loops_sb = QSpinBox()
        self.loops_sb.setRange(1, 100)
        self.loops_sb.setValue(3)
        self.loops_sb.setToolTip(
            "The MP4 plays the captured sweep this many times. Frames are "
            "captured once. The GIF loops forever")
        layout.addWidget(self.loops_sb, row, 3)
        row += 1

        self.analyze_cb = QCheckBox(
            "Post process (max / min / mean / range / slope direction / "
            "linear features maps)")
        self.analyze_cb.setChecked(True)
        self.analyze_cb.setToolTip(
            "Write lighting angle analysis maps to analysis/ in the run "
            "directory. The LED 1 angle setting orients the direction maps")
        layout.addWidget(self.analyze_cb, row, 0, 1, 4)
        row += 1

        self.start_pb = QPushButton("Capture rotation")
        self.start_pb.clicked.connect(self._start)
        layout.addWidget(self.start_pb, row, 0, 1, 2)
        self.stop_pb = QPushButton("Stop")
        self.stop_pb.setEnabled(False)
        self.stop_pb.clicked.connect(self._stop)
        layout.addWidget(self.stop_pb, row, 2, 1, 2)
        row += 1

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        layout.addWidget(self.progress, row, 0, 1, 4)
        row += 1
        self.run_l = QLabel("")
        self.run_l.setWordWrap(True)
        layout.addWidget(self.run_l, row, 0, 1, 4)
        row += 1
        self.log_te = QPlainTextEdit()
        self.log_te.setReadOnly(True)
        self.log_te.setMaximumHeight(140)
        layout.addWidget(self.log_te, row, 0, 1, 4)
        group.setLayout(layout)
        return group

    """
    Device
    """

    def _connect(self):
        from lmled import VLR

        with self.lock:
            if self.ring is not None:
                self.ring.close()
                self.ring = None
            try:
                self.ring = VLR()
            except Exception as e:
                self.device_l.setText("Not connected: %s" % e)
                self.status_l.setText("")
                return
        ident = self.ring.ident
        self.device_l.setText("VLR-USB %s on %s, firmware %s" %
                              (ident.get("serial", "?"), self.ring.port,
                               ident.get("fw", "?")))
        n = self.ring.NLEDS
        self.pos_slider.setRange(1, n)
        self.width_sb.setRange(1, n)
        self._apply_pattern()
        self._refresh_status()

    def _refresh_status(self):
        if self.ring is None or not self.lock.acquire(blocking=False):
            return
        try:
            st = self.ring.status()
        except Exception as e:
            self.status_l.setText("Status failed: %s" % e)
            return
        finally:
            self.lock.release()
        fault = st.get("fault", "none")
        self.status_l.setText(
            "%s, load %.0f of %s mA, %.1f C, VBUS %.2f V%s" %
            ("on" if st.get("en") else "off", st.get("load_ma", 0),
             st.get("budget_ma", "?"), st.get("ntc", float("nan")),
             st.get("vbus", float("nan")),
             "" if fault == "none" else ", FAULT %s" % fault))

    def settings(self):
        return {
            "rgb": COLORS[self.color_cb.currentText()],
            "brightness": self.bright_sb.value(),
            "width": self.width_sb.value(),
            "start": self.pos_slider.value(),
            "steps": self.steps_cb.currentData(),
            "settle": self.settle_sb.value(),
            "anim_width": self.anim_w_sb.value(),
            "fps": self.fps_sb.value(),
            "gif": self.gif_cb.isChecked(),
            "mp4": self.mp4_cb.isChecked(),
            "loops": self.loops_sb.value(),
            "analyze": self.analyze_cb.isChecked(),
            "led1_deg": self.led1_sb.value(),
            "clockwise": self.cw_cb.isChecked(),
        }

    def _update_pos_label(self):
        n = self.pos_slider.maximum()
        self.pos_l.setText("LED %u (%.0f deg)" %
                           (self.pos_slider.value(),
                            (self.pos_slider.value() - 1) * 360.0 / n))

    def mode(self):
        for mode, pb in self.mode_pbs.items():
            if pb.isChecked():
                return mode
        return OFF

    def set_mode(self, mode):
        self.mode_pbs[mode].setChecked(True)
        self._pattern_changed()

    def _pattern_changed(self, *_args):
        self._update_pos_label()
        if not self.running():
            self._apply_pattern()

    def _apply_pattern(self):
        if self.ring is None:
            return
        s = self.settings()
        n = self.ring.NLEDS
        try:
            mode = self.mode()
            with self.lock:
                if mode == OFF:
                    self.ring.off()
                else:
                    lit = range(1, n + 1) if mode == ALL else arc(
                        n, s["start"], s["width"])
                    self.ring.set_brightness(s["brightness"])
                    self.ring.set_pixels(arc_pixels(n, lit, s["rgb"]))
                    self.ring.enable()
        except Exception as e:
            self.ac.log("Ring light: %s" % e)
        self._refresh_status()

    """
    Rotation capture
    """

    def running(self):
        return self.job is not None and self.job.is_alive()

    def _start(self):
        if self.running():
            return
        if self.ring is None:
            self.run_l.setText("Not started: ring not connected")
            return
        if not self.ac.is_idle():
            self.run_l.setText(
                "Not started: wait for the microscope to be idle")
            return
        s = self.settings()
        if not (s["gif"] or s["mp4"]):
            self.run_l.setText("Not started: select GIF and / or MP4")
            return
        snapshot_dir = self.ac.usc.app("argus").snapshot_dir()
        os.makedirs(snapshot_dir, exist_ok=True)
        out_dir = snapshot_fn("ring_rotate", "", snapshot_dir)
        self.log_te.clear()
        self.progress.setValue(0)
        self.job = RotationJob(self.ac,
                               host=self.host,
                               ring=self.ring,
                               lock=self.lock,
                               settings=s,
                               out_dir=out_dir)
        self._set_running(True)
        self.run_l.setText("Capturing %u positions" % s["steps"])
        self.job.start()

    def _stop(self):
        if self.running():
            self.run_l.setText("Stopping")
            self.job.shutdown()

    def _set_running(self, running):
        self.start_pb.setEnabled(not running)
        self.stop_pb.setEnabled(running)
        for w in (self.color_cb, self.bright_sb, self.width_sb,
                  self.pos_slider, self.connect_pb, self.steps_cb,
                  self.loops_sb, self.analyze_cb) + tuple(self.mode_pbs.values()):
            w.setEnabled(not running)

    def _log(self, msg):
        self.log_te.appendPlainText(msg)

    def _on_progress(self, frac, text):
        self.progress.setValue(int(round(frac * 100)))
        self.run_l.setText(text)

    def _done(self, _job=None):
        job = self.job
        self._set_running(False)
        if job is not None and job.succeeded():
            self.run_l.setText("Saved to %s" % job.out_dir)
            self.ac.log("Ring light rotation: %s" % job.out_dir)
        else:
            msg = job.result_message if job is not None else None
            self.run_l.setText("Not completed: %s" % (msg or "failed"))
        # Back to the lighting selected before the run
        self._apply_pattern()

    """
    Lifecycle
    """

    def _post_ui_init(self):
        self._connect()

    def _poll_misc(self):
        self._poll_ticks += 1
        if self._poll_ticks % STATUS_TICKS == 0 and not self.running():
            self._refresh_status()

    def _shutdown_request(self, phase):
        if phase == ShutdownPhase.INITIAL and self.running():
            self.job.shutdown()

    def _shutdown_join(self):
        if self.job is not None:
            self.job.join(timeout=5.0)
        with self.lock:
            if self.ring is not None:
                try:
                    self.ring.off()
                except Exception:
                    pass
                self.ring.close()
                self.ring = None

    def _cache_save(self, cachej):
        s = self.settings()
        del s["rgb"]
        s["color"] = self.color_cb.currentText()
        cachej["ring_light"] = s

    def _cache_load(self, cachej):
        j = cachej.get("ring_light", {})
        if not j:
            return
        widgets = [
            ("color", lambda v: self.color_cb.setCurrentText(v)),
            ("brightness", self.bright_sb.setValue),
            ("width", self.width_sb.setValue),
            ("start", self.pos_slider.setValue),
            ("settle", self.settle_sb.setValue),
            ("anim_width", self.anim_w_sb.setValue),
            ("fps", self.fps_sb.setValue),
            ("gif", self.gif_cb.setChecked),
            ("mp4", self.mp4_cb.setChecked),
            ("loops", self.loops_sb.setValue),
            ("analyze", self.analyze_cb.setChecked),
            ("led1_deg", self.led1_sb.setValue),
            ("clockwise", self.cw_cb.setChecked),
        ]
        for key, setter in widgets:
            if key in j:
                setter(j[key])
        index = self.steps_cb.findData(j.get("steps"))
        if index >= 0:
            self.steps_cb.setCurrentIndex(index)
