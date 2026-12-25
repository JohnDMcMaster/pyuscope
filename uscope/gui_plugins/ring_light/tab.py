"""
Ring light tab (see __init__.py)

Lighting: whole ring, arc, quadrants or individual LEDs (set exposure on
the Imager tab while watching the live view)
Rotation capture: step the arc around the ring, one snapshot per position,
then write everything to <snapshot dir>/<date>_ring_rotate_<tag>/:
    frame_NN.jpg or .tif                full resolution frames
    annotated/                  animation frames (ring diagram, angle)
    <date>_ring_rotate_<tag>.gif/.mp4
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
from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QHBoxLayout,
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
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from uscope.gui.scripting import QtScriptHost
from .analysis import RotationAnalysis
from .ring_widget import LedRing, RingPanel
from uscope.gui.widgets import ArgusTab, SnapshotNameLayout
from uscope.operations import OperationBusy
from uscope.scripting import ScriptJob
from uscope.snapshot import check_user_basename, snapshot_fn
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
OFF, ALL, ARC, CUSTOM = "off", "all", "arc", "custom"
# Status poll period in _poll_misc() ticks (200 ms)
STATUS_TICKS = 15


def arc(nleds, center, width):
    """width LEDs (1 based) centred on center, wrapping around the ring"""
    half = width // 2
    return [((center - 1 + k) % nleds) + 1 for k in range(-half, width - half)]


def arc_pixels(nleds, lit, rgb):
    return [tuple(rgb) if n in lit else (0, 0, 0) for n in range(1, nleds + 1)]


def led_angle_image(n, nleds, led1_deg):
    """Image angle of LED n: degrees counterclockwise from image right"""
    step = 360.0 / nleds * (n - 1)
    return (led1_deg + step) % 360


def annotate(img, lit, nleds, led1_deg, text):
    """Ring diagram (lit LEDs highlighted) and a label, top left, in place"""
    s = max(1.0, img.shape[1] / 960.0)
    r = int(40 * s)
    cx = cy = int(r + 16 * s)
    cv2.circle(img, (cx, cy), int(r + 12 * s), (0, 0, 0), -1, cv2.LINE_AA)
    cv2.circle(img, (cx, cy), r, (90, 90, 90), 1, cv2.LINE_AA)
    for n in range(1, nleds + 1):
        a = math.radians(led_angle_image(n, nleds, led1_deg))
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
    frames: annotated file paths for the PIL fallback
    loops: times the sweep is repeated in the MP4 (the GIF loops forever)
    Returns the files written
    """
    ret = []
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        try:
            from imageio_ffmpeg import get_ffmpeg_exe
            ffmpeg = get_ffmpeg_exe()
        except (ImportError, RuntimeError):
            pass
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
            ims = [Image.open(path).convert("P", palette=Image.Palette.ADAPTIVE)
                   for path in frames]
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


class RingHost(QtScriptHost):
    pattern = pyqtSignal(object, object, int)


