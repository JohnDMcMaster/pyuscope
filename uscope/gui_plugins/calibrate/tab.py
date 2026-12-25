"""
Calibrate tab: collect / analyze / apply each calibration (GUI plugin)
The calibration data itself (uscope/cal, Settings => Calibration page) is
core: see uscope/gui/cal_store.py
"""

import datetime
import glob
import os
import traceback

from PyQt5.QtCore import QSize, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QFont, QImage, QPixmap
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QAbstractScrollArea,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from uscope.scripting import ScriptJob
from uscope.threads import ShutdownPhase
from uscope.gui.scripting import QtScriptHost, exec_prompt
from uscope.gui.widgets import ArgusTab
from uscope.cal import params as cal_params
from uscope.cal import sites as cal_sites
from uscope.cal import target as cal_target
from uscope.cal.analysis import track
from uscope.cal.base import ROW_BREAK, Calibration, Quality, session_root
from uscope.cal.registry import all_cals, get as get_cal
from uscope.cal.session import CalSession
from uscope.cal.store import CalEntry, scope_matches, scope_tuple
from uscope.util import format_when, readj

# Older name: QtScriptHost forwards progress() now
CalScriptHost = QtScriptHost


class CalibrationRunPlugin(ScriptJob):
    """
    Background job collecting / analyzing a set of calibrations
    """
    def __init__(self,
                 session,
                 names,
                 quality=Quality.QUICK,
                 host=None,
                 options=None,
                 xy_sleep=0.0):
        super().__init__(session, host=host)
        self._names = names
        self._quality = quality
        self._options = options
        self._xy_sleep = xy_sleep
        self.cal_session = None

    def run_job(self):
        from uscope.cal.context import CalContext
        from uscope.cal.report import write_report

        ctx = CalContext(plugin=self,
                         quality=self._quality,
                         prompt_fn=self.prompt,
                         progress_fn=self.host.progress,
                         options=self._options,
                         xy_sleep=self._xy_sleep)
        self.cal_session = CalSession(self.session.microscope,
                                      self._names,
                                      quality=self._quality)
        self.cal_session.run_collect_analyze(ctx)
        write_report(self.cal_session)


def cal_run_names(name):
    """name plus its hard requires (transitive), name first"""
    names = [name]
    for n in names:
        for req in get_cal(n).requires:
            if req not in names:
                names.append(req)
    return names


def cal_run_first_titles(name):
    """Titles of recommended setup steps (soft requires) for name"""
    return [get_cal(n).title for n in get_cal(name).soft_requires]


# CalRunWidget.calibration_status(): calibration present but turned off
DISABLED = "disabled"


class _DisplayParam:
    """A number parameter shown in another unit: stored value × scale"""
    def __init__(self, param, unit, scale, decimals):
        self._param = param
        self.unit = unit
        self.scale = scale
        self.decimals = decimals

    def __getattr__(self, name):
        return getattr(self._param, name)

    def _scaled(self, value):
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value * self.scale
        return None

    def format_table(self, value):
        v = self._scaled(value)
        if v is None:
            return self._param.format_table(value)
        return "%0.*f" % (self.decimals, v)

    def format(self, value):
        v = self._scaled(value)
        if v is None:
            return self._param.format(value)
        return "%0.6g" % v

    def format_unit(self, value):
        s = self.format(value)
        if value is not None and s and self.unit:
            s += " " + self.unit
        return s


class CalValuePanel(QGroupBox):
    """
    Table of factory / current / newly measured value of each store key a
    calibration writes, with when it was last calibrated above
    Values never carry units: they go in the column headers

    targets: [(key, scope)] where scope is what the value is used for now
    (ex: active objective). Shows the best matching entry of each layer
    stats: also show the median / std dev the new value was derived from
    """
    MAX_CHARS = 60
    COL_PARAM, COL_FACTORY, COL_CURRENT = range(3)

    def __init__(self,
                 ac,
                 targets,
                 stats=False,
                 title=None,
                 display_units=None,
                 parent=None):
        super().__init__(parent)
        self.ac = ac
        self.stats = stats
        # See Calibration.display_units
        self.display_units = dict(display_units or {})
        self.targets = []
        self.new_entries = []
        # (key, scope) => per-unit entry in use (see user_entries())
        self.user = {}
        # (key, scope tuple, field) => {"current", "new", "new_entry"}
        self.raw = {}
        layout = QVBoxLayout()
        self.layout_ = layout
        if title:
            title_l = QLabel("<b>%s</b>" % title)
            layout.addWidget(title_l)
        self.last_l = QLabel()
        self.last_l.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.table = QTableWidget(0, 0)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.NoSelection)
        self.table.setWordWrap(False)
        self.table.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeToContents)
        header.setStretchLastSection(False)
        self.table.setSizeAdjustPolicy(QAbstractScrollArea.AdjustToContents)
        self.table.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        layout.addWidget(self.last_l)
        layout.addWidget(self.table, 0, Qt.AlignLeft)
        self.setLayout(layout)
        self.set_targets(targets)

    def set_targets(self, targets):
        self.targets = [(key, dict(scope)) for key, scope in targets]
        self.refresh()

    def set_new_entries(self, entries):
        self.new_entries = list(entries)
        self.refresh()

    def user_entries(self):
        """Per-unit entries currently shown (what Factory reset removes)"""
        return [e for e in self.user.values() if e is not None]

    def _match_new(self, key, scope):
        for e in self.new_entries:
            if e.key == key and scope_matches(e.scope, scope):
                return e
        return None

    def _param(self, key):
        """Parameter as displayed here (unit override)"""
        param = cal_params.get_param(key)
        display = self.display_units.get(key)
        if display is None:
            return param
        return _DisplayParam(param, *display)

    def _rows(self):
        """targets plus new entries that don't apply to any target"""
        rows = list(self.targets)
        for e in self.new_entries:
            if not any(e.key == key and scope_matches(e.scope, scope)
                       for key, scope in rows):
                rows.append((e.key, dict(e.scope)))
        return rows

    def refresh(self):
        self.user = {}
        self.raw = {}
        microscope = getattr(self.ac, "microscope", None)
        if microscope is None or getattr(microscope, "cal_store",
                                         None) is None:
            self.last_l.setText("Calibration store not available")
            self.table.setRowCount(0)
            return
        rows = self._rows()
        units = {self._param(key).unit for key, _scope in rows}
        # Mixed units (unusual): each row names its unit instead
        unit = units.pop() if len(units) == 1 else None
        suffix = "\n(%s)" % unit if unit else ""
        labels = ["Parameter", "Factory" + suffix, "Current" + suffix]
        if self.stats:
            labels += ["Median" + suffix, "Std dev" + suffix]
        labels += ["New" + suffix, "% Change"]
        # A parameter made of a few numbers (ex: crop top / bottom / left /
        # right) gets one row per number
        one_param = len({key for key, _scope in rows}) == 1
        table_rows = []
        for key, scope in rows:
            fields = getattr(cal_params.get_param(key), "fields", ())
            for field in [f[0] for f in fields] or [None]:
                table_rows.append((key, scope, field))
        never = []
        dates = []
        all_cells = []
        for key, scope, field in table_rows:
            try:
                cells = self._row_cells(microscope,
                                        key,
                                        scope,
                                        mixed_units=len(units) > 0,
                                        field=field,
                                        field_only=one_param)
            except Exception as e:
                traceback.print_exc()
                cells = [(key, None), (str(e), None)]
            all_cells.append(cells)
            user = self.user.get((key, scope_tuple(scope)))
            if user is not None and user.enabled:
                dates.append(user.measured_at)
            elif field is None:
                never.append(cells[0][0])
            elif not never or never[-1] != cal_params.get_param(key).title:
                never.append(cal_params.get_param(key).title)
        self._show(labels, table_rows, all_cells, suffix)
        if not dates:
            last = "never (using factory values)"
        else:
            last = format_when(max(dates))
            if never and len(table_rows) > 1:
                last += "  (not calibrated: %s)" % ", ".join(never)
        self.last_l.setText("<b>Last calibration:</b> %s" % last)

    @staticmethod
    def _fill(table, labels, cells_rows):
        """cells_rows: [[(text, tooltip)] per column] per row"""
        table.setColumnCount(len(labels))
        table.setHorizontalHeaderLabels(labels)
        table.setRowCount(len(cells_rows))
        for i, cells in enumerate(cells_rows):
            for col in range(len(labels)):
                text, tip = cells[col] if col < len(cells) else ("", None)
                item = QTableWidgetItem(text)
                item.setToolTip(tip or text)
                if col != CalValuePanel.COL_PARAM:
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                table.setItem(i, col, item)
        table.resizeRowsToContents()

    def _show(self, labels, table_rows, all_cells, suffix):
        """
        labels: column headers, all_cells: _row_cells() of each table_rows
        (key, scope, field)
        """
        self._fill(self.table, labels, all_cells)
        self._fit_height()

    def _fit_height(self, table=None):
        """Show every row without a vertical scroll bar"""
        table = table or self.table
        header = table.horizontalHeader()
        height = header.sizeHint().height() + 2 * table.frameWidth()
        for i in range(table.rowCount()):
            height += table.rowHeight(i)
        # The table is as wide as its contents unless the panel is narrower
        if self.isVisible() and header.length() + 2 * table.frameWidth(
        ) > self.contentsRect().width():
            height += table.horizontalScrollBar().sizeHint().height()
        table.setFixedHeight(height)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_height()

    @staticmethod
    def _n_std(entry):
        if not entry.std:
            return "0"
        return "%g" % round(
            (float(entry.value) - entry.extra["median"]) / entry.std, 2)

    def _row_cells(self,
                   microscope,
                   key,
                   scope,
                   mixed_units=False,
                   field=None,
                   field_only=False):
        """
        [(text, tooltip)] per column
        field: just this field of a FieldsParam value
        field_only: name the row by the field alone (one parameter table)
        """
        store = microscope.cal_store
        row = cal_params.CalRow(microscope, cal_params.get_param(key), scope)
        param = self._param(key)

        def table_text(value):
            if field is None:
                return param.format_table(value)
            v = param.get_fields(value).get(field)
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                return "?" if v is None else str(v)
            return "%0.*f" % (param.decimals, v)

        def fmt(value):
            if value is None:
                return "none", "No correction"
            s = table_text(value)
            if len(s) > self.MAX_CHARS:
                s = s[:self.MAX_CHARS] + "…"
            full = param.format_unit(value)
            desc = row.describe(value)
            if desc:
                full += " (%s)" % desc
            return s, full

        # Not measured yet: as wide as a number so the layout doesn't change
        # U+2007 FIGURE SPACE is digit width
        try:
            blank = "\u2007" * len(
                param.format_table(0.0) if field is None else "%0.*f" %
                (param.decimals, 0.0))
        except Exception:
            blank = ""

        name = param.title
        if field is not None:
            field_name = field.replace("_", " ")
            name = (field_name.capitalize() if field_only else "%s: %s" %
                    (param.title, field_name))
        if scope:
            name += " (%s)" % cal_params.scope_label(scope)
        if mixed_units and param.unit:
            name += " [%s]" % param.unit

        factory_entry = store.get(key, scope, include_user=False)
        if factory_entry is not None:
            factory = param.entry_value(microscope, factory_entry)
            where = "factory calibration.j5"
        else:
            factory = row.nominal()
            where = param.nominal_label(microscope, scope)
        factory_s, factory_tip = fmt(factory)
        factory_cell = (factory_s, "%s [%s]" % (factory_tip, where))

        user = store.get(key,
                         scope,
                         include_disabled=True,
                         include_factory=False)
        self.user[(key, scope_tuple(scope))] = user
        current = factory
        if user is not None and user.enabled:
            current = param.entry_value(microscope, user)
            s, tip = fmt(current)
            current_cell = (s, "%s: per-unit calibration, measured %s%s" %
                            (tip, format_when(user.measured_at),
                             ", %s" % user.source if user.source else ""))
        elif user is not None:
            # Shadows the factory value at the same scope
            effective = store.get(key, scope)
            if effective is not None:
                current = param.entry_value(microscope, effective)
                where_now = ("calibration.j5" if effective.identity() in {
                    e.identity()
                    for e in store.entries(include_factory=False)
                } else "factory calibration.j5")
            else:
                current = row.nominal()
                where_now = param.nominal_label(microscope, scope)
            s, tip = fmt(current)
            current_cell = (s, "%s: per-unit calibration disabled [%s]" %
                            (tip, where_now))
        else:
            current_cell = (factory_s, "%s: %s [%s]" %
                            (factory_tip, "never calibrated", where))

        new = self._match_new(key, scope)
        stats_cells = []
        if self.stats:
            n = " (n=%u)" % new.n if new is not None and new.n else ""
            for value, what in ((None if new is None else
                                 new.extra.get("median"), "Median"),
                                (None if new is None else new.std,
                                 "Standard deviation")):
                if value is None:
                    stats_cells.append((blank, "Not measured yet"))
                else:
                    stats_cells.append(
                        (param.format_table(value),
                         "%s of the measurements%s" % (what, n)))
        change_cell = ("", "Not measured yet")
        self.raw[(key, scope_tuple(scope), field)] = {
            "current": current,
            "new": None if new is None else param.entry_value(microscope, new),
            "new_entry": new,
        }
        if new is None:
            new_cell = (blank, "Not measured yet")
        else:
            new_value = param.entry_value(microscope, new)
            change_cell = self._change_cell(param, field, current, new_value)
            s, tip = fmt(new_value)
            if new.extra.get("median") is not None:
                tip += " (median + %s std dev)" % self._n_std(new)
            applied = (user is not None
                       and user.measured_at == new.measured_at)
            if applied:
                new_cell = (s, tip + ": applied")
            else:
                new_cell = (s,
                            tip + ": not applied yet, Apply results to use it")
        return [(name, param.help), factory_cell, current_cell
                ] + stats_cells + [new_cell, change_cell]

    @staticmethod
    def _change_cell(param, field, current, new):
        """New versus Current in percent"""
        if field is not None:
            current = param.get_fields(current).get(field)
            new = param.get_fields(new).get(field)
        if not all(
                isinstance(v, (int, float)) and not isinstance(v, bool)
                for v in (current, new)):
            return ("", "Not a number")
        if not current:
            return ("", "Current value is 0")
        return ("%+0.2f%%" % ((new - current) / current * 100),
                "(New - Current) / Current")


