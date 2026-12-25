"""VLR controls viewed from the LED face, USB at twelve o'clock."""

import math

from PyQt5.QtCore import Qt, QPointF, QRectF
from PyQt5.QtGui import QColor, QPainter, QPen, QPalette
from PyQt5.QtWidgets import QAbstractButton, QBoxLayout, QPushButton, QWidget


class RingPanel(QWidget):
    """Stack controls below the diagram when the Imager pane is narrow."""
    def __init__(self, diagram, controls):
        super().__init__()
        self.row = QBoxLayout(QBoxLayout.TopToBottom, self)
        self.row.setSizeConstraint(QBoxLayout.SetNoConstraint)
        self.row.addWidget(diagram, 0, Qt.AlignCenter)
        self.row.addLayout(controls, 1)
        self.diagram = diagram
        self.controls = controls

    def minimumSizeHint(self):
        # Allow a horizontal panel to shrink far enough to stack again.
        size = super().minimumSizeHint()
        margins = self.row.contentsMargins()
        size.setWidth(max(self.diagram.width(), self.controls.minimumSize().width())
                      + margins.left() + margins.right())
        return size

    def resizeEvent(self, event):
        margins = self.row.contentsMargins()
        available = (self.width() - margins.left() - margins.right()
                     - self.row.spacing() - self.diagram.width())
        self.row.setDirection(QBoxLayout.LeftToRight
                              if available >= max(340, self.controls.minimumSize().width())
                              else QBoxLayout.TopToBottom)
        super().resizeEvent(event)


class LedButton(QAbstractButton):
    def __init__(self, number, size, parent):
        super().__init__(parent)
        self.setText(str(number))
        self.setAccessibleName("LED %d" % number)
        self.setCheckable(True)
        self.setFixedSize(size, size)
        self.setCursor(Qt.PointingHandCursor)
        self.setAttribute(Qt.WA_Hover)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.set_output(False, (0, 0, 0), 0)

    def set_output(self, selected, rgb, brightness):
        self.setChecked(selected)
        self.color = QColor(*(round(c * brightness / 255) for c in rgb))
        self.on = self.color.value() > 0
        state = "On" if self.on else ("Selected, dark" if selected else "Off")
        self.setToolTip("LED %s · %s\nRGB %d, %d, %d · Brightness %d" %
                        (self.text(), state, *rgb, brightness))
        self.update()

    def hitButton(self, pos):
        d = QPointF(pos) - QRectF(self.rect()).center()
        return QPointF.dotProduct(d, d) <= (self.width() / 2)**2

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        hover = self.isEnabled() and (self.underMouse() or self.hasFocus())
        edge = "#5adfff" if hover else "#728599"
        if self.on:
            edge = "#34d6bc" if not hover else "#5adfff"
        p.setPen(QPen(QColor(edge), 2 if hover or self.isChecked() else 1,
                      Qt.DashLine if self.isChecked() and not self.on else Qt.SolidLine))
        p.setBrush(self.color if self.on else QColor("#283745"))
        p.drawEllipse(QRectF(self.rect()).adjusted(2, 2, -2, -2))
        r, g, b, _ = self.color.getRgb()
        bright = .299*r + .587*g + .114*b > 145
        p.setPen(QColor("#101923" if bright else "#f4f8fb" if self.on else "#c0ccd6"))
        font = p.font()
        font.setBold(self.on)
        p.setFont(font)
        p.drawText(self.rect(), Qt.AlignCenter, self.text())


class LedRing(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        size = max(32, self.fontMetrics().horizontalAdvance("24") + 16)
        self.radius = 4 * size
        self.band = size + 10
        half = self.radius + self.band // 2 + 2
        tab = self.fontMetrics().height() + 6
        self.center = QPointF(half, half + tab)
        self.setFixedSize(2 * half, 2 * half + tab)
        self.leds = {}
        self.quadrants = []
        self.count = 0
        for n in range(1, 25):
            led = LedButton(n, size, self)
            self.leds[n] = led
            self.place(led, n - 1, self.radius)
        for q in range(4):
            button = QPushButton("Q%d" % q, self)
            button.setCheckable(True)
            button.setCursor(Qt.PointingHandCursor)
            button.setToolTip("Toggle LEDs %d–%d" % (6*q + 1, 6*q + 6))
            button.setFixedSize(round(1.6 * size), size)
            button.setStyleSheet("""
                QPushButton { border: 1px solid #8297a9; border-radius: 8px;
                              background: #e8eef3; color: #24364a; }
                QPushButton:checked { background: #116d64; color: white; }
                QPushButton:hover, QPushButton:focus { border: 2px solid #149dcd; }
            """)
            self.place(button, 6*q + 2.5, self.radius * .55)
            self.quadrants.append(button)

    def place(self, button, index, radius):
        angle = math.radians(15 * index)
        button.move(round(self.center.x() + radius * math.sin(angle) - button.width()/2),
                    round(self.center.y() - radius * math.cos(angle) - button.height()/2))

    def show_pattern(self, lit, pixels, brightness):
        for n, led in self.leds.items():
            led.set_output(n in lit, pixels[n-1], brightness)
        self.count = sum(led.on for led in self.leds.values())
        for q, button in enumerate(self.quadrants):
            button.setChecked(lit.issuperset(range(6*q + 1, 6*q + 7)))
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#192633"))
        tab = QRectF(self.center.x() - self.band * .8, 0,
                     self.band * 1.6, self.fontMetrics().height() + 12)
        p.drawRoundedRect(tab, 6, 6)
        p.setPen(Qt.white)
        p.drawText(tab.adjusted(0, 0, 0, -6), Qt.AlignCenter, "USB")
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor("#192633"), self.band))
        p.drawEllipse(self.center, self.radius, self.radius)
        p.setPen(QPen(QColor("#8297a9"), 1))
        for q in range(4):
            a = math.radians(90*q - 7.5)
            unit = QPointF(math.sin(a), -math.cos(a))
            p.drawLine(self.center + unit * (self.radius - self.band/2),
                       self.center + unit * (self.radius + self.band/2))
        p.setPen(self.palette().color(QPalette.Active, QPalette.WindowText))
        font = p.font()
        font.setBold(True)
        p.setFont(font)
        p.drawText(QRectF(0, self.center.y() - self.band/2, self.width(), self.band),
                   Qt.AlignCenter, "%d / 24 on" % self.count)