class RingBalanceJob(ScriptJob):
    """One-shot feedback from a neutral target, before software corrections."""
    def __init__(self, session, host, ring, lock, lit, brightness, peak):
        super().__init__(session, host=host)
        self.ring, self.lock = ring, lock
        self.lit, self.brightness, self.peak = lit, brightness, peak
        self.rgb = None
        self.error = None

    def reject(self, reason):
        self.error = reason
        self.fail(reason)

    def run_job(self):
        if self.session.imager_properties.auto_color_enabled():
            self.reject("Turn off camera auto white balance first.")
        # Keep the user's exposure mode throughout. On the HY-800B the
        # reported manual exposure is stale while AE runs. Switching modes
        # changes the signal and the balance after AE is restored.
        auto = self.imager_get_auto_exposure()
        # Keep brightness and geometry fixed. Start with equal drive so a
        # previous single-color preset cannot suppress a channel entirely.
        peak = self.peak
        rgb = (peak,) * 3
        for i in range(12):
            self.check_running()
            self.host.progress(i / 12, "Balancing ring, reading %d/12" % (i + 1))
            with self.lock:
                self.ring.set_brightness(self.brightness)
                pixels = arc_pixels(self.ring.NLEDS, self.lit, rgb)
                self.ring.set_pixels(pixels)
                self.ring.enable()
            self.host.pattern.emit(self.lit, pixels, self.brightness)
            self.sleep(.8 if auto else .5)
            self.image(mode="raw")  # Drain the previous illumination.
            im = self.image(mode="raw")
            self.check_running()
            # Use the same bright, unclipped pixels in all three channels.
            # On a patterned sample the center alone may be mostly black.
            pixels = np.asarray(im.convert("RGB"))[::4, ::4].reshape(-1, 3)
            usable = pixels[pixels.max(axis=1) < 250]
            if len(usable) < .75 * len(pixels):
                peak //= 2
                if peak < 8:
                    self.reject("Target clipped. Reduce exposure and try again.")
                rgb = (peak,) * 3
                continue
            signal = usable.mean(axis=1)
            count = max(1, round(.30 * len(signal)))
            levels = usable[np.argpartition(signal, -count)[-count:]].mean(axis=0)
            self.log("Ring %s, target RGB %.1f / %.1f / %.1f" %
                     (rgb, *levels))
            low, mid, high = sorted(levels)
            if high < 15:
                self.reject("Target too dark. Increase exposure or brightness.")
            if high - low <= max(1.5, .04 * levels.mean()):
                self.rgb = rgb
                self.host.progress(1., "Balanced")
                return
            # A severe cast can crush one channel to zero. First suppress
            # the dominant color, preserving the middle channel until the
            # weakest channel recovers. Bound each step to avoid overshoot.
            floor = .8 * mid if high > 2 * mid else .35 * high
            drive = np.asarray(rgb) / np.maximum(levels, max(floor, high / 6))
            new = tuple(map(int, np.rint(peak * drive / drive.max()).clip(1, peak)))
            if new == rgb:
                break
            rgb = new
        self.reject("Could not balance. Check the neutral target and exposure.")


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
                pixels = arc_pixels(nleds, lit, s["rgb"])
                self.ring.set_pixels(pixels)
            self.host.pattern.emit(set(lit), pixels, s["brightness"])
            # Frames already in the pipeline were exposed with the last arc
            self.sleep(s["settle"])
            im = self.image()
            bgr = cv2.cvtColor(np.asarray(im.convert("RGB")),
                               cv2.COLOR_RGB2BGR)
            path = os.path.join(out_dir, "frame_%02d" % i + s["extension"])
            params = [cv2.IMWRITE_JPEG_QUALITY, 95] if s["extension"] == ".jpg" else []
            if not cv2.imwrite(path, bgr, params):
                self.fail("Could not write " + path)
            deg = led_angle_image(center, nleds, s["led1_deg"])
            if analysis is not None:
                analysis.add(bgr, deg)
            text = "LEDs %u-%u  %3.0f deg" % (lit[0], lit[-1], deg)
            if len(lit) == 1:
                text = "LED %u  %3.0f deg" % (lit[0], deg)
            annotate(bgr, lit, nleds, s["led1_deg"], text)
            annotated = os.path.join(anim_dir, "%02d.jpg" % i)
            if not cv2.imwrite(annotated, bgr, [cv2.IMWRITE_JPEG_QUALITY, 95]):
                self.fail("Could not write " + annotated)
            frames.append(annotated)
            self.host.progress((i + 1) / (steps + 1),
                               "Position %u / %u" % (i + 1, steps))

        with self.lock:
            self.ring.set_all((0, 0, 0))
        self.host.pattern.emit(set(), [(0, 0, 0)] * nleds, 0)
        self.host.progress(steps / (steps + 1), "Writing animation")
        pattern = os.path.join(anim_dir.replace("%", "%%"), "%02d.jpg")
        self.files = write_animations(pattern,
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
        self.host = RingHost(parent=self)
        self.host.log_sig.connect(self._log)
        self.host.progress_sig.connect(self._on_progress)
        self.host.done_sig.connect(self._done)

        outer = QVBoxLayout(self)
        outer.addWidget(self._device_group())
        self.tabs = QTabWidget()
        outer.addWidget(self.tabs)

        layout = self._add_page("Lighting")
        self.lighting = self._pattern_group()
        layout.addWidget(self.lighting)
        wb = QHBoxLayout()
        self.wb_pb = QPushButton("Auto white balance")
        self.wb_pb.setToolTip("Tune the ring RGB sliders once using uncorrected camera frames.")
        self.wb_pb.clicked.connect(self._balance)
        wb.addWidget(self.wb_pb)
        self.wb_l = QLabel("Center a neutral white target and turn off camera auto white balance. "
                           "This adjusts the LEDs only.")
        self.wb_l.setWordWrap(True)
        wb.addWidget(self.wb_l, 1)
        self.wb_stop = QPushButton("Stop")
        self.wb_stop.clicked.connect(self._stop)
        self.wb_stop.hide()
        wb.addWidget(self.wb_stop)
        layout.addLayout(wb)
        layout.addStretch()

        rotation = self._add_page("Rotation capture")
        rotation.addWidget(self._capture_group())
        rotation.addStretch()
        for diagram in (self.diagram, self.rotation_diagram):
            self.auto_quarters_cb.toggled.connect(diagram.set_auto_quarters)
            diagram.angleChanged.connect(self.led1_sb.setValue)
            self.led1_sb.valueChanged.connect(diagram.set_angle)
        self.led1_sb.valueChanged.connect(self._update_pos_label)
        self.quarter_alignment_cb.currentIndexChanged.connect(self._align_quarters)
        self.host.pattern.connect(self._job_pattern)
        self._show_patterns()

    def _add_page(self, title):
        inner = QWidget()
        layout = QVBoxLayout(inner)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(inner)
        self.tabs.addTab(scroll, title)
        return layout

    def _align_quarters(self):
        degrees = self.quarter_alignment_cb.currentData()
        for diagram in (self.diagram, self.rotation_diagram):
            diagram.set_quarter_alignment(degrees)

    def _job_pattern(self, lit, pixels, brightness):
        self.diagram.show_pattern(lit, pixels, brightness)
        if isinstance(self.job, RotationJob):
            self.rotation_diagram.show_pattern(lit, pixels, brightness)

    def _show_patterns(self):
        self.diagram.show_pattern(self._lit(), self._pixels(), self.bright_sb.value())
        first = set(arc(len(self.leds), self.pos_slider.value(), self.width_sb.value()))
        pixels = arc_pixels(len(self.leds), first, self._rgb())
        self.rotation_diagram.show_pattern(first, pixels, self.bright_sb.value())

    def _device_group(self):
        group = QGroupBox("Device")
        layout = QGridLayout()
        self.device_l = QLabel("Not connected")
        self.device_l.setWordWrap(True)
        layout.addWidget(self.device_l, 0, 0)
        self.connect_pb = QPushButton("Reconnect")
        self.connect_pb.clicked.connect(self._connect)
        layout.addWidget(self.connect_pb, 0, 1)
        self.status_l = QLabel("")
        self.status_l.setWordWrap(True)
        layout.addWidget(self.status_l, 1, 0, 1, 2)
        layout.setColumnStretch(0, 1)
        group.setLayout(layout)
        return group

    def _pattern_group(self):
        layout = QGridLayout()
        self.selected = set()
        self.overrides = {}
        self.update_timer = QTimer(self)
        self.update_timer.setSingleShot(True)
        self.update_timer.timeout.connect(self._apply_pattern)

        modes = QHBoxLayout()
        self.mode_group = QButtonGroup(self)
        self.mode_pbs = {}
        for mode, label in ((ALL, "All on"), (ARC, "Arc"),
                            (CUSTOM, "Custom"), (OFF, "All off")):
            pb = QPushButton(label)
            pb.setCheckable(True)
            self.mode_group.addButton(pb)
            self.mode_pbs[mode] = pb
            modes.addWidget(pb)
        self.mode_pbs[OFF].setChecked(True)
        self.mode_pbs[ALL].setToolTip("All LEDs at the selected RGB and brightness")
        self.mode_pbs[CUSTOM].setToolTip("Recall your individual LED pattern")
        self.mode_group.buttonClicked.connect(self._mode_changed)
        layout.addLayout(modes, 0, 0, 1, 4)

        self.color_cb = QComboBox()
        self.color_cb.addItems(list(COLORS) + ["custom"])
        self.color_cb.activated.connect(self._preset)
        layout.addWidget(QLabel("Color"), 1, 0)
        layout.addWidget(self.color_cb, 1, 1, 1, 2)
        self.full_pb = QPushButton("Full white")
        self.full_pb.setToolTip("All 24 LEDs at maximum white and brightness")
        self.full_pb.clicked.connect(self._full_white)
        layout.addWidget(self.full_pb, 1, 3)

        self.sliders = []
        self.levels = []
        for row, label in enumerate(("Red", "Green", "Blue", "Brightness"), 2):
            slider = QSlider(Qt.Horizontal)
            spin = QSpinBox()
            for w in (slider, spin):
                w.setRange(0, 255)
                w.setValue(255)
            slider.valueChanged.connect(spin.setValue)
            spin.valueChanged.connect(slider.setValue)
            spin.valueChanged.connect(self._level_changed)
            self.sliders.append(slider)
            self.levels.append(spin)
            layout.addWidget(QLabel(label), row, 0)
            layout.addWidget(slider, row, 1, 1, 2)
            layout.addWidget(spin, row, 3)
        self.bright_sb = self.levels[-1]

        help_l = QLabel("Click an LED to toggle it. Right-click an LED "
                        "to set its color. Drag USB to align the ring as seen from above.")
        help_l.setWordWrap(True)
        layout.addWidget(help_l, 6, 0, 1, 4)
        self.diagram = LedRing()
        self.leds = self.diagram.leds
        self.quadrants = self.diagram.quadrants
        for q, button in enumerate(self.quadrants):
            button.clicked.connect(lambda _, q=q: self._toggle(self.diagram.quarter(q)))
        for q, button in enumerate(self.diagram.only_buttons):
            button.clicked.connect(lambda _, q=q: self._only_quarter(q))
        for n, led in self.leds.items():
            led.clicked.connect(lambda _, n=n: self._toggle([n]))
            led.customContextMenuRequested.connect(lambda _, n=n: self._pick_color(n))
        self.auto_quarters_cb = QCheckBox("Auto rotate quarters")
        self.auto_quarters_cb.setToolTip(
            "Keep Q0–Q3 fixed on screen and assign the nearest six LEDs to each. "
            "Uncheck to rotate the groups with the PCB.")
        quarters = QHBoxLayout()
        quarters.addWidget(self.auto_quarters_cb)
        quarters.addStretch()
        quarters.addWidget(QLabel("Quarter alignment"))
        self.quarter_alignment_cb = QComboBox()
        for degrees in (0, 45):
            self.quarter_alignment_cb.addItem(f"{degrees}°", degrees)
        self.quarter_alignment_cb.setToolTip(
            "At 0° Q0 starts at USB. At 45° Q0 spans both sides of USB. "
            "With Auto rotate quarters, the reference is the top of the screen.")
        quarters.addWidget(self.quarter_alignment_cb)
        layout.addLayout(quarters, 7, 0, 1, 4)
        reset = QPushButton("Clear individual colors")
        reset.clicked.connect(self._clear_colors)
        layout.addWidget(reset, 8, 0, 1, 4)
        row = 9
        layout.addWidget(QLabel("Arc width"), row, 0)
        self.width_sb = QSpinBox()
        self.width_sb.setRange(1, 24)
        self.width_sb.setValue(3)
        self.width_sb.setToolTip(
            "Adjacent LEDs lit together. Wider is brighter but less "
            "directional. 24 lights the whole ring")
        layout.addWidget(self.width_sb, row, 1)
        row += 1

        layout.addWidget(QLabel("Arc center"), row, 0)
        self.pos_slider = QSlider(Qt.Horizontal)
        self.pos_slider.setRange(1, 24)
        self.pos_slider.setValue(1)
        layout.addWidget(self.pos_slider, row, 1, 1, 2)
        self.pos_l = QLabel()
        layout.addWidget(self.pos_l, row, 3)
        row += 1

        for w in (self.width_sb, self.pos_slider):
            w.valueChanged.connect(self._pattern_changed)
        self._update_pos_label()
        return RingPanel(self.diagram, layout)

    def _capture_group(self):
        layout = QGridLayout()
        hint = QLabel("Preview starts at the selected LED. Rotation uses the color and "
                      "brightness from Lighting. The ring returns to your pattern afterward.")
        hint.setWordWrap(True)
        layout.addWidget(hint, 0, 0, 1, 4)
        self.rotation_diagram = LedRing()
        for led in self.rotation_diagram.leds.values():
            led.setEnabled(False)
        for button in self.rotation_diagram.quadrants + self.rotation_diagram.only_buttons:
            button.hide()
        self.rotation_width = QSpinBox()
        self.rotation_start = QSpinBox()
        for col, label, spin, source in (
                (0, "Arc width", self.rotation_width, self.width_sb),
                (2, "Start LED", self.rotation_start, self.pos_slider)):
            spin.setRange(1, 24)
            spin.setValue(source.value())
            spin.valueChanged.connect(source.setValue)
            source.valueChanged.connect(spin.setValue)
            layout.addWidget(QLabel(label), 2, col)
            layout.addWidget(spin, 2, col + 1)
        row = 3
        layout.addWidget(QLabel("LED 1 (deg)"), row, 0)
        self.led1_sb = QSpinBox()
        self.led1_sb.setRange(-180, 359)
        self.led1_sb.setValue(90)
        self.led1_sb.setToolTip(
            "Where LED 1 lights the target from, degrees counterclockwise "
            "from image right. Orients the ring diagram and the post "
            "processing direction maps")
        layout.addWidget(self.led1_sb, row, 1)
        layout.addWidget(QLabel("Drag USB to align"), row, 2, 1, 2)

        row += 1
        layout.addWidget(QLabel("Positions"), row, 0)
        self.steps_cb = QComboBox()
        for steps in STEPS:
            self.steps_cb.addItem("%u (%g°)" % (steps, 360 / steps),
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

        names = SnapshotNameLayout(self.ac.snapshot_widget)
        self.job_name_le = names.name
        self.snapshot_suffix_cb = names.suffix
        self.snapshot_suffix_cb.setToolTip("Format for the original rotation frames")
        layout.addLayout(names, row, 0, 1, 2)
        layout.addWidget(QLabel("FPS"), row, 2)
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
        layout.addWidget(QLabel("Loops"), row, 2)
        self.loops_sb = QSpinBox()
        self.loops_sb.setRange(1, 100)
        self.loops_sb.setValue(3)
        self.loops_sb.setToolTip(
            "The MP4 plays the captured sweep this many times. Frames are "
            "captured once. The GIF loops forever")
        layout.addWidget(self.loops_sb, row, 3)
        row += 1

        self.analyze_cb = QCheckBox("Save lighting analysis maps")
        self.analyze_cb.setChecked(True)
        self.analyze_cb.setToolTip(
            "Save max, min and mean images, lighting variation (range), "
            "preferred light direction (slope_dir) and scratch response "
            "(linear_feat) in analysis/. LED 1 angle orients the color wheels.")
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
        return RingPanel(self.rotation_diagram, layout)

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
            "rgb": self._rgb(),
            "brightness": self.bright_sb.value(),
            "width": self.width_sb.value(),
            "start": self.pos_slider.value(),
            "steps": self.steps_cb.currentData(),
            "settle": self.settle_sb.value(),
            "fps": self.fps_sb.value(),
            "gif": self.gif_cb.isChecked(),
            "mp4": self.mp4_cb.isChecked(),
            "loops": self.loops_sb.value(),
            "analyze": self.analyze_cb.isChecked(),
            "led1_deg": self.led1_sb.value(),
        }

    def _update_pos_label(self):
        n = self.pos_slider.maximum()
        self.pos_l.setText("LED %u (%.0f deg)" %
                           (self.pos_slider.value(),
                            led_angle_image(self.pos_slider.value(), n, self.diagram.angle)))

    def mode(self):
        for mode, pb in self.mode_pbs.items():
            if pb.isChecked():
                return mode
        return OFF

    def set_mode(self, mode):
        self.mode_pbs[mode].setChecked(True)
        self._mode_changed()

    def _mode_changed(self):
        self._pattern_changed()
        if self.mode() == OFF and not self.running():
            self._apply_pattern()

    def _rgb(self):
        return tuple(w.value() for w in self.levels[:3])

    def _preset(self, index):
        rgb = COLORS.get(self.color_cb.itemText(index), self._rgb())
        self._set_rgb(rgb)

    def _set_rgb(self, rgb):
        for spin, value in zip(self.levels[:3], rgb):
            spin.setValue(value)
        self._level_changed()

    def _full_white(self):
        self._set_rgb(COLORS["white"])
        self.bright_sb.setValue(255)
        self.set_mode(ALL)

    def _level_changed(self):
        rgb = self._rgb()
        self.color_cb.setCurrentText(next(
            (name for name, color in COLORS.items() if color == rgb), "custom"))
        self._pattern_changed()

    def _lit(self):
        if self.mode() == ALL:
            return set(self.leds)
        if self.mode() == ARC:
            return set(arc(len(self.leds), self.pos_slider.value(),
                           self.width_sb.value()))
        if self.mode() == CUSTOM:
            return self.selected.copy()
        return set()

    def _only_quarter(self, q):
        if self.mode() != CUSTOM:
            self.overrides.clear()
        self.selected = set(self.diagram.quarter(q))
        self.set_mode(CUSTOM)

    def _toggle(self, numbers):
        self.selected = self._lit()
        if self.mode() != CUSTOM:
            self.overrides.clear()
        if self.selected.issuperset(numbers):
            self.selected.difference_update(numbers)
        else:
            self.selected.update(numbers)
        self.set_mode(CUSTOM)

    def _pick_color(self, n):
        rgb = self._pixels()[n - 1] if n in self._lit() else self._rgb()
        color = QColorDialog.getColor(QColor(*rgb), self, "LED %d" % n)
        if color.isValid():
            self.selected = self._lit()
            if self.mode() != CUSTOM:
                self.overrides.clear()
            self.selected.add(n)
            self.overrides[n] = color.getRgb()[:3]
            self.set_mode(CUSTOM)

    def _clear_colors(self):
        self.overrides.clear()
        self._pattern_changed()

    def _pixels(self):
        pixels = arc_pixels(len(self.leds), self._lit(), self._rgb())
        if self.mode() == CUSTOM:
            for n in self.selected:
                if n in self.overrides:
                    pixels[n - 1] = self.overrides[n]
        return pixels

    def _pattern_changed(self, *_args):
        self._update_pos_label()
        self._show_patterns()
        if self.running():
            return
        if self.mode() == OFF:
            self.update_timer.stop()
        elif not self.update_timer.isActive():
            # Coalesce slider events without delaying feedback during a drag.
            self.update_timer.start(35)

    def _apply_pattern(self):
        if self.ring is None:
            return
        try:
            with self.lock:
                if not self._lit():
                    self.ring.off()
                else:
                    self.ring.set_brightness(self.bright_sb.value())
                    self.ring.set_pixels(self._pixels())
                    self.ring.enable()
        except Exception as e:
            self.status_l.setText("Lighting failed: %s" % e)
            self.ac.log("Ring light: %s" % e)
            return
        self._refresh_status()

    """
    Rotation capture
    """

    def running(self):
        return self.job is not None and self.job.is_alive()

    def _balance(self):
        if self.running():
            return
        if (self.ring is None or not self._lit() or not self.bright_sb.value()
                or not max(self._rgb())):
            self.wb_l.setText("Turn the ring on and set a nonzero brightness and color.")
            return
        if self.mode() == CUSTOM and self.selected.intersection(self.overrides):
            self.wb_l.setText("Clear individual colors or select All on first.")
            return
        if not self.ac.is_idle():
            self.wb_l.setText("Wait for the microscope to be idle.")
            return
        self.job = RingBalanceJob(self.ac, self.host, self.ring, self.lock,
                                  self._lit(), self.bright_sb.value(), max(self._rgb()))
        self._set_running(True)
        self.wb_l.setText("Balancing ring…")
        self.log_te.clear()
        self.progress.setValue(0)
        try:
            self.job.start()
        except OperationBusy as exc:
            self.job = None
            self._set_running(False)
            self.wb_l.setText(str(exc))
            self._apply_pattern()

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
        tag = self.job_name_le.text().strip()
        if tag:
            try:
                check_user_basename(tag)
            except ValueError as exc:
                self.run_l.setText(str(exc))
                return
        s["extension"] = self.snapshot_suffix_cb.currentText()
        basename = "ring_rotate_" + tag if tag else "ring_rotate"
        out_dir = snapshot_fn(basename, "", snapshot_dir)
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
        self.wb_pb.setEnabled(not running)
        self.wb_stop.setVisible(running and isinstance(self.job, RingBalanceJob))
        self.start_pb.setEnabled(not running)
        self.stop_pb.setEnabled(running)
        self.update_timer.stop()
        self.lighting.setEnabled(not running)
        for w in (self.connect_pb, self.steps_cb, self.loops_sb, self.analyze_cb,
                  self.rotation_width, self.rotation_start, self.led1_sb, self.rotation_diagram,
                  self.settle_sb, self.fps_sb, self.gif_cb, self.mp4_cb,
                  self.job_name_le, self.snapshot_suffix_cb):
            w.setEnabled(not running)

    def _log(self, msg):
        self.log_te.appendPlainText(msg)

    def _on_progress(self, frac, text):
        self.progress.setValue(int(round(frac * 100)))
        self.run_l.setText(text)
        if isinstance(self.job, RingBalanceJob):
            self.wb_l.setText(text)

    def _done(self, _job=None):
        job = self.job
        self._set_running(False)
        if isinstance(job, RingBalanceJob):
            if job.succeeded():
                self._set_rgb(job.rgb)
                self.update_timer.stop()
                message = "Ring balanced at R %d, G %d, B %d." % job.rgb
                if self.ac.usc.imager.white_balance_gains() is not None:
                    message += " Review the existing software gains before using both."
            else:
                message = job.error or job.result_message or "Balance failed"
            self.wb_l.setText(message)
            self.run_l.setText(message)
            self.ac.log("Ring light: " + message)
        elif job is not None and job.succeeded():
            self.run_l.setText("Saved to %s" % job.out_dir)
            self.ac.log("Ring light rotation: %s" % job.out_dir)
        else:
            msg = job.result_message if job is not None else None
            self.run_l.setText("Not completed: %s" % (msg or "failed"))
        # Back to the lighting selected before the run
        self._show_patterns()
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
        self.update_timer.stop()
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
        # Remember the user's mode, not a temporary rotation frame or the
        # power-off command sent during shutdown.
        s["quarter_alignment"] = self.quarter_alignment_cb.currentData()
        s["auto_quarters"] = self.auto_quarters_cb.isChecked()
        s["mode"] = self.mode()
        s["selected"] = sorted(self.selected)
        s["overrides"] = {str(n): rgb for n, rgb in self.overrides.items()}
        s["color"] = self.color_cb.currentText()
        cachej["ring_light"] = s

    def _cache_load(self, cachej):
        j = cachej.get("ring_light", {})
        if not j:
            return
        self.selected = set(j.get("selected", [])) & self.leds.keys()
        self.overrides = {n: tuple(j["overrides"][str(n)]) for n in self.leds
                          if str(n) in j.get("overrides", {})}
        self._set_rgb(j.get("rgb", COLORS.get(j.get("color"), COLORS["white"])))
        widgets = [
            ("brightness", self.bright_sb.setValue),
            ("width", self.width_sb.setValue),
            ("start", self.pos_slider.setValue),
            ("settle", self.settle_sb.setValue),
            ("fps", self.fps_sb.setValue),
            ("gif", self.gif_cb.setChecked),
            ("mp4", self.mp4_cb.setChecked),
            ("loops", self.loops_sb.setValue),
            ("analyze", self.analyze_cb.setChecked),
            ("led1_deg", self.led1_sb.setValue),
            ("auto_quarters", self.auto_quarters_cb.setChecked),
        ]
        for key, setter in widgets:
            if key in j:
                setter(j[key])
        alignment = self.quarter_alignment_cb.findData(j.get("quarter_alignment", 0))
        self.quarter_alignment_cb.setCurrentIndex(max(0, alignment))
        index = self.steps_cb.findData(j.get("steps"))
        if index >= 0:
            self.steps_cb.setCurrentIndex(index)
        # Restore power last, once brightness, RGB and the pattern are ready.
        # Older caches saved colors even when the ring was switched off.
        mode = j.get("mode")
        self.set_mode(mode if mode in (ALL, ARC, CUSTOM) else OFF)