class CalSplitValuePanel(CalValuePanel):
    """
    CalValuePanel as two tables:
      Configuration: factory / current / proposed / new value and the
        changes. New is what Apply results stores (editable: tweak it first)
      Measured: median / std dev and the proposed value derived from them
    Only plain number parameters (no fields)
    """
    (C_PARAM, C_FACTORY, C_CURRENT, C_PROPOSED, C_PROPOSED_CHANGE, C_NEW,
     C_NEW_CHANGE) = range(7)

    def __init__(self,
                 ac,
                 targets,
                 stats=True,
                 title=None,
                 display_units=None,
                 derived_label="Proposed",
                 derived_help=None,
                 parent=None):
        self.config_table = None
        # CalEntry.identity() => value to apply (stored unit)
        self.overrides = {}
        self.derived_label = derived_label
        self.derived_help = derived_help
        self.apply_rows = []
        super().__init__(ac,
                         targets,
                         stats=True,
                         title=title,
                         display_units=display_units,
                         parent=parent)
        layout = self.layout_
        table = QTableWidget(0, 0)
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionMode(QAbstractItemView.NoSelection)
        table.setWordWrap(False)
        table.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        table.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeToContents)
        table.horizontalHeader().setStretchLastSection(False)
        table.setSizeAdjustPolicy(QAbstractScrollArea.AdjustToContents)
        table.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        table.setEditTriggers(QAbstractItemView.DoubleClicked |
                              QAbstractItemView.SelectedClicked |
                              QAbstractItemView.EditKeyPressed)
        table.itemChanged.connect(self._new_edited)
        self.config_table = table
        index = layout.indexOf(self.table)
        layout.insertWidget(index, QLabel("<b>Configuration</b>"))
        layout.insertWidget(index + 1, table, 0, Qt.AlignLeft)
        layout.insertWidget(index + 2, QLabel("<b>Measured</b>"))
        self.refresh()

    def set_new_entries(self, entries):
        self.overrides = {}
        super().set_new_entries(entries)

    def apply_overrides(self, entries):
        """Copies of entries with the edited values to apply"""
        ret = []
        for e in entries:
            value = self.overrides.get(e.identity())
            if value is not None:
                derived = e.extra.get("derived", e.value)
                e = CalEntry.from_j(e.to_j())
                e.extra["derived"] = derived
                e.value = value
                e.notes = "Edited before applying (derived %s)" % (
                    cal_params.get_param(e.key).format_unit(derived))
            ret.append(e)
        return ret

    def _show(self, labels, table_rows, all_cells, suffix):
        if self.config_table is None:
            return
        self.apply_rows = []
        measured = []
        config = []
        for (key, scope, field), cells in zip(table_rows, all_cells):
            cells = list(cells) + [("", None)] * (7 - len(cells))
            name, factory, current, median, std, new, change = cells
            param = self._param(key)
            raw = self.raw.get((key, scope_tuple(scope), field)) or {}
            entry = raw.get("new_entry")
            self.apply_rows.append(entry)
            override = None if entry is None else self.overrides.get(
                entry.identity())
            proposed = new
            if entry is not None:
                proposed = (new[0], "Proposed from the measurements: %s" %
                            new[1].split(":")[0])
            if override is None:
                new_cell = (new[0], "Value Apply results stores. Edit to "
                            "change it" if entry is not None else
                            "Not measured yet")
                new_change = change
            else:
                new_cell = (param.format_table(override),
                            "%s: edited (proposed %s). Clear it to go back "
                            "to the proposed value" %
                            (param.format_unit(override), proposed[0]))
                new_change = self._change_cell(param, field,
                                               raw.get("current"), override)
            measured.append([name, median, std, proposed])
            config.append([
                name, factory, current, proposed, change, new_cell, new_change
            ])

        derived = "%s%s" % (self.derived_label, suffix)
        self._fill(self.table, [
            "Parameter", "Median" + suffix, "Std dev" + suffix, derived
        ], measured)
        self._header_help(self.table, 3)
        self._fit_height(self.table)

        table = self.config_table
        table.blockSignals(True)
        self._fill(table, [
            "Parameter", "Factory" + suffix, "Current" + suffix, derived,
            "%% Change\n(%s)" % self.derived_label.lower(), "New" + suffix,
            "% Change\n(new)"
        ], config)
        self._header_help(table, self.C_PROPOSED)
        table.horizontalHeaderItem(self.C_NEW).setToolTip(
            "Value Apply results stores. Starts at the %s value; edit it "
            "to tweak before applying" % self.derived_label.lower())
        for i, entry in enumerate(self.apply_rows):
            for col in range(table.columnCount()):
                item = table.item(i, col)
                flags = item.flags() & ~Qt.ItemIsEditable
                if col == self.C_NEW and entry is not None:
                    flags |= Qt.ItemIsEditable
                    font = QFont(item.font())
                    font.setBold(True)
                    item.setFont(font)
                item.setFlags(flags)
        table.blockSignals(False)
        self._fit_height(table)

    def _header_help(self, table, col):
        if self.derived_help:
            table.horizontalHeaderItem(col).setToolTip(self.derived_help)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.config_table is not None:
            self._fit_height(self.config_table)

    def _new_edited(self, item):
        if item.column() != self.C_NEW:
            return
        entry = self.apply_rows[item.row()]
        if entry is None:
            return
        param = self._param(entry.key)
        scale = getattr(param, "scale", 1.0)
        s = item.text().strip()
        ident = entry.identity()
        if not s:
            self.overrides.pop(ident, None)
        else:
            try:
                value = float(s) / scale
            except ValueError:
                QMessageBox.warning(self, "New value",
                                    "Can't parse '%s'" % s)
                value = None
            if value is not None and value < 0:
                QMessageBox.warning(self, "New value",
                                    "%s must be >= 0" % param.title)
                value = None
            if value is not None:
                if param.format_table(value) == param.format_table(
                        float(entry.value)):
                    self.overrides.pop(ident, None)
                else:
                    self.overrides[ident] = value
        # Rebuilding the table from its own itemChanged is unsafe
        QTimer.singleShot(0, self.refresh)


class _MapView(QLabel):
    """
    Image scaled to fit, keeping the aspect ratio. Up to max_w x max_h but
    shrinks with the window instead of forcing a horizontal scroll bar
    """
    MIN_W = 160

    def __init__(self, max_w, max_h, parent=None):
        super().__init__(parent)
        self.max_w = max_w
        self.max_h = max_h
        self.source = None
        self.setAlignment(Qt.AlignCenter)
        self.setStyleSheet("QLabel { border: 1px solid palette(mid); }")
        policy = QSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)
        self.setMinimumWidth(self.MIN_W)
        self.setMaximumSize(max_w, max_h)

    def sizeHint(self):
        return QSize(self.max_w, self.max_h)

    def minimumSizeHint(self):
        return QSize(self.MIN_W, self.heightForWidth(self.MIN_W))

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return int(width * self.max_h / self.max_w)

    def setPixmap(self, pixmap):
        self.source = None if pixmap is None or pixmap.isNull() else pixmap
        self._rescale()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._rescale()

    def _rescale(self):
        if self.source is None:
            super().setPixmap(QPixmap())
            return
        super().setPixmap(
            self.source.scaled(max(1,
                                   self.width() - 2), max(1,
                                                          self.height() - 2),
                               Qt.KeepAspectRatio, Qt.SmoothTransformation))


