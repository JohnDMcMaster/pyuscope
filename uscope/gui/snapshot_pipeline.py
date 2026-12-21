"""Modeless, read-only view of the next snapshot."""
from PyQt5.QtCore import QEvent, QPoint, QSize, Qt
from PyQt5.QtGui import QBrush, QColor, QFontMetrics, QPainter, QPalette, QPen, QPolygon
from PyQt5.QtWidgets import (QAbstractButton, QApplication, QCheckBox, QDialog,
                             QGridLayout, QHBoxLayout, QLabel, QScrollArea,
                             QVBoxLayout, QWidget)

from uscope.gui.snapshot_plan import build_plan


def label(text="", bold=False):
    result = QLabel(text)
    result.setTextFormat(Qt.PlainText)
    if bold:
        font = result.font()
        font.setBold(True)
        result.setFont(font)
    return result


def stage_color(stage, palette):
    dark = palette.color(QPalette.Base).lightness() < 128
    if stage.state == "Inactive":
        return palette.color(QPalette.Disabled, QPalette.Text)
    if stage.state != "Planned":
        return QColor("#ffbe68" if dark else "#995000")
    if stage.group == "Output":
        return QColor("#56d6c6" if dark else "#087970")
    if stage.group == "Combine":
        return QColor("#c1a3ff" if dark else "#7044a6")
    return QColor("#82bdff" if dark else "#2266ae")


def draw_symbol(p, key):
    """Small line drawings centered in a 48 x 36 box."""
    if key == "camera":
        p.drawRoundedRect(4, 7, 40, 26, 3, 3)
        p.drawRect(17, 3, 14, 4)
        p.drawEllipse(QPoint(24, 20), 9, 9)
        p.drawEllipse(QPoint(24, 20), 5, 5)
    elif key == "crop":
        p.drawRect(3, 6, 42, 24)
        for x in (12, 36):
            p.drawLine(x, 2, x, 34)
    elif key == "flat":
        for radius in (4, 9, 14):
            p.drawEllipse(QPoint(24, 18), radius, radius)
    elif key == "scale":
        p.drawRect(9, 3, 30, 30)
        p.drawRect(9, 19, 14, 14)
        p.drawLine(27, 15, 36, 6)
        p.drawLine(27, 15, 27, 9)
        p.drawLine(27, 15, 33, 15)
    elif key == "color":
        for x, y in ((16, 23), (32, 23), (24, 11)):
            p.drawEllipse(QPoint(x, y), 10, 10)
    elif key == "hdr":
        for i in range(3):
            p.setBrush(
                QBrush(p.pen().color(),
                       (Qt.NoBrush, Qt.Dense4Pattern, Qt.SolidPattern)[i]))
            p.drawRect(4 + i * 15, 6, 10, 24)
    elif key in ("stack", "stabilize", "temp"):
        for i in range(3):
            p.drawRoundedRect(3 + 5 * i, 3 + 5 * i, 31, 20, 2, 2)
    elif key.endswith("annotate-scalebar"):
        p.drawRect(5, 3, 38, 30)
        p.drawLine(5, 22, 43, 22)
        p.drawLine(11, 28, 27, 28)
        for x in (11, 27):
            p.drawLine(x, 25, x, 31)
    elif key == "save":
        p.drawRoundedRect(9, 3, 30, 30, 3, 3)
        p.drawRect(15, 3, 18, 10)
        p.drawRect(15, 21, 18, 12)
        p.drawLine(19, 26, 29, 26)
    else:
        for x in (10, 26):
            for y in (4, 20):
                p.drawRect(x, y, 12, 12)


