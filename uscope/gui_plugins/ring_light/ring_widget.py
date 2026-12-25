"""VLR controls seen from above, with the LED face pointing down."""

import math

from PyQt5.QtCore import Qt, QPointF, QRectF, pyqtSignal
from PyQt5.QtGui import QColor, QPainter, QPen, QPalette, QTransform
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
    angleChanged = pyqtSignal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        size = max(32, self.fontMetrics().horizontalAdvance("24") + 16)
        self.radius = 4 * size
        self.band = size + 10
        tab = self.fontMetrics().height() + 8
        half = self.radius + self.band // 2 + tab + 5
        self.center = QPointF(half, half)
        self.setFixedSize(2 * half, 2 * half)
        self.usb = QRectF(-self.band * .72, -half + 5, self.band * 1.44, tab)
        self.drag_offset = None
        self.setMouseTracking(True)
        self.leds = {}
        self.quadrants = []
        self.only_buttons = []
        self.count = 0
        for n in range(1, 25):
            led = LedButton(n, size, self)
            self.leds[n] = led
        for q in range(4):
            only = QPushButton(f"Q{q} only", self)
            toggle = QPushButton("Toggle", self)
            toggle.setAccessibleName(f"Toggle Q{q}")
            toggle.setCheckable(True)
            for button in (only, toggle):
                button.setCursor(Qt.PointingHandCursor)
                font = button.font()
                font.setPixelSize(round(size * .4))
                button.setFont(font)
                button.setFixedSize(round(size * 1.85), round(size * .7))
                button.setStyleSheet("""
                    QPushButton { border: 1px solid #8297a9; border-radius: 6px;
                                  background: #e8eef3; color: #24364a; padding: 0; }
                    QPushButton:checked, QPushButton:pressed {
                        background: #116d64; color: white; }
                    QPushButton:hover, QPushButton:focus { border: 2px solid #149dcd; }
                """)
            self.only_buttons.append(only)
            self.quadrants.append(toggle)

        self.auto_quarters = False
        self.quarter_alignment = 0
        self.set_angle(90)

    def set_angle(self, degrees):
        # LED 1 is by USB. From above, increasing numbers run counterclockwise.
        self.angle = degrees % 360
        self.transform = QTransform().translate(self.center.x(), self.center.y())
        self.transform.rotate(90 - self.angle)
        for n, led in self.leds.items():
            self.place(led, n - 1, self.radius)
        self.update_quarters()

    def set_auto_quarters(self, enabled):
        self.auto_quarters = enabled
        self.update_quarters()

    def set_quarter_alignment(self, degrees):
        self.quarter_alignment = degrees
        self.update_quarters()

    def quarter(self, q):
        first = 6*q + self.quarter_offset
        return tuple((first + i) % 24 + 1 for i in range(6))

    def update_quarters(self):
        # Snap to the nearest LED pitch so each quarter always has six LEDs.
        # At 45° Q0 straddles USB (or twelve o'clock in screen mode).
        offset = -self.quarter_alignment / 15
        if self.auto_quarters:
            offset += (90 - self.angle) / 15
        self.quarter_offset = round(offset)
        for q, button in enumerate(self.quadrants):
            index = 6*q + 2.5 + offset
            only = self.only_buttons[q]
            dy = (button.height() + 2) / 2
            self.place(only, index, self.radius * .52, -dy)
            self.place(button, index, self.radius * .52, dy)
            numbers = self.quarter(q)
            leds = ", ".join(map(str, numbers))
            only.setToolTip("Light only LEDs " + leds)
            button.setToolTip("Toggle LEDs " + leds + " and leave the others unchanged")
            button.setChecked(all(self.leds[n].isChecked() for n in numbers))
        self.update()

    def place(self, button, index, radius, dy=0):
        a = math.radians(self.angle + 15 * index)
        button.move(round(self.center.x() + radius * math.cos(a) - button.width()/2),
                    round(self.center.y() - radius * math.sin(a) - button.height()/2 + dy))

    def over_usb(self, pos):
        return self.usb.contains(self.transform.inverted()[0].map(pos))

    def pointer_angle(self, pos):
        delta = pos - self.center
        return math.degrees(math.atan2(-delta.y(), delta.x()))

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self.over_usb(event.localPos()):
            self.drag_offset = self.angle - self.pointer_angle(event.localPos())
            self.setCursor(Qt.ClosedHandCursor)
            self.update()
            return
        super().mousePressEvent(event)

    def drag_to(self, pos):
        if (pos - self.center).manhattanLength() < self.radius / 3:
            return
        angle = round(self.pointer_angle(pos) + self.drag_offset) % 360
        if angle != self.angle:
            self.set_angle(angle)
            self.angleChanged.emit(angle)

    def mouseMoveEvent(self, event):
        if self.drag_offset is not None:
            self.drag_to(event.localPos())
        elif self.over_usb(event.localPos()):
            self.setCursor(Qt.OpenHandCursor)
        else:
            self.unsetCursor()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self.drag_offset is not None:
            self.drag_to(event.localPos())
            self.drag_offset = None
            self.update()
            self.unsetCursor()
            return
        super().mouseReleaseEvent(event)

    def show_pattern(self, lit, pixels, brightness):
        for n, led in self.leds.items():
            led.set_output(n in lit, pixels[n-1], brightness)
        self.count = sum(led.on for led in self.leds.values())
        for q, button in enumerate(self.quadrants):
            button.setChecked(lit.issuperset(self.quarter(q)))
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.save()
        p.setTransform(self.transform)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#116d64" if self.drag_offset is not None else "#192633"))
        p.drawRoundedRect(self.usb.adjusted(0, 0, 0, 7), 6, 6)
        p.setPen(Qt.white)
        p.translate(self.usb.center())
        if self.angle > 180:
            p.rotate(180)
        p.drawText(self.usb.translated(-self.usb.center()), Qt.AlignCenter, "USB")
        p.restore()
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor("#192633"), self.band))
        p.drawEllipse(self.center, self.radius, self.radius)
        p.setPen(QPen(QColor("#8297a9"), 1))
        for q in range(4):
            a = math.radians(90 - self.angle - 15*self.quarter_offset - 90*q + 7.5)
            unit = QPointF(math.sin(a), -math.cos(a))
            p.drawLine(self.center + unit * (self.radius - self.band/2),
                       self.center + unit * (self.radius + self.band/2))
        p.setPen(self.palette().color(QPalette.Active, QPalette.WindowText))
        font = p.font()
        font.setBold(True)
        p.setFont(font)
        p.drawText(QRectF(0, self.center.y() - self.band/2, self.width(), self.band),
                   Qt.AlignCenter, "%d on" % self.count)