class CalMapPanel(QGroupBox):
    """
    Current and newly measured per pixel maps side by side
    Same API as CalValuePanel (targets: [(key, scope)], one key)
    Both maps use one gray scale (or one equalization) so they compare
    directly. Masked (ex: hot / stuck) pixels are white
    """
    MAP_W = 800
    MAP_H = 600
    # Raw display stretch percentiles (of unmasked pixels)
    LO_PCT = 0.5
    HI_PCT = 99.5
    MODE_EQUALIZED = "equalized"
    MODE_RAW = "raw"
    DEFAULT_MODE = MODE_EQUALIZED
    NONE_TEXT = "No correction"
    # Units of the map values, for the scale tooltip
    MAP_UNIT = ""
    STATS_LINES = 3

    def __init__(self, ac, targets, stats=False, title=None, parent=None):
        super().__init__(parent)
        self.ac = ac
        self.targets = []
        self.new_entries = []
        self.user = {}
        # (path, mtime) => (map, mask) about display size
        self._maps = {}
        layout = QVBoxLayout()
        if title:
            layout.addWidget(QLabel("<b>%s</b>" % title))
        row = QHBoxLayout()
        self.last_l = QLabel()
        self.last_l.setTextInteractionFlags(Qt.TextSelectableByMouse)
        row.addWidget(self.last_l)
        row.addStretch()
        row.addWidget(QLabel("Display"))
        self.mode_cb = QComboBox()
        self.mode_cb.addItem("Histogram equalized", self.MODE_EQUALIZED)
        self.mode_cb.addItem("Raw", self.MODE_RAW)
        self.mode_cb.setToolTip(
            "Histogram equalized: shows small variations. Raw: gray level "
            "proportional to the value. Both maps share the same mapping")
        self.mode_cb.setCurrentIndex(self.mode_cb.findData(self.DEFAULT_MODE))
        self.mode_cb.currentIndexChanged.connect(lambda _i: self.refresh())
        row.addWidget(self.mode_cb)
        layout.addLayout(row)
        maps = QHBoxLayout()
        self.views = {}
        for which in ("current", "new"):
            col = QVBoxLayout()
            caption = QLabel()
            image = _MapView(self.MAP_W, self.MAP_H)
            stats_l = QLabel()
            stats_l.setTextInteractionFlags(Qt.TextSelectableByMouse)
            stats_l.setWordWrap(True)
            col.addWidget(caption)
            col.addWidget(image)
            col.addWidget(stats_l)
            col.addStretch()
            maps.addLayout(col)
            self.views[which] = (caption, image, stats_l)
        maps.addStretch()
        layout.addLayout(maps)
        self.setLayout(layout)
        self.set_targets(targets)

    def set_targets(self, targets):
        self.targets = [(key, dict(scope)) for key, scope in targets]
        self.refresh()

    def set_new_entries(self, entries):
        self.new_entries = list(entries)
        self.refresh()

    def user_entries(self):
        return [e for e in self.user.values() if e is not None]

    def map_from_tables(self, tables):
        """(2D float map, 2D bool mask or None) to display"""
        raise NotImplementedError()

    def stats_lines(self, value):
        """Text lines under a map from the entry value"""
        return []

    def _entry_path(self, store, entry, factory=False):
        if entry is None:
            return None
        path = entry.extra.get("dataset_file")
        if entry.file:
            if factory and not os.path.isabs(entry.file):
                path = os.path.join(os.path.dirname(store.factory_path),
                                    entry.file)
            else:
                path = store.illumination_abspath(entry)
        return path if path and os.path.exists(path) else None

    def _load(self, path):
        """Block averaged map + mask, about display size"""
        key = (path, os.path.getmtime(path))
        ret = self._maps.get(key)
        if ret is not None:
            return ret
        from uscope.cal.analysis.illumination import IlluminationTables
        import numpy as np
        values, mask = self.map_from_tables(IlluminationTables.load(path))
        if mask is None or mask.shape != values.shape:
            mask = np.zeros(values.shape, dtype=bool)
        h, w = values.shape
        f = max(1, -(-w // self.MAP_W), -(-h // self.MAP_H))
        h, w = h // f * f, w // f * f
        values = values[:h, :w].reshape(h // f, f, w // f,
                                        f).mean(axis=(1, 3))
        mask = mask[:h, :w].reshape(h // f, f, w // f, f).any(axis=(1, 3))
        ret = (values, mask)
        if len(self._maps) >= 4:
            self._maps.clear()
        self._maps[key] = ret
        return ret

    def refresh(self):
        self.user = {}
        microscope = getattr(self.ac, "microscope", None)
        store = getattr(microscope, "cal_store", None)
        if store is None or not self.targets:
            self.last_l.setText("Calibration store not available")
            return
        key, scope = self.targets[0]
        user = store.get(key,
                         scope,
                         include_disabled=True,
                         include_factory=False)
        self.user[(key, scope_tuple(scope))] = user
        factory = store.get(key, scope, include_user=False)
        if user is not None:
            current, current_path = user, self._entry_path(store, user)
            current_what = "Current" if user.enabled else "Current (disabled)"
            self.last_l.setText(
                "<b>Last calibration:</b> %s%s" %
                (format_when(user.measured_at),
                 "" if user.enabled else " (disabled: not used)"))
        else:
            current = factory
            current_path = self._entry_path(store, factory, factory=True)
            current_what = "Current (factory)" if factory else "Current"
            self.last_l.setText(
                "<b>Last calibration:</b> never (using factory values)")
        new = None
        for e in self.new_entries:
            if e.key == key and scope_matches(e.scope, scope):
                new = e
        if new is None and self.new_entries:
            new = self.new_entries[0]
        new_path = self._entry_path(store, new)

        maps = {}
        for which, path in (("current", current_path), ("new", new_path)):
            if path:
                try:
                    maps[which] = self._load(path)
                except Exception:
                    traceback.print_exc()
        self._show(maps)

        scope_s = cal_params.scope_label(scope) if scope else ""
        for which, what, entry, none in (
            ("current", current_what, current, self.NONE_TEXT),
            ("new", "New", new, "Not measured yet"),
        ):
            caption, image, stats_l = self.views[which]
            caption.setText("<b>%s</b>" % what)
            caption.setToolTip(scope_s)
            if which not in maps:
                image.setText(none if entry is None else "Map not found")
            value = entry.value if entry is not None else None
            lines = self.stats_lines(value) if isinstance(value,
                                                          dict) else []
            # Same height either way so the layout doesn't move
            lines += [" "] * (self.STATS_LINES - len(lines))
            stats_l.setText("\n".join(lines))

    def _show(self, maps):
        import numpy as np
        mode = self.mode_cb.currentData()
        if maps:
            good = np.concatenate(
                [values[~mask] for values, mask in maps.values()])
            if good.size == 0:
                good = np.zeros(1)
            lo, hi = np.percentile(good, (self.LO_PCT, self.HI_PCT))
            if hi <= lo:
                hi = lo + 1.0
            if mode == self.MODE_EQUALIZED:
                # One CDF from both maps: same value => same gray in each
                levels = np.sort(good)
                cdf = np.linspace(0.0, 255.0, levels.size)
        unit = " %s" % self.MAP_UNIT if self.MAP_UNIT else ""
        for which, (_caption, image, _stats_l) in self.views.items():
            if which not in maps:
                image.setPixmap(QPixmap())
                image.setToolTip("")
                continue
            values, mask = maps[which]
            if mode == self.MODE_EQUALIZED:
                gray = np.interp(values, levels, cdf)
                tip = ("Histogram equalized over both maps (%0.4g to %0.4g%s)"
                       % (levels[0], levels[-1], unit))
            else:
                gray = (values - lo) / (hi - lo) * 255.0
                tip = ("Gray scale %0.4g to %0.4g%s (shared by both maps)" %
                       (lo, hi, unit))
            gray = np.clip(gray, 0, 255).astype(np.uint8)
            if mask.any():
                gray[mask] = 255
                tip += ". White: hot / stuck pixels"
            gray = np.ascontiguousarray(gray)
            h, w = gray.shape
            qim = QImage(gray.data, w, h, w, QImage.Format_Grayscale8).copy()
            image.setPixmap(QPixmap.fromImage(qim))
            image.setToolTip(tip)


class CalDarkPanel(CalMapPanel):
    """Dark frame level, hot / stuck pixels white"""
    DEFAULT_MODE = CalMapPanel.MODE_RAW
    NONE_TEXT = "No dark frame correction"
    MAP_UNIT = "DN"

    def map_from_tables(self, tables):
        dark = tables.dark
        if dark.ndim == 3:
            dark = dark.mean(axis=2)
        return dark, tables.mask

    def stats_lines(self, value):
        return [
            "Mean (DN): %0.2f" % value.get("mean", 0.0),
            "Std dev (DN): %0.2f" % value.get("std", 0.0),
            "Hot/stuck pixels: %u" % value.get("n_hot", 0),
        ]


class CalFlatPanel(CalMapPanel):
    """Relative illumination (1 / gain): what the correction flattens"""
    NONE_TEXT = "No flat field correction"
    STATS_LINES = 2

    def map_from_tables(self, tables):
        import numpy as np
        gain = tables.gain
        if gain.ndim == 3:
            gain = gain.mean(axis=2)
        return 1.0 / np.maximum(gain, 1e-6), None

    def stats_lines(self, value):
        lines = []
        if value.get("ratio_90_10") is not None:
            lines.append("Illumination 90/10 percentile ratio: %0.3f" %
                         value["ratio_90_10"])
        return lines


class CalResultPanel(QGroupBox):
    """
    Measured results and run settings of one calibration as small tables
    (Calibration.result_tables()). Shows the newest saved run until a new
    one finishes
    """
    def __init__(self, ac, name, title=None, parent=None):
        super().__init__(parent)
        self.ac = ac
        self.name = name
        self.title = title
        layout = QVBoxLayout()
        self.last_l = QLabel()
        self.last_l.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.last_l)
        # One QHBoxLayout per row of tables (see ROW_BREAK)
        self.tables_layout = QVBoxLayout()
        layout.addLayout(self.tables_layout)
        self.plot_l = QLabel()
        self.plot_l.setVisible(False)
        layout.addWidget(self.plot_l)
        self.setLayout(layout)
        self.tables = []
        self.load_last()

    def _set_plot(self, dataset_path):
        fn = get_cal(self.name).result_plot
        path = os.path.join(dataset_path, fn) if fn and dataset_path else None
        pix = QPixmap(path) if path and os.path.exists(path) else QPixmap()
        if not pix.isNull():
            self.plot_l.setPixmap(
                pix.scaledToWidth(900, Qt.SmoothTransformation))
        self.plot_l.setVisible(not pix.isNull())

    def load_last(self):
        """Newest dataset with analysis results on disk"""
        try:
            root = session_root(self.ac.microscope)
            sessions = sorted(os.listdir(root), reverse=True)
        except Exception:
            sessions = []
        for session in sessions:
            path = os.path.join(root, session, self.name)
            processed_fn = os.path.join(path, "processed.json")
            if not os.path.exists(processed_fn):
                continue
            try:
                manifest = readj(os.path.join(path, "manifest.json"))
                processed = readj(processed_fn)
            except Exception:
                continue
            when = manifest.get("finished_at") or manifest.get("started_at")
            self.set_results(processed.get("values") or {},
                             processed.get("stats") or {},
                             manifest.get("params") or {},
                             "Last run: %s" % format_when(when))
            self._set_plot(path)
            return
        self.set_results({}, {}, {}, "Last run: never")

    def set_result(self, result, params, dataset_path=None):
        self.set_results(result.values, result.stats, params,
                         "This run" + ("" if result.ok else " (FAIL)"))
        self._set_plot(dataset_path)

    def set_results(self, values, stats, params, when):
        while self.tables_layout.count():
            row = self.tables_layout.takeAt(0).layout()
            while row is not None and row.count():
                item = row.takeAt(0)
                if item.widget() is not None:
                    item.widget().deleteLater()
            if row is not None:
                row.deleteLater()
        self.tables = []
        try:
            tables = get_cal(self.name).result_tables(values, stats, params)
        except Exception:
            traceback.print_exc()
            tables = []
        text = "<b>%s</b>" % (self.title or "Results")
        text += "  " + when
        self.last_l.setText(text)
        row = None
        for table in tables + [ROW_BREAK]:
            if table is ROW_BREAK:
                if row is not None:
                    row.addStretch()
                    self.tables_layout.addLayout(row)
                row = None
                continue
            if row is None:
                row = QHBoxLayout()
            title, columns, rows, *footer = table
            row.addWidget(
                self._table(title, columns, rows,
                            footer[0] if footer else ()), 0, Qt.AlignTop)

    def _table(self, title, columns, rows, footer=()):
        box = QWidget()
        layout = QVBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(QLabel(title))
        table = QTableWidget(len(rows), len(columns) + 1)
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionMode(QAbstractItemView.NoSelection)
        table.setWordWrap(False)
        table.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        table.setHorizontalHeaderLabels(["Parameter"] + list(columns))
        table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeToContents)
        for i, (label, cells, tip) in enumerate(rows):
            item = QTableWidgetItem(label)
            item.setToolTip(tip or label)
            table.setItem(i, 0, item)
            for col, text in enumerate(cells, 1):
                item = QTableWidgetItem(text)
                item.setToolTip(tip or text)
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                table.setItem(i, col, item)
        table.resizeColumnsToContents()
        table.resizeRowsToContents()
        frame = 2 * table.frameWidth()
        table.setFixedHeight(table.horizontalHeader().sizeHint().height() +
                             sum(table.rowHeight(i)
                                 for i in range(len(rows))) + frame)
        table.setFixedWidth(table.horizontalHeader().length() + frame)
        layout.addWidget(table)
        for text, tip in footer:
            label = QLabel(text)
            label.setToolTip(tip or text)
            label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            layout.addWidget(label)
        box.setLayout(layout)
        self.tables.append(table)
        return box


class CalTargetPanel(QGroupBox):
    """
    Calibration slide selection and the stage position of each of its
    features. Saved to the calibration store as soon as it changes
    """
    COL_POINT = 0
    COL_SET = len(cal_target.AXES) + 1
    COL_GO = COL_SET + 1

    def __init__(self, ac, parent=None):
        super().__init__("Calibration target positions", parent)
        self.ac = ac
        self.points = ()
        self.set_pbs = []
        self.running = False
        layout = QVBoxLayout()

        row = QHBoxLayout()
        row.addWidget(QLabel("Calibration target"))
        self.target_cb = QComboBox()
        self.target_cb.setToolTip(
            "Calibration slide on the stage (not the tracking Target "
            "above). Saved per unit")
        for t in cal_target.TARGETS.values():
            self.target_cb.addItem(t.title, t.name)
        self.target_cb.addItem("None", None)
        self.target_cb.activated.connect(self._target_selected)
        row.addWidget(self.target_cb)
        self.description_l = QLabel()
        row.addWidget(self.description_l)
        row.addStretch()
        layout.addLayout(row)

        self.table = QTableWidget(0, self.COL_GO + 1)
        self.table.setHorizontalHeaderLabels(
            ["Feature"] + ["%s (mm)" % a.upper()
                           for a in cal_target.AXES] + ["", ""])
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionMode(QAbstractItemView.NoSelection)
        self.table.setWordWrap(False)
        self.table.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeToContents)
        self.table.itemChanged.connect(self._item_changed)
        layout.addWidget(self.table, 0, Qt.AlignLeft)

        row = QHBoxLayout()
        self.extrapolate_pb = QPushButton("Extrapolate from fiducials")
        self.extrapolate_pb.clicked.connect(self._extrapolate)
        row.addWidget(self.extrapolate_pb)
        row.addStretch()
        layout.addLayout(row)
        self.setLayout(layout)
        self.refresh()

    def _store(self):
        return getattr(getattr(self.ac, "microscope", None), "cal_store",
                       None)

    def refresh(self):
        store = self._store()
        self.setEnabled(store is not None)
        if store is None:
            return
        name = cal_target.selected(store)
        self.target_cb.setCurrentIndex(max(self.target_cb.findData(name), 0))
        target = cal_target.get_target(name)
        self.description_l.setText(target.description if target else "")
        points = target.points if target else ()
        positions = cal_target.positions(store, name)

        table = self.table
        table.blockSignals(True)
        if points != self.points:
            self._build_rows(points)
        for i, (point, _label) in enumerate(self.points):
            pos = positions.get(point) or {}
            for col, axis in enumerate(cal_target.AXES, 1):
                v = pos.get(axis)
                table.item(i, col).setText("" if v is None else "%0.4f" % v)
        table.blockSignals(False)
        table.setVisible(bool(self.points))
        anchors = target.anchors if target else ()
        self.extrapolate_pb.setVisible(len(anchors) == 2)
        if anchors:
            self.extrapolate_pb.setToolTip(
                "Fill in the other features from %s and %s: XY along the "
                "line through them at the %s layout distances, Z linear "
                "along that line" % (target.label(anchors[0]),
                                     target.label(anchors[1]), target.title))
        table.resizeColumnsToContents()
        table.resizeRowsToContents()
        frame = 2 * table.frameWidth()
        table.setFixedHeight(table.horizontalHeader().sizeHint().height() +
                             sum(table.rowHeight(i)
                                 for i in range(table.rowCount())) + frame)
        table.setFixedWidth(table.horizontalHeader().length() + frame)

    def _build_rows(self, points):
        self.points = points
        table = self.table
        table.setRowCount(len(points))
        self.set_pbs = []
        for i, (point, label) in enumerate(points):
            item = QTableWidgetItem(label)
            item.setFlags(item.flags() & ~Qt.ItemIsEditable)
            table.setItem(i, self.COL_POINT, item)
            for col in range(1, len(cal_target.AXES) + 1):
                item = QTableWidgetItem()
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                item.setToolTip("Edit to type a position. Blank: not set")
                table.setItem(i, col, item)
            pb = QPushButton("Set to current")
            pb.setToolTip("Record the current stage position for %s" % label)
            pb.clicked.connect(
                lambda _checked, point=point: self._set_current(point))
            pb.setEnabled(not self.running)
            table.setCellWidget(i, self.COL_SET, pb)
            self.set_pbs.append(pb)
            pb = QPushButton("Go to")
            pb.setToolTip("Move the stage to %s (the axes that are set)" %
                          label)
            pb.clicked.connect(
                lambda _checked, point=point: self._go_to(point))
            pb.setEnabled(not self.running)
            table.setCellWidget(i, self.COL_GO, pb)
            self.set_pbs.append(pb)

    def set_running(self, running):
        """Don't record positions while a calibration moves the stage"""
        self.running = running
        self.target_cb.setEnabled(not running)
        self.extrapolate_pb.setEnabled(not running)
        for pb in self.set_pbs:
            pb.setEnabled(not running)

    def _extrapolate(self):
        store = self._store()
        name = self.target_cb.currentData()
        target = cal_target.get_target(name)
        positions = cal_target.positions(store, name)
        try:
            new = cal_target.extrapolate(name, positions)
        except ValueError as e:
            QMessageBox.warning(self, "Extrapolate from fiducials", str(e))
            return
        # Replace whole points: an axis not extrapolated (Z) is cleared
        for point, pos in new.items():
            for axis in cal_target.AXES:
                pos.setdefault(axis, None)
        try:
            cal_target.set_positions(store, name, new)
        except Exception as e:
            traceback.print_exc()
            QMessageBox.warning(self, "Extrapolate from fiducials",
                                "Save failed: %s" % e)
        self.refresh()
        self.ac.log("Calibration target: extrapolated %s from %s" %
                    (", ".join(target.label(p) for p in new), ", ".join(
                        target.label(p) for p in target.anchors)))

    def _target_selected(self, _index=None):
        try:
            cal_target.set_selected(self._store(),
                                    self.target_cb.currentData())
        except Exception as e:
            traceback.print_exc()
            QMessageBox.warning(self, "Calibration target", str(e))
        self.refresh()

    def _save_position(self, point, pos):
        try:
            cal_target.set_position(self._store(),
                                    self.target_cb.currentData(), point, pos)
        except Exception as e:
            traceback.print_exc()
            QMessageBox.warning(self, "Calibration target",
                                "Save failed: %s" % e)
        self.refresh()

    def _set_current(self, point):
        pos = self.ac.motion_thread.get_pos_cache()
        if not pos:
            QMessageBox.warning(self, "Calibration target",
                                "Stage position not known yet")
            return
        self._save_position(
            point, {a: pos[a]
                    for a in cal_target.AXES if pos.get(a) is not None})

    def _go_to(self, point):
        name = self.target_cb.currentData()
        pos = cal_target.positions(self._store(), name).get(point) or {}
        pos = {a: v for a, v in pos.items() if v is not None}
        label = cal_target.get_target(name).label(point)
        if not pos:
            QMessageBox.warning(self, "Calibration target",
                                "%s: no position set" % label)
            return
        try:
            self.ac.motion.check_valid_position(pos)
        except Exception as e:
            QMessageBox.warning(self, "Calibration target",
                                "Can't move to %s: %s" % (label, e))
            return
        self.ac.log("Calibration target: moving to %s" % label)
        self.ac.motion_thread.move_absolute(pos)

    def _item_changed(self, item):
        col = item.column()
        if not 1 <= col <= len(cal_target.AXES):
            return
        point = self.points[item.row()][0]
        axis = cal_target.AXES[col - 1]
        s = item.text().strip()
        try:
            v = float(s) if s else None
        except ValueError:
            QMessageBox.warning(self, "Calibration target",
                                "%s: can't parse '%s'" % (axis.upper(), s))
            self.refresh()
            return
        self._save_position(point, {axis: v})


