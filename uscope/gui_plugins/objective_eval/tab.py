"""
Objective eval tab (GUI plugin): identity of the objective under test,
slide positions, sequence options, then the capture job in the background
The captures and analysis are in uscope/objective_eval (Qt free)
"""


from PyQt5.QtCore import pyqtSignal
from PyQt5.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from uscope.threads import ShutdownPhase
from uscope.gui.scripting import QtScriptHost, exec_prompt
from uscope.gui.widgets import ArgusTab
from uscope.gui_plugins.calibrate.tab import CalTargetPanel
from uscope.cal import target as cal_target
from uscope.objective_eval import sequence
from uscope.objective_eval.job import ObjectiveEvalJob

CACHE_KEY = "objective_eval"
# Ticks of _poll_misc() (200 ms) between exposure label refreshes
EXPOSURE_POLL_TICKS = 10


class EvalScriptHost(QtScriptHost):
    """QtScriptHost plus the job's live metrics"""
    metric_sig = pyqtSignal(dict)

    def metric(self, d):
        self.metric_sig.emit(dict(d))


def _float_or_none(text):
    text = str(text).strip()
    if not text:
        return None
    return float(text)


class ObjectiveEvalTab(ArgusTab):
    COL_POS, COL_FIELD, COL_DZ, COL_WIDTH, COL_PEAK = range(5)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.job = None
        self.host = None
        self.clear_pos = None
        self._poll_ticks = 0
        self.step_cbs = {}
        self.metric_rows = {}

    def _initUI(self):
        self.host = EvalScriptHost(parent=self)
        self.host.log_sig.connect(self._log)
        self.host.progress_sig.connect(self._on_progress)
        self.host.prompt_sig.connect(self._on_prompt)
        self.host.done_sig.connect(self._done)
        self.host.metric_sig.connect(self._on_metric)

        layout = QVBoxLayout()
        intro = QLabel(
            "Capture a standard set of images of the calibration slide "
            "through the selected objective, one run per objective, then "
            "compare runs with utils/objective_eval_compare.py "
            "(docs/objective_eval.md). Use the same slide, camera settings "
            "and exposure for every objective you want to compare.")
        intro.setWordWrap(True)
        layout.addWidget(intro)
        layout.addWidget(self._identity_group())
        layout.addWidget(self._slide_group())
        layout.addWidget(self._sequence_group())
        layout.addWidget(self._run_group())
        layout.addStretch()
        inner = QWidget()
        inner.setLayout(layout)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(inner)
        outer = QVBoxLayout()
        outer.addWidget(scroll)
        self.setLayout(outer)

    def _identity_group(self):
        group = QGroupBox("Objective under test")
        layout = QGridLayout()
        layout.addWidget(QLabel("Label"), 0, 0)
        self.label_le = QLineEdit()
        self.label_le.setPlaceholderText("ex: Mitutoyo M Plan Apo 5x")
        self.label_le.setToolTip("Names the run directory and the report")
        layout.addWidget(self.label_le, 0, 1, 1, 3)
        layout.addWidget(QLabel("Serial"), 1, 0)
        self.serial_le = QLineEdit()
        layout.addWidget(self.serial_le, 1, 1)
        layout.addWidget(QLabel("NA"), 1, 2)
        self.na_le = QLineEdit()
        self.na_le.setToolTip(
            "Numerical aperture if known: sizes the Z sweep and the "
            "diffraction limit in the report")
        layout.addWidget(self.na_le, 1, 3)
        layout.addWidget(QLabel("Magnification"), 2, 0)
        self.mag_le = QLineEdit()
        layout.addWidget(self.mag_le, 2, 1)
        layout.addWidget(QLabel("Argus objective"), 2, 2)
        self.objective_l = QLabel()
        self.objective_l.setToolTip(
            "Selected pyuscope objective: its field of view sizes the grid "
            "moves and its um / pixel scales the results. Recorded in the "
            "manifest")
        layout.addWidget(self.objective_l, 2, 3)
        layout.addWidget(QLabel("Notes"), 3, 0)
        self.notes_te = QTextEdit()
        self.notes_te.setMaximumHeight(60)
        self.notes_te.setPlaceholderText(
            "Condition, illumination, anything else to remember")
        layout.addWidget(self.notes_te, 3, 1, 1, 3)
        self.fill_pb = QPushButton("Fill from Argus objective")
        self.fill_pb.setToolTip(
            "Copy the name, NA and magnification of the selected objective")
        self.fill_pb.clicked.connect(self._fill_from_objective)
        layout.addWidget(self.fill_pb, 4, 1)
        layout.setColumnStretch(1, 1)
        layout.setColumnStretch(3, 1)
        group.setLayout(layout)
        return group

    def _slide_group(self):
        group = QGroupBox("Slide and camera")
        layout = QVBoxLayout()
        hint = QLabel(
            "Feature positions are shared with the Calibrate tab (saved per "
            "unit). Rotate the slide 3 to 8° so chrome edges are slanted "
            "for MTF. Turn auto exposure off and keep the exposure the same "
            "across objectives.")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.target_panel = CalTargetPanel(self.ac)
        layout.addWidget(self.target_panel)

        row = QHBoxLayout()
        row.addWidget(QLabel("Primary feature"))
        self.primary_cb = QComboBox()
        self.primary_cb.setToolTip(
            "Feature the center frames, grid and clear glass offset are "
            "built around. Must fit in the field at every grid position")
        row.addWidget(self.primary_cb)
        self.goto_pb = QPushButton("Go to")
        self.goto_pb.clicked.connect(self._goto_primary)
        row.addWidget(self.goto_pb)
        row.addStretch()
        layout.addLayout(row)

        row = QHBoxLayout()
        row.addWidget(QLabel("Clear glass"))
        self.clear_l = QLabel()
        self.clear_l.setToolTip(
            "Blank area for brightness / vignetting frames. Unset: the "
            "primary feature plus the offset below")
        row.addWidget(self.clear_l)
        self.clear_set_pb = QPushButton("Set to current")
        self.clear_set_pb.clicked.connect(self._set_clear_current)
        row.addWidget(self.clear_set_pb)
        self.clear_unset_pb = QPushButton("Unset")
        self.clear_unset_pb.clicked.connect(self._unset_clear)
        row.addWidget(self.clear_unset_pb)
        row.addStretch()
        layout.addLayout(row)

        row = QHBoxLayout()
        row.addWidget(QLabel("Exposure"))
        self.exposure_l = QLabel("?")
        row.addWidget(self.exposure_l)
        row.addStretch()
        layout.addLayout(row)
        group.setLayout(layout)
        return group

    def _sequence_group(self):
        group = QGroupBox("Sequence")
        layout = QGridLayout()
        row = 0
        for step in sequence.STEPS:
            cb = QCheckBox(sequence.STEP_TITLES[step])
            cb.setChecked(True)
            cb.stateChanged.connect(lambda _s: self._update_estimate())
            self.step_cbs[step] = cb
            layout.addWidget(cb, row, 0, 1, 4)
            row += 1
        self.autofocus_cb = QCheckBox(
            "Autofocus at the start and at each feature")
        self.autofocus_cb.setChecked(True)
        self.autofocus_cb.setToolTip(
            "Off: the current Z is the reference focus (focus by hand first)")
        layout.addWidget(self.autofocus_cb, row, 0, 1, 4)
        row += 1

        def spin(label, tip, lo, hi, step, decimals=None, col=0):
            layout.addWidget(QLabel(label), row, col)
            if decimals is None:
                sb = QSpinBox()
            else:
                sb = QDoubleSpinBox()
                sb.setDecimals(decimals)
            sb.setRange(lo, hi)
            sb.setSingleStep(step)
            sb.setToolTip(tip)
            sb.valueChanged.connect(lambda _v: self._update_estimate())
            layout.addWidget(sb, row, col + 1)
            return sb

        self.center_n_sb = spin("Center frames", "Frames at the center", 1, 20,
                                1)
        self.clear_n_sb = spin("Clear frames",
                               "Frames of clear glass",
                               1,
                               20,
                               1,
                               col=2)
        row += 1
        self.grid_n_sb = spin("Grid", "Grid is N x N field positions", 1, 7, 1)
        self.grid_extent_sb = spin(
            "Grid extent", "Fraction of the half field the grid spans "
            "(0.8: feature at 80% of the way to the edge)",
            0.1,
            1.0,
            0.1,
            decimals=2,
            col=2)
        row += 1
        self.z_range_sb = spin("Z sweep ± (um)",
                               "Z sweep range around the reference focus",
                               0.0,
                               2000.0,
                               5.0,
                               decimals=1)
        self.z_step_sb = spin("Z step (um)",
                              "Z sweep step",
                              0.1,
                              500.0,
                              1.0,
                              decimals=1,
                              col=2)
        row += 1
        self.sweep_crop_sb = spin(
            "Sweep crop", "Fraction of the frame saved around the feature "
            "for sweep frames (1: full frames)",
            0.05,
            1.0,
            0.1,
            decimals=2)
        layout.addWidget(QLabel("Clear offset (mm)"), row, 2)
        off = QHBoxLayout()
        self.clear_dx_sb = QDoubleSpinBox()
        self.clear_dx_sb.setRange(-100, 100)
        self.clear_dx_sb.setDecimals(2)
        self.clear_dy_sb = QDoubleSpinBox()
        self.clear_dy_sb.setRange(-100, 100)
        self.clear_dy_sb.setDecimals(2)
        for sb in (self.clear_dx_sb, self.clear_dy_sb):
            sb.setToolTip("Clear glass XY offset from the primary feature "
                          "when no clear position is set")
            off.addWidget(sb)
        layout.addLayout(off, row, 3)
        row += 1
        self.z_defaults_pb = QPushButton("Z sweep from NA")
        self.z_defaults_pb.setToolTip(
            "Range / step for about ±2 depths of field at the NA above")
        self.z_defaults_pb.clicked.connect(self._z_from_na)
        layout.addWidget(self.z_defaults_pb, row, 0)
        self.defaults_pb = QPushButton("Defaults")
        self.defaults_pb.clicked.connect(
            lambda: self.set_config(sequence.default_config()))
        layout.addWidget(self.defaults_pb, row, 1)
        self.estimate_l = QLabel()
        layout.addWidget(self.estimate_l, row, 2, 1, 2)
        layout.setColumnStretch(1, 1)
        layout.setColumnStretch(3, 1)
        group.setLayout(layout)
        self.set_config(sequence.default_config())
        return group

    def _run_group(self):
        group = QGroupBox("Run")
        layout = QVBoxLayout()
        row = QHBoxLayout()
        self.start_pb = QPushButton("Start")
        self.start_pb.setToolTip(
            "Capture in the background. Position the primary feature in "
            "the center and focus first")
        self.start_pb.clicked.connect(self._start)
        row.addWidget(self.start_pb)
        self.stop_pb = QPushButton("Stop")
        self.stop_pb.setEnabled(False)
        self.stop_pb.clicked.connect(self._stop)
        row.addWidget(self.stop_pb)
        self.status_l = QLabel("Idle")
        row.addWidget(self.status_l)
        row.addStretch()
        layout.addLayout(row)
        self.progress = QProgressBar()
        layout.addWidget(self.progress)
        self.run_l = QLabel()
        self.run_l.setWordWrap(True)
        layout.addWidget(self.run_l)

        self.metrics = QTableWidget(0, 5)
        self.metrics.setHorizontalHeaderLabels(
            ["Grid", "Field", "Best dz (um)", "FWHM (um)", "Peak"])
        self.metrics.setToolTip(
            "Live: best focus relative to the center focus and focus curve "
            "width per grid position")
        self.metrics.verticalHeader().setVisible(False)
        self.metrics.setMaximumHeight(220)
        layout.addWidget(self.metrics)
        self.summary_l = QLabel()
        self.summary_l.setWordWrap(True)
        layout.addWidget(self.summary_l)

        self.log_te = QTextEdit()
        self.log_te.setReadOnly(True)
        self.log_te.setMinimumHeight(160)
        layout.addWidget(self.log_te)
        group.setLayout(layout)
        return group

    def _post_ui_init(self):
        sig = getattr(self.ac, "objectiveChanged", None)
        if sig is not None:
            sig.connect(lambda _config: self._refresh_objective())
        self._refresh_objective()
        self._refresh_points()
        self._refresh_clear()
        self._update_estimate()

    """
    State
    """

    def _microscope(self):
        return getattr(self.ac, "microscope", None)

    def _objective_config(self):
        try:
            return self._microscope().objective_state.config() or {}
        except Exception:
            return {}

    def _refresh_objective(self):
        cfg = self._objective_config()
        self.objective_l.setText(cfg.get("name") or "(none)")

    def _fill_from_objective(self):
        cfg = self._objective_config()
        if cfg.get("name"):
            self.label_le.setText(cfg["name"])
        if cfg.get("na") is not None:
            self.na_le.setText("%g" % cfg["na"])
        if cfg.get("magnification") is not None:
            self.mag_le.setText("%g" % cfg["magnification"])

    def _refresh_points(self):
        store = getattr(self._microscope(), "cal_store", None)
        name = cal_target.selected(store) if store else cal_target.DEFAULT
        t = cal_target.get_target(name)
        current = self.primary_cb.currentData()
        self.primary_cb.clear()
        for point, label in (t.points if t else ()):
            self.primary_cb.addItem(label, point)
        idx = self.primary_cb.findData(current
                                       or sequence.DEFAULT_CONFIG["primary"])
        if idx >= 0:
            self.primary_cb.setCurrentIndex(idx)

    def _refresh_clear(self):
        if self.clear_pos:
            self.clear_l.setText("X %0.3f Y %0.3f" %
                                 (self.clear_pos["x"], self.clear_pos["y"]))
        else:
            self.clear_l.setText("(not set: use offset)")

    def _poll_misc(self):
        self._poll_ticks += 1
        if self._poll_ticks % EXPOSURE_POLL_TICKS:
            return
        try:
            disp = self.ac.get_exposure_disp_property()
            value = self.ac.imager.get_property(disp) if disp else None
            self.exposure_l.setText("?" if value is None else "%s" % (value, ))
        except Exception:
            pass

    def identity(self):
        """User entered objective fields"""
        try:
            na = _float_or_none(self.na_le.text())
        except ValueError:
            na = None
        try:
            mag = _float_or_none(self.mag_le.text())
        except ValueError:
            mag = None
        return {
            "label": self.label_le.text().strip(),
            "serial": self.serial_le.text().strip(),
            "na": na,
            "magnification": mag,
            "notes": self.notes_te.toPlainText().strip(),
        }

    def set_identity(self, j):
        j = j or {}
        self.label_le.setText(j.get("label") or "")
        self.serial_le.setText(j.get("serial") or "")
        self.na_le.setText("" if j.get("na") is None else "%g" % j["na"])
        self.mag_le.setText("" if j.get("magnification") is None else "%g" %
                            j["magnification"])
        self.notes_te.setPlainText(j.get("notes") or "")

    def config(self):
        """Sequence config from the widgets (plus "autofocus")"""
        return {
            "steps": [s for s, cb in self.step_cbs.items() if cb.isChecked()],
            "primary":
            self.primary_cb.currentData()
            or sequence.DEFAULT_CONFIG["primary"],
            "center_n":
            self.center_n_sb.value(),
            "clear_n":
            self.clear_n_sb.value(),
            "grid_n":
            self.grid_n_sb.value(),
            "grid_extent":
            self.grid_extent_sb.value(),
            "z_range_um":
            self.z_range_sb.value(),
            "z_step_um":
            self.z_step_sb.value(),
            "sweep_crop":
            self.sweep_crop_sb.value(),
            "clear_offset_mm":
            [self.clear_dx_sb.value(),
             self.clear_dy_sb.value()],
            "autofocus":
            self.autofocus_cb.isChecked(),
        }

    def set_config(self, j):
        autofocus = (j or {}).get("autofocus", True)
        try:
            config = sequence.normalize_config(j)
        except ValueError:
            config = sequence.default_config()
        for step, cb in self.step_cbs.items():
            cb.setChecked(step in config["steps"])
        self.autofocus_cb.setChecked(bool(autofocus))
        idx = self.primary_cb.findData(config["primary"])
        if idx >= 0:
            self.primary_cb.setCurrentIndex(idx)
        self.center_n_sb.setValue(config["center_n"])
        self.clear_n_sb.setValue(config["clear_n"])
        self.grid_n_sb.setValue(config["grid_n"])
        self.grid_extent_sb.setValue(config["grid_extent"])
        self.z_range_sb.setValue(config["z_range_um"])
        self.z_step_sb.setValue(config["z_step_um"])
        self.sweep_crop_sb.setValue(config["sweep_crop"])
        self.clear_dx_sb.setValue(config["clear_offset_mm"][0])
        self.clear_dy_sb.setValue(config["clear_offset_mm"][1])
        self._update_estimate()

    def _update_estimate(self):
        try:
            counts = sequence.plan_counts(self.config())
        except ValueError as e:
            self.estimate_l.setText(str(e))
            return
        total = sum(counts.values())
        self.estimate_l.setText("%u frames (%s)" %
                                (total, ", ".join("%s %u" % (k, v)
                                                  for k, v in counts.items())))

    def _z_from_na(self):
        na = self.identity()["na"] or self._objective_config().get("na")
        if not na:
            self.status_l.setText("Enter the NA first")
            return
        rng, step = sequence.default_z_sweep(na)
        self.z_range_sb.setValue(rng)
        self.z_step_sb.setValue(step)
        dof = sequence.depth_of_field_um(na)
        self.status_l.setText("NA %g: depth of field about %0.0f um" %
                              (na, dof))

    def _cache_save(self, cachej):
        cachej[CACHE_KEY] = {
            "objective": self.identity(),
            "config": self.config(),
        }

    def _cache_load(self, cachej):
        j = cachej.get(CACHE_KEY) or {}
        if "objective" in j:
            self.set_identity(j["objective"])
        if "config" in j:
            self.set_config(j["config"])

    def _cache_sn_save(self, cachej):
        cachej[CACHE_KEY] = {"clear_pos": self.clear_pos}

    def _cache_sn_load(self, cachej):
        self.clear_pos = (cachej.get(CACHE_KEY) or {}).get("clear_pos")
        self._refresh_clear()

    """
    Stage
    """

    def _current_xy(self):
        pos = self.ac.motion_thread.get_pos_cache()
        if not pos or pos.get("x") is None or pos.get("y") is None:
            self.status_l.setText("Stage position not known yet")
            return None
        return {"x": pos["x"], "y": pos["y"]}

    def _set_clear_current(self):
        pos = self._current_xy()
        if pos:
            self.clear_pos = pos
            self._refresh_clear()

    def _unset_clear(self):
        self.clear_pos = None
        self._refresh_clear()

    def _goto_primary(self):
        point = self.primary_cb.currentData()
        store = self._microscope().cal_store
        pos = cal_target.positions(store).get(point) or {}
        pos = {a: v for a, v in pos.items() if v is not None}
        if not pos:
            self.status_l.setText("%s: no position set" % point)
            return
        try:
            self.ac.motion.check_valid_position(pos)
        except Exception as e:
            self.status_l.setText("Can't move: %s" % e)
            return
        self.ac.log("Objective eval: moving to %s" % point)
        self.ac.motion_thread.move_absolute(pos)

    """
    Run
    """

    def running(self):
        return self.job is not None and self.job.is_alive()

    def _start(self):
        if self.running():
            return
        if self.ac.scan_runner.is_running() or not self.ac.is_idle():
            self.status_l.setText(
                "Not started: wait for the microscope to be idle")
            self.ac.log("Objective eval not started: microscope is busy")
            return
        identity = self.identity()
        if not identity["label"]:
            self.status_l.setText("Enter a label for the objective")
            return
        try:
            config = self.config()
            sequence.normalize_config(config)
        except ValueError as e:
            self.status_l.setText(str(e))
            return
        store = self._microscope().cal_store
        target = cal_target.selected(store)
        positions = cal_target.positions(store, target)
        primary = config["primary"]
        if (positions.get(primary) or {}).get("x") is None:
            self.status_l.setText(
                "Set the %s position first (Set to current)" % primary)
            return
        self.job = ObjectiveEvalJob(self.ac,
                                    host=self.host,
                                    config=config,
                                    objective=identity,
                                    target=target,
                                    positions=positions,
                                    clear_pos=self.clear_pos)
        self.log_te.clear()
        self.metrics.setRowCount(0)
        self.metric_rows = {}
        self.summary_l.setText("")
        self.run_l.setText("")
        self.progress.setValue(0)
        self.status_l.setText("Running")
        self._set_running(True)
        self.ac.log("Objective eval: starting run for %s" % identity["label"])
        self.job.reset()
        self.job.start()

    def _stop(self):
        if self.running():
            self.status_l.setText("Stopping")
            self.job.shutdown()

    def _set_running(self, running):
        self.start_pb.setEnabled(not running)
        self.stop_pb.setEnabled(running)
        self.target_panel.set_running(running)
        for w in (self.goto_pb, self.clear_set_pb, self.clear_unset_pb,
                  self.defaults_pb):
            w.setEnabled(not running)

    def _log(self, s):
        self.log_te.append(s)

    def _on_progress(self, frac, text):
        self.progress.setValue(int(frac * 100))
        self.status_l.setText(text)

    def _on_prompt(self, title, text, buttons, box_ev):
        exec_prompt(self, title, text, buttons, box_ev)

    def _on_metric(self, d):
        kind = d.get("type")
        if kind == "grid":
            key = d["key"]
            row = self.metric_rows.get(key)
            if row is None:
                row = self.metrics.rowCount()
                self.metrics.insertRow(row)
                self.metric_rows[key] = row
            fx, fy = d["field"]
            cells = [
                key,
                "%+0.2f, %+0.2f" % (fx, fy),
                "-" if d.get("best_dz_um") is None else "%+0.1f%s" %
                (d["best_dz_um"], " (clipped)" if d.get("clipped") else ""),
                "-" if d.get("width_um") is None else "%0.1f" % d["width_um"],
                "-" if d.get("peak") is None else "%0.4g" % d["peak"],
            ]
            for col, text in enumerate(cells):
                self.metrics.setItem(row, col, QTableWidgetItem(text))
            self.metrics.resizeColumnsToContents()
        elif kind == "grid_summary":
            if d.get("center_vs_corners_um") is not None:
                self.summary_l.setText(
                    "Corners focus %+0.1f um from the center, best focus "
                    "spread %0.1f um over the grid" %
                    (d["center_vs_corners_um"], d["spread_um"]))
        elif kind == "frame" and self.job is not None and self.job.eval_run:
            self.run_l.setText(self.job.eval_run.path)

    def _done(self, _job=None):
        ok = self.job is not None and self.job.succeeded()
        self._set_running(False)
        if ok:
            self.status_l.setText("Finished")
            self.progress.setValue(100)
        else:
            self.status_l.setText(
                "Stopped / failed: %s" %
                (self.job.result_message if self.job else ""))
        if self.job is not None and self.job.eval_run is not None:
            self.run_l.setText(self.job.eval_run.path)
            self.ac.log(
                "Objective eval: %s, run in %s" %
                ("finished" if ok else "stopped", self.job.eval_run.path))
            if ok:
                self._log("Compare with: python3 utils/objective_eval_"
                          "compare.py %s ..." % self.job.eval_run.path)

    def _shutdown_request(self, phase):
        if phase == ShutdownPhase.INITIAL and self.running():
            self.job.shutdown()

    def _shutdown_join(self):
        if self.job is not None:
            self.job.join(timeout=5.0)