class StageButton(QAbstractButton):

    def __init__(self, stage, parent):
        super().__init__(parent)
        self.stage = stage
        self.setCheckable(True)
        self.setAutoExclusive(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAccessibleName("%s, %s, %s" %
                               (stage.name, stage.value, stage.state))
        self.setToolTip(stage.detail)
        self.setCursor(Qt.PointingHandCursor)

    def sizeHint(self):
        fm = self.fontMetrics()
        bold = self.font()
        bold.setBold(True)
        w = max(
            QFontMetrics(bold).horizontalAdvance(self.stage.name),
            fm.horizontalAdvance(self.stage.value),
            fm.horizontalAdvance("Camera ROI"))
        return QSize(w + 22, 68 + 2 * fm.height())

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        palette = self.palette()
        s = self.stage
        color = stage_color(s, palette)
        selected = self.isChecked()
        box = self.rect().adjusted(2, 2, -3, -6)
        edge = color if selected or self.underMouse(
        ) or s.state != "Planned" else palette.color(QPalette.Mid)
        p.setPen(
            QPen(edge, 2 if selected else 1,
                 Qt.DashLine if s.state == "Inactive" else Qt.SolidLine))
        p.setBrush(palette.base())
        p.drawRoundedRect(box, 6, 6)
        if selected or self.underMouse():
            tint = QColor(color)
            tint.setAlpha(25 if selected else 12)
            p.setBrush(tint)
            p.drawRoundedRect(box, 6, 6)
        x = box.center().x()
        if selected:
            p.setBrush(color)
            p.drawPolygon(
                QPolygon([
                    QPoint(x - 5, box.bottom()),
                    QPoint(x + 5, box.bottom()),
                    QPoint(x,
                           box.bottom() + 5)
                ]))
        p.setBrush(Qt.NoBrush)
        if self.hasFocus():
            p.setPen(QPen(color, 1, Qt.DotLine))
            p.drawRoundedRect(box.adjusted(4, 4, -4, -4), 4, 4)
        p.save()
        p.translate(x - 24, 11)
        p.setPen(QPen(color, 1.6))
        draw_symbol(p, s.key)
        p.restore()
        h = self.fontMetrics().height()
        if s.state in ("Warning", "Skipped", "Preview only"):
            p.setPen(QPen(color, 2))
            p.drawText(box.adjusted(0, 4, -8, 0), Qt.AlignRight | Qt.AlignTop,
                       "!")
        font = self.font()
        font.setBold(True)
        p.setFont(font)
        p.setPen(palette.color(QPalette.Text))
        p.drawText(0, 51, self.width(), h, Qt.AlignCenter, s.name)
        p.setFont(self.font())
        p.setPen(color if s.state !=
                 "Planned" else palette.color(QPalette.Text))
        p.drawText(0, 53 + h, self.width(), h, Qt.AlignCenter, s.value)


class PipelineStrip(QScrollArea):
    """Native horizontal scrollbar, drag to pan, arrow keys to inspect."""

    def __init__(self, select):
        super().__init__()
        self.select = select
        self.buttons = {}
        self.press = None
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setWidgetResizable(True)
        self.setMinimumWidth(300)
        self.viewport().installEventFilter(self)

    def populate(self, stages):
        self.press = None
        row = QWidget()
        row.setFont(self.font())
        layout = QGridLayout(row)
        layout.setHorizontalSpacing(3)
        layout.setVerticalSpacing(5)
        self.buttons = {}
        for i, stage in enumerate(stages):
            col = 2 * i
            if not i or stage.group != stages[i - 1].group:
                span = sum(1 for s in stages if s.group == stage.group)
                layout.addWidget(label(stage.group, True), 0, col, 1,
                                 2 * span - 1)
            if i:
                layout.addWidget(label("→"), 1, col - 1)
            b = StageButton(stage, row)
            b.setMinimumSize(b.sizeHint())
            b.installEventFilter(self)
            b.clicked.connect(lambda checked, key=stage.key: self.select(key))
            layout.addWidget(b, 1, col)
            self.buttons[stage.key] = b
        for child in row.findChildren(QLabel):
            child.setAttribute(Qt.WA_TransparentForMouseEvents)
        row.installEventFilter(self)
        row.setMinimumSize(layout.minimumSize())
        self.setFixedHeight(row.minimumHeight() + 2 * self.frameWidth() +
                            self.horizontalScrollBar().sizeHint().height())
        self.setWidget(row)

    def eventFilter(self, obj, event):
        kind = event.type()
        bar = self.horizontalScrollBar()
        if kind == QEvent.KeyPress and isinstance(obj, StageButton):
            keys = list(self.buttons)
            i = keys.index(obj.stage.key)
            dest = {
                Qt.Key_Left: i - 1,
                Qt.Key_Right: i + 1,
                Qt.Key_Home: 0,
                Qt.Key_End: len(keys) - 1
            }.get(event.key())
            if dest is not None:
                key = keys[max(0, min(dest, len(keys) - 1))]
                self.buttons[key].setFocus()
                self.select(key)
                return True
        if kind == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
            self.press = event.globalX(), bar.value()
            self.dragging = False
        elif kind == QEvent.MouseMove and self.press and bar.maximum():
            dx = event.globalX() - self.press[0]
            if abs(dx) >= QApplication.startDragDistance():
                self.dragging = True
            if self.dragging:
                bar.setValue(self.press[1] - dx)
                return True
        elif kind == QEvent.MouseButtonRelease and self.press:
            self.press = None
            if self.dragging:
                if isinstance(obj, StageButton):
                    obj.setDown(False)
                return True
        return super().eventFilter(obj, event)


class SnapshotPipelineDialog(QDialog):

    def __init__(self, parent):
        super().__init__(parent)
        self.ac = parent.ac
        self.setWindowTitle("Snapshot pipeline — Argus")
        self.setWindowFlag(Qt.WindowContextHelpButtonHint, False)
        self.plan = None
        self.selected = None
        self.context = label()
        self.inactive = QCheckBox("Show inactive stages")
        self.inactive.toggled.connect(self.populate)
        self.strip = PipelineStrip(self.select)
        font = self.font()
        if font.pointSizeF() > 0:
            font.setPointSizeF(font.pointSizeF() * 0.9)
        self.strip.setFont(font)
        self.heading = label(bold=True)
        self.detail = label()
        self.source = label()
        self.source.setFont(font)
        self.summary = label()
        self.output = label(bold=True)
        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        header.addWidget(label("Next snapshot", True))
        header.addStretch()
        header.addWidget(self.inactive)
        layout.addLayout(header)
        layout.addWidget(self.context)
        layout.addSpacing(4)
        layout.addWidget(self.strip)
        for text in (self.heading, self.detail, self.source):
            text.setWordWrap(True)
            text.setTextInteractionFlags(Qt.TextSelectableByMouse)
            layout.addWidget(text)
        layout.addStretch()
        layout.addSpacing(8)
        footer = QHBoxLayout()
        footer.addWidget(self.summary)
        footer.addStretch()
        footer.addWidget(self.output)
        layout.addLayout(footer)
        self.resize(925, 410)

    def refresh(self):
        try:
            plan = build_plan(self.ac)
        except Exception as e:
            # A partially updated configuration must not kill the GUI timer
            # or leave the previous configuration on screen as if current.
            self.plan = None
            self.context.setText("Snapshot plan unavailable")
            self.strip.hide()
            self.heading.setText(str(e))
            for text in (self.detail, self.source, self.summary, self.output):
                text.clear()
            return
        if plan == self.plan:
            return
        self.plan = plan
        self.context.setText(plan.context)
        self.summary.setText(plan.summary)
        self.output.setText(plan.output)
        self.strip.show()
        self.populate()

    def populate(self):
        if not self.plan:
            return
        stages = [
            s for s in self.plan.stages
            if s.state != "Inactive" or self.inactive.isChecked()
        ]
        previous = self.selected
        pos = self.strip.horizontalScrollBar().value()
        focused = any(b.hasFocus() for b in self.strip.buttons.values())
        self.strip.populate(stages)
        if previous in self.strip.buttons:
            self.select(previous, reveal=False)
            if focused:
                self.strip.buttons[previous].setFocus()
            self.strip.horizontalScrollBar().setValue(pos)
        else:
            first = next(
                (s for s in stages if s.state in ("Skipped", "Warning")),
                stages[0])
            self.select(first.key)

    def select(self, key, reveal=True):
        self.selected = key
        button = self.strip.buttons[key]
        button.setChecked(True)
        if reveal:
            self.strip.ensureWidgetVisible(button, 15, 0)
        stage = button.stage
        self.heading.setText("%s   ·   %s" % (stage.name, stage.state))
        self.detail.setText(stage.detail)
        self.source.setText("Source: " + stage.source)