# Store key => panel showing it as images instead of a table
MAP_PANELS = {
    "imager.dark": CalDarkPanel,
    "imager.illumination": CalFlatPanel,
}


class CalRunWidget(QWidget):
    """
    Collect / analyze / apply page for one calibration
    The owning CalibrateTab allows one run at a time across all pages
    """
    TAB_TABLES, TAB_LOG = range(2)

    def __init__(self, ac, name, tab, parent=None):
        super().__init__(parent)
        self.ac = ac
        self.name = name
        self.tab = tab
        self.plugin = None
        self.host = QtScriptHost(parent=self)
        self.host.log_sig.connect(self._log)
        self.host.progress_sig.connect(self._on_progress)
        self.host.prompt_sig.connect(self._on_prompt)
        self.host.done_sig.connect(self._done)
        self.host.show_image_sig.connect(self._show_image)
        cal = get_cal(name)
        layout = QVBoxLayout()

        header = QHBoxLayout()
        self.back_pb = QPushButton("← Back")
        self.back_pb.setToolTip("Return to the list of calibrations")
        self.back_pb.clicked.connect(self.tab.show_menu)
        header.addWidget(self.back_pb)
        title_l = QLabel(cal.title)
        font = title_l.font()
        font.setBold(True)
        font.setPointSize(font.pointSize() + 2)
        title_l.setFont(font)
        header.addWidget(title_l)
        header.addStretch()
        layout.addLayout(header)

        description_l = QLabel(cal.description)
        description_l.setWordWrap(True)
        layout.addWidget(description_l)

        also = [get_cal(n).title for n in cal_run_names(name)[1:]]
        if also:
            also_l = QLabel("Also runs: %s (required)" % ", ".join(also))
            also_l.setWordWrap(True)
            layout.addWidget(also_l)

        first = cal_run_first_titles(name)
        if first:
            first_l = QLabel(
                "<b>Run first:</b> %s. Use it to set up and verify the "
                "target before collecting data here." % ", ".join(first))
            first_l.setWordWrap(True)
            layout.addWidget(first_l)

        row = QHBoxLayout()
        self.quality_cb = QComboBox()
        self.quality_cb.addItems([Quality.QUICK, Quality.FULL])
        self.quality_cb.setCurrentText(Quality.QUICK)
        # Setup steps are run repeatedly while adjusting: always quick
        if not cal.evaluate_only:
            row.addWidget(QLabel("Quality"))
            row.addWidget(self.quality_cb)
        self.option_cbs = {}
        offer_tuning = cal.evaluate_only or cal.evaluate_and_tune
        if offer_tuning and cal.options:
            row.addWidget(QLabel("Tune:"))
        for opt in cal.options:
            if opt.kind == "text":
                row.addWidget(QLabel(opt.label))
                cb = QLineEdit(opt.default)
                cb.setMinimumWidth(200)
                cb.setPlaceholderText("optional")
            else:
                cb = QCheckBox(opt.label)
                cb.setChecked(opt.default)
            cb.setToolTip(opt.tooltip)
            self.option_cbs[opt.key] = cb
            row.addWidget(cb)
        self.track_cb = None
        if cal.needs_fiducial:
            row.addWidget(QLabel("Target"))
            self.track_cb = QComboBox()
            self.track_cb.setToolTip(
                "Fiducial dot: white dot on a black background (default). "
                "Stage features: track the texture in view (stage surface, "
                "sample) when no fiducial is available or to check against "
                "the raw stage. Shared by all fiducial calibrations")
            for mode in track.MODES:
                self.track_cb.addItem(track.LABELS[mode], mode)
            self.track_cb.currentIndexChanged.connect(
                lambda _i: self.tab.set_track_mode(self.track_mode()))
            row.addWidget(self.track_cb)
        self.sites_cb = None
        if cal.multi_site:
            self.sites_cb = QCheckBox()
            self.sites_cb.setChecked(cal.sites_default)
            self.sites_cb.setToolTip(
                "Measure at each calibration target fiducial (positions "
                "from Fiducial check), moving the stage there first. %s" %
                ("Imager scale combines the sites" if name == "scale" else
                 "The worst site per axis is reported / applied"))
            row.addWidget(self.sites_cb)
        self.objective_cb = None
        if cal.select_objective:
            row.addWidget(QLabel("Objective"))
            self.objective_cb = QComboBox()
            self.objective_cb.setToolTip(
                "Active objective (same as the Main tab)")
            self.objective_cb.currentIndexChanged.connect(
                lambda _i: self._objective_cb_changed())
            row.addWidget(self.objective_cb)
        self.target_cb = None
        if cal.objective_target:
            row.addWidget(QLabel("Applies to"))
            self.target_cb = QComboBox()
            self.target_cb.setToolTip(
                "Global: the 1x scale all objectives are derived from. An "
                "objective: calibrate only that objective (selected and "
                "installed when the run starts)")
            self.target_cb.addItem("Global (all objectives)", None)
            self.target_cb.currentIndexChanged.connect(
                lambda _i: self._target_changed())
            row.addWidget(self.target_cb)
        row.addStretch()
        layout.addLayout(row)
        self.quality_cb.currentIndexChanged.connect(
            lambda _i: self.refresh_inputs())

        # Tables tab: inputs, values, results
        tables_w = QWidget()
        tables_layout = QVBoxLayout()
        tables_layout.setContentsMargins(0, 0, 0, 0)
        tables_w.setLayout(tables_layout)

        self.inputs_table = None
        if type(cal).input_rows is not Calibration.input_rows:
            gb = QGroupBox("Values used for this measurement")
            gb_layout = QVBoxLayout()
            self.inputs_table = QTableWidget(0, 2)
            self.inputs_table.setHorizontalHeaderLabels(["Parameter", "Value"])
            self.inputs_table.verticalHeader().setVisible(False)
            self.inputs_table.setEditTriggers(
                QAbstractItemView.NoEditTriggers)
            self.inputs_table.setSelectionMode(QAbstractItemView.NoSelection)
            self.inputs_table.setWordWrap(False)
            self.inputs_table.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            self.inputs_table.setHorizontalScrollBarPolicy(
                Qt.ScrollBarAlwaysOff)
            self.inputs_table.horizontalHeader().setSectionResizeMode(
                QHeaderView.ResizeToContents)
            gb_layout.addWidget(self.inputs_table, 0, Qt.AlignLeft)
            gb.setLayout(gb_layout)
            tables_layout.addWidget(gb)

        # calibration name => CalValuePanel. This one first, then required
        # calibrations run along with it
        self.value_panels = {}
        for n in cal_run_names(name):
            other = get_cal(n)
            if not other.cal_keys:
                continue
            panel_cls = CalValuePanel
            if len(other.cal_keys) == 1:
                panel_cls = MAP_PANELS.get(other.cal_keys[0], CalValuePanel)
            kwargs = {}
            if other.display_units:
                kwargs["display_units"] = other.display_units
            if other.split_values:
                panel_cls = CalSplitValuePanel
                kwargs["derived_label"] = other.derived_label
                kwargs["derived_help"] = other.derived_help
            panel = panel_cls(
                ac,
                self._panel_targets(n),
                stats=other.cal_stats,
                title=None if n == name else "%s (also run)" % other.title,
                **kwargs)
            # Last calibration first, then results, then inputs
            tables_layout.insertWidget(len(self.value_panels), panel)
            self.value_panels[n] = panel
        self.value_panel = self.value_panels.get(name)
        # calibration name => CalResultPanel, same order
        self.result_panels = {}
        for n in cal_run_names(name):
            other = get_cal(n)
            if type(other).result_tables is Calibration.result_tables:
                continue
            panel = CalResultPanel(
                ac,
                n,
                title="Results" if n == name else "%s results (also run)" %
                other.title)
            tables_layout.insertWidget(
                len(self.value_panels) + len(self.result_panels), panel)
            self.result_panels[n] = panel
        self.target_panel = None
        if cal.select_target:
            # First: the target is set up before anything is measured
            self.target_panel = CalTargetPanel(ac)
            tables_layout.insertWidget(0, self.target_panel)
        tables_layout.addStretch()

        btns = QHBoxLayout()
        # Last run has results to store that haven't been applied
        self.unapplied = False
        self.apply_pb = None
        self.reset_pb = None
        self.enabled_cb = None
        self.report_pb = QPushButton("Open report")
        self.report_pb.clicked.connect(self._open_report)
        if offer_tuning:
            evaluate_pb = QPushButton("Evaluate")
            evaluate_pb.setToolTip("Check the current setup without changing it")
            evaluate_pb.clicked.connect(lambda: self._run(tune=False))
            tune_pb = QPushButton("Evaluate + tune")
            tune_pb.setToolTip("Apply the selected tuning steps, then check")
            tune_pb.clicked.connect(lambda: self._run(tune=True))
            self.run_pbs = [evaluate_pb, tune_pb]
        else:
            run_pb = QPushButton("Collect + analyze")
            run_pb.clicked.connect(lambda: self._run())
            self.run_pbs = [run_pb]
        widgets = list(self.run_pbs)
        if not cal.evaluate_only:
            self.apply_pb = QPushButton("Apply results")
            self.apply_pb.clicked.connect(self._apply)
            widgets.append(self.apply_pb)
        widgets.append(self.report_pb)
        if not cal.evaluate_only:
            if cal.cal_keys:
                self.reset_pb = QPushButton("Factory reset")
                self.reset_pb.setToolTip(
                    "Remove this unit's calibration and go back to the "
                    "factory value")
                self.reset_pb.clicked.connect(self._factory_reset)
                widgets.append(self.reset_pb)
            if cal.can_disable:
                self.enabled_cb = QCheckBox("Enabled")
                self.enabled_cb.clicked.connect(self._enabled_clicked)
                widgets.append(self.enabled_cb)
        for w in widgets:
            btns.addWidget(w)
        btns.addStretch()
        layout.addLayout(btns)

        self.progress = QProgressBar()
        layout.addWidget(self.progress)
        self.status = QLabel("Idle")
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        layout.addWidget(self.status)

        log_w = QWidget()
        log_layout = QVBoxLayout()
        log_layout.setContentsMargins(0, 0, 0, 0)
        self.log_te = QTextEdit()
        self.log_te.setReadOnly(True)
        # Analyses log aligned tables
        font = QFont("monospace")
        font.setStyleHint(QFont.TypeWriter)
        self.log_te.setFont(font)
        log_layout.addWidget(self.log_te, 1)
        self.image_l = QLabel()
        self.image_l.setAlignment(Qt.AlignCenter)
        self.image_l.setVisible(False)
        log_layout.addWidget(self.image_l)
        log_w.setLayout(log_layout)

        self.tabs = QTabWidget()
        self.tabs.addTab(tables_w, "Calibration")
        self.tabs.addTab(log_w, "Log")
        layout.addWidget(self.tabs, 1)
        self.setLayout(layout)
        self.update_buttons()

    def names(self):
        return cal_run_names(self.name)

    def options(self, tune=True):
        ret = {}
        for k, cb in self.option_cbs.items():
            if isinstance(cb, QLineEdit):
                ret[k] = cb.text().strip()
            else:
                ret[k] = tune and cb.isChecked()
        if self.target_cb is not None:
            ret["objective"] = self.target_objective()
        if self.sites_cb is not None:
            ret[cal_sites.OPTION] = (self.sites_cb.isVisibleTo(self)
                                     and self.sites_cb.isChecked())
        ret = {self.name: ret}
        # Required calibrations run along with this one track the same target
        if self.track_cb is not None:
            for n in self.names():
                if get_cal(n).needs_fiducial:
                    ret.setdefault(n, {})[track.OPTION] = self.track_mode()
        return ret

    def track_mode(self):
        if self.track_cb is None:
            return track.FIDUCIAL
        return self.track_cb.currentData()

    def set_track_mode(self, mode):
        if self.track_cb is None:
            return
        self.track_cb.blockSignals(True)
        self.track_cb.setCurrentIndex(max(self.track_cb.findData(mode), 0))
        self.track_cb.blockSignals(False)
        self.refresh_sites()

    def refresh_sites(self):
        """Only with the fiducial dot tracked and a target that has dots"""
        if self.sites_cb is None:
            return
        store = getattr(self.ac.microscope, "cal_store", None)
        label = cal_sites.label(store) if store is not None else None
        self.sites_cb.setVisible(label is not None
                                 and self.track_mode() == track.FIDUCIAL)
        if label is not None:
            self.sites_cb.setText(label)

    def target_objective(self):
        """Objective selected in Applies to, None => global"""
        if self.target_cb is None:
            return None
        return self.target_cb.currentData()

    def refresh_targets(self):
        """Objective list may have changed (lineup edited)"""
        if self.target_cb is None:
            return
        current = self.target_objective()
        try:
            names = self.ac.microscope.objective_state.names()
        except Exception:
            names = []
        self.target_cb.blockSignals(True)
        while self.target_cb.count() > 1:
            self.target_cb.removeItem(1)
        for name in names:
            self.target_cb.addItem(name, name)
        index = self.target_cb.findData(current) if current else 0
        self.target_cb.setCurrentIndex(max(index, 0))
        self.target_cb.blockSignals(False)
        self._target_changed()

    def _current_scope(self):
        """What calibration values are used for right now"""
        microscope = self.ac.microscope
        ret = {}
        try:
            ret["objective"] = microscope.objective_state.name()
            ret["objectives"] = microscope.objective_state.names()
        except Exception:
            pass
        try:
            ret["wh"] = list(microscope.usc.imager.raw_wh())
        except Exception:
            pass
        try:
            ret["pixel_format"] = microscope.usc.imager.active_format()
        except Exception:
            pass
        return ret

    def _panel_targets(self, name=None):
        name = name or self.name
        # Applies to only selects for this calibration (required: global)
        objective = self.target_objective() if name == self.name else None
        return get_cal(name).cal_key_scopes(self._current_scope(), objective)

    def refresh_panel(self):
        """Active objective / resolution / store may have changed"""
        for name, panel in self.value_panels.items():
            panel.set_targets(self._panel_targets(name))
        if self.target_panel is not None:
            self.target_panel.refresh()
        self.refresh_sites()
        self.refresh_objective()
        self.refresh_inputs()
        self.refresh_enabled()

    def refresh_objective(self):
        if self.objective_cb is None:
            return
        try:
            state = self.ac.microscope.objective_state
            names = state.names()
            current = state.name()
        except Exception:
            return
        self.objective_cb.blockSignals(True)
        if [self.objective_cb.itemText(i)
                for i in range(self.objective_cb.count())] != names:
            self.objective_cb.clear()
            self.objective_cb.addItems(names)
        self.objective_cb.setCurrentText(current or "")
        self.objective_cb.blockSignals(False)

    def _objective_cb_changed(self):
        name = self.objective_cb.currentText()
        state = self.ac.microscope.objective_state
        if name and name != state.name():
            state.select(name)

    def refresh_inputs(self):
        if self.inputs_table is None:
            return
        options = self.options().get(self.name, {})
        try:
            rows = get_cal(self.name).input_rows(
                self.ac.microscope, options, self.quality_cb.currentText())
        except Exception as e:
            traceback.print_exc()
            rows = [("Error", str(e), None)]
        table = self.inputs_table
        table.setRowCount(len(rows))
        for i, (label, value, tip) in enumerate(rows):
            item = QTableWidgetItem(label)
            item.setToolTip(tip or label)
            table.setItem(i, 0, item)
            item = QTableWidgetItem(value)
            item.setToolTip(tip or value)
            item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            table.setItem(i, 1, item)
        table.resizeColumnsToContents()
        table.resizeRowsToContents()
        frame = 2 * table.frameWidth()
        table.setFixedHeight(table.horizontalHeader().sizeHint().height() +
                             sum(table.rowHeight(i)
                                 for i in range(len(rows))) + frame)
        table.setFixedWidth(table.horizontalHeader().length() + frame)

    def _set_new_entries(self):
        """Each table shows the results of its own calibration"""
        session = self.plugin.cal_session if self.plugin else None
        for name, panel in self.value_panels.items():
            result = session.results.get(name) if session else None
            # Nothing to apply from a failed run
            panel.set_new_entries(
                result.entries if result and result.applicable() else [])

    def last_run(self):
        """mtime of the newest dataset for this calibration, None if never"""
        try:
            root = session_root(self.ac.microscope)
            sessions = os.listdir(root)
        except Exception:
            return None
        ret = None
        for session in sessions:
            # All resolutions: in a directory per resolution
            for fn in [os.path.join(root, session, self.name, "manifest.json")
                       ] + glob.glob(
                           os.path.join(root, glob.escape(session), "*",
                                        self.name, "manifest.json")):
                if os.path.exists(fn):
                    ret = max(ret or 0, os.path.getmtime(fn))
        return ret

    def calibration_status(self):
        """
        (text, ok) for the Calibrate menu
        Calibrations writing values: when the per-unit values in use were
        measured. Others (checks / measurements): when last run
        ok: True / False (green / orange), None (neutral), DISABLED (gray)
        """
        if get_cal(self.name).can_disable:
            have, enabled = self._enabled_state()
            if have and not enabled:
                return "Disabled", DISABLED
        if not get_cal(self.name).cal_keys:
            when = self.last_run()
            if when is None:
                return "Never run", None
            return "Last run %s" % datetime.datetime.fromtimestamp(
                when).strftime("%Y-%m-%d %H:%M"), None
        store = self.ac.microscope.cal_store
        targets = self._panel_targets()
        entries = [
            store.get(key, scope, include_factory=False)
            for key, scope in targets
        ]
        dates = [e.measured_at for e in entries if e is not None]
        if not dates:
            return "Never calibrated", False
        text = format_when(max(dates))
        if len(dates) < len(targets):
            return "%s (%u of %u)" % (text, len(dates), len(targets)), False
        return text, True

    def _target_changed(self):
        self.refresh_panel()

    def running(self):
        return self.tab.running_page is self

    def update_buttons(self):
        other = self.tab.running_page
        mine = other is self
        self.back_pb.setEnabled(not mine)
        for cb in self.option_cbs.values():
            cb.setEnabled(not mine)
        if self.sites_cb is not None:
            self.sites_cb.setEnabled(not mine)
        if self.target_cb is not None:
            self.target_cb.setEnabled(not mine)
        if self.objective_cb is not None:
            self.objective_cb.setEnabled(other is None)
        if self.track_cb is not None:
            # Shared: don't change it under a running calibration
            self.track_cb.setEnabled(other is None)
        if self.target_panel is not None:
            self.target_panel.set_running(other is not None)
        for pb in self.run_pbs:
            pb.setEnabled(other is None)
        if other is not None and not mine:
            self.status.setText("%s is running" % get_cal(other.name).title)
        elif other is None and self.status.text().endswith(" is running"):
            self.status.setText("Idle")
        have_results = (not mine and self.plugin is not None
                        and self.plugin.cal_session is not None)
        if self.apply_pb is not None:
            can_apply = have_results and any(
                r.applicable()
                for r in self.plugin.cal_session.results.values())
            self.apply_pb.setEnabled(can_apply)
            pending = can_apply and self.unapplied
            self.apply_pb.setStyleSheet(
                "QPushButton { background-color: #c00000; color: white; "
                "font-weight: bold; }" if pending else "")
            if pending:
                tip = "Results not applied yet: the configuration is unchanged"
            elif have_results and not can_apply:
                tip = "Nothing to apply: the run failed or found nothing"
            else:
                tip = ""
            self.apply_pb.setToolTip(tip)
        if self.reset_pb is not None:
            self.reset_pb.setEnabled(not mine)
        self.refresh_enabled()
        self.report_pb.setEnabled(have_results)

    def _run(self, tune=True):
        if self.tab.running_page is not None:
            return
        if self.ac.scan_runner.is_running() or not self.ac.is_idle():
            self.status.setText(
                "Not started: wait for the microscope to be idle")
            self.ac.log("Calibration not started: microscope is busy")
            return
        quality = self.quality_cb.currentText()
        self.plugin = CalibrationRunPlugin(self.ac,
                                           self.names(),
                                           quality=quality,
                                           host=self.host,
                                           options=self.options(tune=tune),
                                           xy_sleep=self.tab.prepare.
                                           xy_sleep())
        self.progress.setValue(0)
        self.unapplied = False
        for panel in self.value_panels.values():
            panel.set_new_entries([])
        self.status.setText("Running… (use the main Stop button to stop)")
        self.tabs.setCurrentIndex(self.TAB_LOG)
        self.tab.set_running(self)
        self.plugin.reset()
        self.plugin.start()

    def _log(self, s):
        self.log_te.append(s)

    def _on_progress(self, frac, text):
        self.progress.setValue(int(frac * 100))
        self.status.setText(text)

    def _on_prompt(self, title, text, buttons, box_ev):
        exec_prompt(self, title, text, buttons, box_ev)

    def _show_image(self, im, title):
        im = im.convert("RGB")
        qim = QImage(im.tobytes(), im.width, im.height, 3 * im.width,
                     QImage.Format_RGB888)
        pix = QPixmap.fromImage(qim.copy()).scaled(360, 360,
                                                  Qt.KeepAspectRatio,
                                                  Qt.SmoothTransformation)
        self.image_l.setPixmap(pix)
        self.image_l.setToolTip(title)
        self.image_l.setVisible(True)

    def _done(self, _plugin=None):
        ok = self.plugin and self.plugin.succeeded()
        self.status.setText("Finished" if ok else "Stopped / failed")
        if self.plugin and self.plugin.cal_session:
            for name, result in self.plugin.cal_session.results.items():
                self._log("%s: %s" %
                          (name, "PASS" if result.ok else "FAIL") +
                          (("  " + result.message) if result.message else ""))
            self._set_new_entries()
            session = self.plugin.cal_session
            self.unapplied = any(r.applicable()
                                 for r in session.results.values())
            # The worker can finish successfully even when analysis rejects
            # the measurements. Only passing entries can populate New.
            if ok:
                failures = [
                    "%s failed. %s" % (get_cal(name).title,
                                       result.message or "See Log for details.")
                    for name, result in session.results.items() if not result.ok
                ]
                if failures:
                    if self.apply_pb is not None:
                        failures.append("Only passing results can be applied."
                                        if self.unapplied else "Nothing to apply.")
                    self.status.setText("\n".join(failures))
                elif self.unapplied and self.apply_pb is not None:
                    warnings = [r.extra["warning"] for r in session.results.values()
                                if r.extra.get("warning")]
                    self.status.setText("\n".join(warnings + [
                        "Review the new values and click Apply results to save them."
                    ]))
                self.tabs.setCurrentIndex(self.TAB_LOG if failures and
                                          not self.unapplied else self.TAB_TABLES)
            for name, panel in self.result_panels.items():
                result = session.results.get(name)
                ds = session.datasets.get(name)
                if result is not None:
                    panel.set_result(result,
                                     (ds.manifest.get("params") or {})
                                     if ds else {},
                                     dataset_path=ds.path if ds else None)
        self.tab.set_running(None)

    def _apply(self):
        if not self.plugin or not self.plugin.cal_session:
            return
        store = self.ac.microscope.cal_store
        applied = []
        for name, result in self.plugin.cal_session.results.items():
            if not result.applicable():
                if result.entries:
                    self._log("Not applying %s: it failed" %
                              (get_cal(name).title, ))
                continue
            panel = self.value_panels.get(name)
            if hasattr(panel, "apply_overrides"):
                result.entries = panel.apply_overrides(result.entries)
                for e in result.entries:
                    if "derived" in e.extra:
                        self._log("%s (%s): applying edited %s" %
                                  (cal_params.get_param(e.key).title,
                                   cal_params.scope_label(e.scope),
                                   cal_params.get_param(
                                       e.key).format_unit(e.value)))
            try:
                self.plugin.cal_session.apply_one(name, store=store)
                applied.append(name)
            except Exception as e:
                traceback.print_exc()
                self._log("Apply %s failed: %s" % (get_cal(name).title, e))
        self._log("Applied: %s" % (", ".join(applied) or "(none)"))
        if applied:
            self.unapplied = False
            self.status.setText("Applied " + ", ".join(
                get_cal(name).title for name in applied))
        self._store_changed()
        self.update_buttons()

    def _enabled_state(self):
        """
        (have a calibration, all of them enabled) for the entries that apply
        now, user or factory
        """
        store = getattr(self.ac.microscope, "cal_store", None)
        if store is None:
            return False, False
        stored = [(key, scope) for key, scope in self._panel_targets()
                  if store.get(key, scope, include_disabled=True) is not None]
        return bool(stored), all(
            store.get(key, scope) is not None for key, scope in stored)

    def refresh_enabled(self):
        if self.enabled_cb is None:
            return
        have, enabled = self._enabled_state()
        self.enabled_cb.setChecked(have and enabled)
        self.enabled_cb.setEnabled(have and not self.running())
        if have:
            tip = ("Unchecked: keep the calibration but don't correct "
                   "images with it")
        else:
            tip = ("No calibration for the active objective and camera "
                   "settings")
        self.enabled_cb.setToolTip(tip)

    def _enabled_clicked(self, checked):
        store = self.ac.microscope.cal_store
        changed = []
        for key, scope in self._panel_targets():
            if checked:
                entry = store.get(key, scope, include_disabled=True)
                if entry is not None and not entry.enabled:
                    store.set_enabled(entry.key,
                                      entry.scope,
                                      True,
                                      save=False,
                                      notify=False)
                    changed.append(entry)
                continue
            # Less specific entries (ex: factory) would take over
            entry = store.get(key, scope)
            while entry is not None and store.set_enabled(
                    entry.key, entry.scope, False, save=False, notify=False):
                changed.append(entry)
                entry = store.get(key, scope)
        if changed:
            store.save()
            store.notify(sorted({e.key for e in changed}))
        self._log("%s: %s" % ("Enabled" if checked else "Disabled", ", ".join(
            "%s (%s)" % (cal_params.get_param(e.key).title,
                         cal_params.scope_label(e.scope))
            for e in changed) or "no change"))
        self._store_changed()

    def _factory_reset(self):
        store = self.ac.microscope.cal_store
        self.refresh_panel()
        entries = self.value_panel.user_entries()
        if not entries:
            QMessageBox.information(self, "Factory reset",
                                    "Already at factory calibration.")
            return
        ans = QMessageBox.question(
            self, "Factory reset",
            "Remove this unit's %s calibration?\n\n%s\n\nFactory values "
            "(else microscope.j5 nominals) will be used instead." %
            (get_cal(self.name).title, "\n".join(
                "%s (%s)" % (cal_params.get_param(e.key).title,
                             cal_params.scope_label(e.scope))
                for e in entries)), QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No)
        if ans != QMessageBox.Yes:
            return
        removed = []
        for entry in entries:
            if store.delete(entry.key, entry.scope):
                removed.append(
                    "%s (%s)" % (cal_params.get_param(entry.key).title,
                                 cal_params.scope_label(entry.scope)))
        self._log("Factory reset: %s" %
                  (", ".join(removed) or "already at factory calibration"))
        self._store_changed()

    def _store_changed(self):
        # Other views (ex: Settings => Calibration) subscribe to the store
        self.refresh_panel()

    def _open_report(self):
        if not self.plugin or not self.plugin.cal_session:
            return
        fn = os.path.join(self.plugin.cal_session.path, "report.pdf")
        if os.path.exists(fn):
            os.system("xdg-open %s &" % fn)
        else:
            QMessageBox.information(self, "Report", "No PDF yet.")


