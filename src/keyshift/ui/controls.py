"""Small vector-painted Qt controls for the KEYSHIFT console."""

import math

from PySide6.QtCore import Qt, QRectF, QPointF
from PySide6.QtGui import QColor, QPainter, QPen, QFont, QIcon, QPixmap
from PySide6.QtWidgets import QAbstractButton, QWidget

MINT = "#63ebc1"
WHITE = "#f3f5fa"
DIM = "#989faf"
CENTER = Qt.AlignmentFlag.AlignCenter
NO_PEN = Qt.PenStyle.NoPen


def pen(color: str, width: float = 1.8) -> QPen:
    result = QPen(QColor(color), width)
    result.setCapStyle(Qt.PenCapStyle.RoundCap)
    result.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    return result


def icon(name: str, color: str = DIM) -> QIcon:
    """Draw crisp line icons in a 24-unit coordinate system."""
    pm = QPixmap(72, 72)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.scale(3, 3)
    p.setPen(pen(color))
    def line(*coords: float) -> None:
        p.drawPolyline([QPointF(x, y) for x, y in zip(coords[::2], coords[1::2])])
    if name in ("play", "stop", "down"):
        p.setBrush(QColor(color))
        if name == "play":
            p.drawPolygon([QPointF(6, 4), QPointF(19, 12), QPointF(6, 20)])
        elif name == "stop":
            p.drawRoundedRect(QRectF(5, 5, 14, 14), 2, 2)
        else:
            line(6, 9, 12, 15, 18, 9)
    elif name in ("reset", "refresh"):
        p.drawArc(QRectF(4, 4, 16, 16), 40*16, -265*16)
        line(4, 3, 4, 9, 10, 9)
        if name == "refresh":
            line(20, 21, 20, 15, 14, 15)
            p.drawArc(QRectF(4, 4, 16, 16), 40*16, 95*16)
    elif name in ("plus", "minus"):
        line(5, 12, 19, 12)
        if name == "plus":
            line(12, 5, 12, 19)
    elif name in ("wave", "brand"):
        p.setPen(pen(color, 2.6 if name == "brand" else 2))
        for i, h in enumerate((5, 13, 20, 10, 16, 5)):
            x = 2 + 4*i
            line(x, 12-h/2, x, 12+h/2)
    elif name == "bypass":
        line(3, 8, 20, 8, 16, 4)
        line(21, 16, 4, 16, 8, 20)
    elif name == "tune":
        for y, x in ((6, 9), (12, 15), (18, 7)):
            line(3, y, x-2, y)
            line(x+2, y, 21, y)
            p.drawEllipse(QPointF(x,y), 2, 2)
    elif name == "info":
        p.drawEllipse(QPointF(12,12), 9, 9)
        line(12, 11, 12, 16)
        p.drawPoint(12, 7)
    p.end()
    return QIcon(pm)


class Toggle(QAbstractButton):
    def __init__(self, label: str, checked: bool = False):
        super().__init__()
        self.setCheckable(True)
        self.setChecked(checked)
        self.setAccessibleName(label)
        self.setFixedSize(44, 26)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(pen(WHITE, 1) if self.hasFocus() else NO_PEN)
        p.setBrush(QColor(MINT if self.isChecked() else "#414756"))
        p.drawRoundedRect(QRectF(1, 1, 42, 24), 12, 12)
        p.setPen(NO_PEN)
        p.setBrush(QColor("#102721" if self.isChecked() else WHITE))
        p.drawEllipse(QPointF(31 if self.isChecked() else 13, 13), 8.3, 8.3)


class PitchDisplay(QWidget):
    """Readout with a centre-zero arc. The slider below is the input control."""
    def __init__(self):
        super().__init__()
        self.value = 0
        self.setMinimumSize(210, 163)
        self.setValue(0)

    def setValue(self, value: int) -> None:
        self.value = value
        self.setAccessibleName(f"{value:+d} semitones")
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.translate(self.width()/2, self.height()/2 + 29)
        scale = min(self.width()/256, self.height()/174)
        p.scale(scale, scale)
        def point(degree: float, radius: float) -> QPointF:
            a = math.radians(degree)
            return QPointF(math.sin(a)*radius, -math.cos(a)*radius)
        rect = QRectF(-103, -103, 206, 206)
        p.setPen(pen("#303643", 8))
        p.drawArc(rect, -15*16, 210*16)
        angle = self.value * 105 / 12
        p.setPen(pen(MINT, 8))
        p.drawArc(rect, 90*16, round(-angle*16))
        for i in range(-24, 25):
            a = i * 105 / 24
            active = min(0, angle) <= a <= max(0, angle)
            p.setPen(pen(MINT if active else "#596172", 1.8 if not i%4 else 1.1))
            p.drawLine(point(a, 90), point(a, 82 if not i%4 else 86))
        p.setBrush(QColor(MINT))
        p.setPen(pen("#15241f", 2))
        p.drawEllipse(point(angle, 103), 7, 7)
        p.setPen(QColor(WHITE))
        font = QFont("Segoe UI", -1, QFont.Weight.DemiBold)
        font.setPixelSize(65 if abs(self.value)<10 else 55)
        p.setFont(font)
        value = f"{self.value:+d}" if self.value else "0"
        p.drawText(QRectF(-95, -61, 190, 85), CENTER, value.replace("-", "−"))
        font.setPixelSize(14)
        font.setWeight(QFont.Weight.Medium)
        p.setFont(font)
        p.setPen(QColor(DIM))
        p.drawText(QRectF(-90, 21, 180, 23), CENTER,
                   "semitone" if abs(self.value)==1 else "semitones")


class Meter(QWidget):
    def __init__(self):
        super().__init__()
        self.setFixedHeight(9)
        self.level = 0.

    def setPeak(self, peak: float) -> None:
        level = min(1., max(0., 1 + 20*math.log10(max(peak, 1e-5))/60))
        self.level = max(level, self.level - .07)
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(NO_PEN)
        step = self.width()/44
        for i in range(44):
            color = MINT if i < 35 else "#efba66" if i < 41 else "#ff777d"
            p.setBrush(QColor(color if i < 44*self.level else "#343a47"))
            p.drawRoundedRect(QRectF(i*step, 1, step-2, 6), 1, 1)