class CalPrepareWidget(QWidget):
    """
    Setup before calibrating: factory reset, calibration mode and the
    imaging settings calibrations depend on
    """
    # Setup, not a calibration: kept by Reset to factory calibration
    KEEP_KEYS = (cal_target.KEY, )
    XY_SLEEP_DEFAULT = 1.0

    def __init__(self, ac, tab, parent=None):
        super().__init__(parent)
        self.ac = ac
        self.tab = tab
        self.cal_mode = False
        # Camera ROI state to restore when leaving calibration mode
        self.roi_was = None
        self.resolution_selectable = False
        layout = QVBoxLayout()

        header = QHBoxLayout()
        self.back_pb = QPushButton("← Back")
        self.back_pb.setToolTip("Return to the list of calibrations")
        self.back_pb.clicked.connect(self.tab.show_menu)
        header.addWidget(self.back_pb)
        title_l = QLabel("Prepare")
        font = title_l.font()
        font.setBold(True)
        font.setPointSize(font.pointSize() + 2)
        title_l.setFont(font)
        header.addWidget(title_l)
        header.addStretch()
        layout.addLayout(header)

        grid = QGridLayout()
        row = 0
        self.reset_pb = QPushButton("Reset to factory calibration")
        self.reset_pb.setToolTip(
            "Remove every per-unit calibration value: factory values "
            "(else microscope.j5 nominals) are used instead. Calibration "
            "target positions are kept")
        self.reset_pb.clicked.connect(self._factory_reset)
        grid.addWidget(self.reset_pb, row, 0)
        row += 1

        self.mode_pb = QPushButton("Enter calibration mode")
        self.mode_pb.setToolTip(
            "Enter: disables the camera ROI (full sensor). Exit: restores "
            "the ROI setting from before")
        self.mode_pb.clicked.connect(self._mode_clicked)
        grid.addWidget(self.mode_pb, row, 0)
        row += 1

        self.roi_cb = QCheckBox("Video ROI")
        self.roi_cb.setToolTip(
            "Crop to the usable sensor area (imager.crop_fractions). "
            "Off: full sensor")
        self.roi_cb.toggled.connect(self._roi_toggled)
        grid.addWidget(self.roi_cb, row, 0)
        self.roi_l = QLabel()
        grid.addWidget(self.roi_l, row, 1)
        row += 1

        grid.addWidget(QLabel("Video resolution"), row, 0)
        self.resolution_cb = QComboBox()
        self.resolution_cb.activated.connect(self._resolution_activated)
        grid.addWidget(self.resolution_cb, row, 1)
        row += 1

        grid.addWidget(QLabel("Objective"), row, 0)
        self.objective_cb = QComboBox()
        self.objective_cb.setToolTip("Active objective (same as the Main tab)")
        self.objective_cb.activated.connect(self._objective_activated)
        grid.addWidget(self.objective_cb, row, 1)
        row += 1

        xy_sleep_l = QLabel("XY sleep")
        self.xy_sleep_sb = QDoubleSpinBox()
        self.xy_sleep_sb.setRange(0.0, 30.0)
        self.xy_sleep_sb.setDecimals(2)
        self.xy_sleep_sb.setSingleStep(0.1)
        self.xy_sleep_sb.setSuffix(" s")
        self.xy_sleep_sb.setValue(self.XY_SLEEP_DEFAULT)
        tip = ("Calibrations sleep this long after the XY move a "
               "measurement depends on, on top of the machine's settle "
               "time. Guards against a settle time that is too short. Z "
               "moves and Motion settle (it measures settling) don't use it")
        xy_sleep_l.setToolTip(tip)
        self.xy_sleep_sb.setToolTip(tip)
        grid.addWidget(xy_sleep_l, row, 0)
        grid.addWidget(self.xy_sleep_sb, row, 1)
        row += 1
        grid.setColumnStretch(2, 1)
        layout.addLayout(grid)

        info_l = QLabel(
            "<p>Calibration relies on an MR400 compatible calibration "
            "slide.</p>"
            "<p><b>Sources of truth:</b></p>"
            "<ul>"
            "<li>Linear stages are assumed to have perfect pitch (with "
            "backlash + repeatability issues)</li>"
            "<li>TODO: fiducial size and pitch cross checks</li>"
            "</ul>")
        info_l.setWordWrap(True)
        info_l.setTextFormat(Qt.RichText)
        layout.addWidget(info_l)
        layout.addStretch()
        self.setLayout(layout)

    def calibration_mode(self):
        return self.cal_mode

    def xy_sleep(self):
        """Seconds calibrations sleep after a critical XY move"""
        return self.xy_sleep_sb.value()

    def refresh(self):
        self.refresh_roi()
        self.refresh_resolution()
        self.refresh_objective()
        self.update_buttons()

    def refresh_roi(self):
        usc_imager = self.ac.usc.imager
        configured = usc_imager.crop_fractions() is not None
        self.roi_cb.blockSignals(True)
        self.roi_cb.setChecked(usc_imager.crop_enabled)
        self.roi_cb.blockSignals(False)
        if not configured:
            self.roi_l.setText("No crop configured")
        elif usc_imager.crop_enabled:
            self.roi_l.setText("%u x %u of %u x %u" %
                               (usc_imager.cropped_wh() + usc_imager.raw_wh()))
        else:
            self.roi_l.setText("Full sensor %u x %u" % usc_imager.raw_wh())

    def refresh_resolution(self):
        selector = self.ac.resolution_selector()
        cb = self.resolution_cb
        cb.blockSignals(True)
        cb.clear()
        self.resolution_selectable = (selector is not None
                                      and selector.can_select())
        if self.resolution_selectable:
            active = tuple(selector.selected_wh())
            for r in selector.resolutions:
                wh = (r["width"], r["height"])
                cb.addItem(selector.label(r), wh)
                if wh == active:
                    cb.setCurrentIndex(cb.count() - 1)
            cb.setToolTip("Applied immediately. Saved per microscope and "
                          "camera")
        else:
            cb.addItem("%u x %u" % self.ac.usc.imager.raw_wh())
            if selector is None:
                cb.setToolTip("Camera source %s can't select resolution" %
                              self.ac.usc.imager.source())
            else:
                cb.setToolTip(selector.unavailable_reason())
        cb.blockSignals(False)

    def refresh_objective(self):
        try:
            state = self.ac.microscope.objective_state
            names = state.names()
            current = state.name()
        except Exception:
            return
        cb = self.objective_cb
        cb.blockSignals(True)
        if [cb.itemText(i) for i in range(cb.count())] != names:
            cb.clear()
            cb.addItems(names)
        cb.setCurrentText(current or "")
        cb.blockSignals(False)

    def update_buttons(self):
        idle = self.tab.running_page is None
        configured = self.ac.usc.imager.crop_fractions() is not None
        for w in (self.back_pb, self.reset_pb, self.mode_pb,
                  self.objective_cb, self.xy_sleep_sb):
            w.setEnabled(idle)
        # Leave enabled if on so it can always be turned off
        self.roi_cb.setEnabled(idle and
                               (configured or self.ac.usc.imager.crop_enabled))
        self.resolution_cb.setEnabled(idle and self.resolution_selectable)
        self.mode_pb.setText("Exit calibration mode" if self.
                             cal_mode else "Enter calibration mode")

    def _set_roi(self, enabled):
        try:
            self.ac.set_crop_enabled(enabled)
        except Exception as e:
            self.ac.log("Failed to %s camera ROI: %s" %
                        ("enable" if enabled else "disable", e))
            return False
        return True

    def _mode_clicked(self):
        if not self.cal_mode:
            self.roi_was = self.ac.usc.imager.crop_enabled
            if not self.roi_was or self._set_roi(False):
                self.cal_mode = True
                self.ac.log("Entered calibration mode: camera ROI disabled")
        else:
            if self.roi_was:
                self._set_roi(True)
            self.roi_was = None
            self.cal_mode = False
            self.ac.log("Exited calibration mode")
        self.refresh()

    def _roi_toggled(self, checked):
        self._set_roi(checked)
        # Also snaps back on failure
        self.refresh()

    def _resolution_activated(self, index):
        wh = self.resolution_cb.itemData(index)
        if wh is None:
            return
        try:
            self.ac.set_camera_resolution(tuple(wh))
        except Exception as e:
            self.ac.log("Failed to set camera resolution: %s" % e)
        self.refresh()

    def _objective_activated(self, _index):
        name = self.objective_cb.currentText()
        state = self.ac.microscope.objective_state
        if name and name != state.name():
            state.select(name)

    def _factory_reset(self):
        store = self.ac.microscope.cal_store
        entries = [
            e for e in store.entries(include_factory=False)
            if e.key not in self.KEEP_KEYS
        ]
        if not entries:
            QMessageBox.information(self, "Reset to factory calibration",
                                    "Already at factory calibration.")
            return
        ans = QMessageBox.question(
            self, "Reset to factory calibration",
            "Remove all %u per-unit calibration values?\n\nFactory values "
            "(else microscope.j5 nominals) will be used instead. "
            "Calibration target positions are kept." % len(entries),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ans != QMessageBox.Yes:
            return
        for e in entries:
            store.delete(e.key, e.scope, save=False, notify=False)
        store.save()
        store.notify(sorted({e.key for e in entries}))
        self.ac.log("Factory reset: removed %u per-unit calibration values" %
                    len(entries))


class CalibrateTab(ArgusTab):
    """
    Expert view: menu of calibrations, each opening a CalRunWidget page
    """
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.running_page = None
        self.pages = {}
        self.state_labels = {}

    storeChanged = pyqtSignal()

    def _post_ui_init(self):
        self.storeChanged.connect(self.refresh)
        self.ac.microscope.cal_store.subscribe(
            lambda _store, _keys: self.storeChanged.emit())
        self.ac.objectiveChanged.connect(lambda _config: self.refresh())
        self.ac.imageGeometryChanged.connect(self._geometry_changed)
        self.refresh()

    def _geometry_changed(self):
        if self.stack.currentWidget() is self.prepare_scroll:
            self.prepare.refresh()

    def refresh(self):
        """Menu badges and the visible page's values"""
        if self.stack.currentWidget() is self.prepare_scroll:
            self.prepare.refresh()
        for name, label in self.state_labels.items():
            try:
                text, ok = self.pages[name].calibration_status()
            except Exception as e:
                traceback.print_exc()
                text, ok = str(e), None
            label.setText(text)
            if ok is None:
                label.setStyleSheet("QLabel { padding: 2px 6px; }")
            elif ok is DISABLED:
                label.setStyleSheet(
                    "QLabel { padding: 2px 6px; font-weight: bold; "
                    "color: white; background-color: #9e9e9e; }")
            else:
                label.setStyleSheet(
                    "QLabel { padding: 2px 6px; font-weight: bold; "
                    "color: white; background-color: %s; }" %
                    ("#2e7d32" if ok else "#e65100"))
        for name, scroll in self.page_scrolls.items():
            if self.stack.currentWidget() is scroll:
                self.pages[name].refresh_panel()

    def _initUI(self):
        self.stack = QStackedWidget()
        self.stack.addWidget(self._menu_widget())
        self.prepare = CalPrepareWidget(self.ac, tab=self)
        self.prepare_scroll = QScrollArea()
        self.prepare_scroll.setWidgetResizable(True)
        self.prepare_scroll.setWidget(self.prepare)
        self.stack.addWidget(self.prepare_scroll)
        # name => QScrollArea holding the page
        self.page_scrolls = {}
        for name in all_cals():
            page = CalRunWidget(self.ac, name, tab=self)
            self.pages[name] = page
            # Pages can be taller than the screen (ex: many objectives):
            # don't let them set the window's minimum size
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setWidget(page)
            self.page_scrolls[name] = scroll
            self.stack.addWidget(scroll)
        layout = QVBoxLayout()
        layout.addWidget(self.stack)
        self.setLayout(layout)

    def _menu_widget(self):
        layout = QGridLayout()
        intro = QLabel(
            "Select a calibration. Each page collects and analyzes data, "
            "then lets you review and apply the results to the calibration "
            "store (Settings => Calibration).")
        intro.setWordWrap(True)
        layout.addWidget(intro, 0, 0, 1, 3)
        pb = QPushButton("Prepare")
        pb.setToolTip("Set up the microscope before calibrating")
        pb.clicked.connect(self.show_prepare)
        layout.addWidget(pb, 1, 0)
        description_l = QLabel(
            "Start here: factory reset, calibration mode, video ROI / "
            "resolution, objective and XY sleep. Calibration uses an MR400 compatible "
            "slide.")
        description_l.setWordWrap(True)
        layout.addWidget(description_l, 1, 2)
        for row, (name, cal) in enumerate(all_cals().items(), start=2):
            pb = QPushButton(cal.title)
            pb.setToolTip(cal.description)
            pb.clicked.connect(
                lambda _checked, name=name: self.show_page(name))
            layout.addWidget(pb, row, 0)
            description = cal.description
            also = [get_cal(n).title for n in cal_run_names(name)[1:]]
            if also:
                description += " Also runs: %s." % ", ".join(also)
            first = cal_run_first_titles(name)
            if first:
                description += " Run first: %s." % ", ".join(first)
            state_l = QLabel()
            state_l.setToolTip(
                "When the per-unit calibration in use was measured, for the "
                "active objective and camera settings")
            self.state_labels[name] = state_l
            layout.addWidget(state_l, row, 1)
            description_l = QLabel(description)
            description_l.setWordWrap(True)
            layout.addWidget(description_l, row, 2)
        layout.setColumnStretch(2, 1)
        layout.setRowStretch(len(all_cals()) + 2, 1)
        menu = QWidget()
        menu.setLayout(layout)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(menu)
        return scroll

    def show_menu(self):
        self.stack.setCurrentIndex(0)
        self.refresh()

    def show_prepare(self):
        self.stack.setCurrentWidget(self.prepare_scroll)
        self.prepare.refresh()

    def show_page(self, name):
        page = self.pages[name]
        page.update_buttons()
        page.refresh_targets()
        # The value may have been edited in Settings => Calibration
        page.refresh_panel()
        self.stack.setCurrentWidget(self.page_scrolls[name])

    def set_running(self, page):
        self.running_page = page
        for other in self.pages.values():
            other.update_buttons()
        self.prepare.update_buttons()

    def set_track_mode(self, mode):
        """Fiducial calibrations all track the same target"""
        for page in self.pages.values():
            page.set_track_mode(mode)

    def _shutdown_request(self, phase):
        if phase == ShutdownPhase.INITIAL and self.running_page is not None:
            self.running_page.plugin.shutdown()
