"""A nonactivating AI pointer. All incoming coordinates are physical desktop pixels."""

import ctypes
import math
import time
from bisect import bisect_right
from functools import lru_cache

import pywintypes
import win32api
import win32con as wc
import win32gui
from PySide6.QtCore import QPointF, Qt, QTimer
from PySide6.QtGui import QColor, QImage, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QApplication, QWidget

from . import displays
from .native import NativeDesktop, _physical

_FLAGS = (
    Qt.WindowType.Tool
    | Qt.WindowType.FramelessWindowHint
    | Qt.WindowType.WindowStaysOnTopHint
    | Qt.WindowType.WindowDoesNotAcceptFocus
    | Qt.WindowType.WindowTransparentForInput
    | Qt.WindowType.NoDropShadowWindowHint
)
_STYLES = wc.WS_EX_TRANSPARENT | wc.WS_EX_LAYERED | wc.WS_EX_NOACTIVATE | wc.WS_EX_TOOLWINDOW
_PLACE = wc.SWP_NOACTIVATE | wc.SWP_NOSIZE | wc.SWP_NOOWNERZORDER
_TIP = 26
_ACTIVE_MS = 16
_FRAME_RATE = 60
_CLICK_TIME = 0.132
_RIPPLE_TIME = 0.245
_TEXT = {"write", "write_text", "type", "type_text", "fill", "text", "input", "insert_text"}
_CLICK = {
    "click",
    "double",
    "click_point",
    "click_control",
    "right",
    "press",
    "link",
    "hyperlink",
    "click_link",
}
_INK = "#0d202c"
_ACCENT = "#15dfb4"
# The tip, not the center of the artwork, is the hotspot. The notch and wrist
# have small radii to keep the silhouette legible at 100% as well as high DPI.
_ARROW = QPainterPath()
_ARROW.moveTo(0, 0)
_ARROW.lineTo(0, 15.75)
_ARROW.quadTo(0, 16.39, 0.48, 15.95)
_ARROW.lineTo(4.22, 12.42)
_ARROW.lineTo(7.04, 18.97)
_ARROW.quadTo(7.22, 19.34, 7.62, 19.15)
_ARROW.lineTo(10.08, 18.06)
_ARROW.quadTo(10.49, 17.87, 10.28, 17.47)
_ARROW.lineTo(7.39, 11.19)
_ARROW.lineTo(12.82, 11.19)
_ARROW.quadTo(13.5, 11.19, 12.96, 10.73)
_ARROW.closeSubpath()
_BEAM = QPainterPath()
for sign in (-1, 1):
    _BEAM.moveTo(-3.4, sign * 8.35)
    _BEAM.cubicTo(-1.3, sign * 8.35, 0, sign * 8.2, 0, sign * 6.8)
    _BEAM.cubicTo(0, sign * 8.2, 1.3, sign * 8.35, 3.4, sign * 8.35)
_BEAM.moveTo(0, -7)
_BEAM.lineTo(0, 7)


def _smooth(value):
    u = max(0.0, min(1.0, value))
    return u * u * (3.0 - 2.0 * u)


def flight_seconds(distance, scale=1.0):
    """Travel time in seconds, derived from distance in physical pixels and display scale."""
    d = distance / max(0.5, scale)
    return 0.0 if d < 1.5 else min(0.107, max(0.034, 0.021 + 0.0026 * math.sqrt(d)))


def _next_frame(elapsed):
    """Follow a 60 Hz clock rather than accumulating a rounded 16 ms interval."""
    tick = round(elapsed * _FRAME_RATE) + 1
    return max(8, round((tick / _FRAME_RATE - elapsed) * 1000))


def _carry(dx, dy, vx, vy, scale):
    """Conserve forward momentum without making a short turn swing past its destination."""
    distance = math.hypot(dx, dy)
    if not distance:
        return (0.0, 0.0)
    ux, uy = dx / distance, dy / distance
    # The Hermite tangent contributes at most 4/27 of its length to a frame.
    forward = max(0.0, min(1.65 * distance, vx * ux + vy * uy))
    limit = min(0.32 * distance, 18.0 * scale)
    lateral = max(-limit, min(limit, vy * ux - vx * uy))
    return forward * ux - lateral * uy, forward * uy + lateral * ux


def _tap_weight(phase):
    # Visible even on an in-place click followed by a move on the very next frame.
    if not 0 <= phase < _CLICK_TIME:
        return 0.0
    if phase < 0.025:
        return 0.7 + 0.3 * _smooth(phase / 0.025)
    return 1.0 - _smooth((phase - 0.025) / (_CLICK_TIME - 0.025))


def _stroke(color, width):
    pen = QPen(QColor(color), width)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    return pen


def _dot(p, x, y, r, color):
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(color))
    p.drawEllipse(QPointF(x, y), r, r)


def _paint_shape(p, kind, press):
    """Draw the vector master once per scale/phase, with no halo or text."""
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    if kind == "dock":
        # A covered target gets a dot, never an arrow over another application.
        _dot(p, 0, 0.8, 4.8, QColor(0, 10, 25, 34))
        _dot(p, 0, 0, 5.0, "#ffffff")
        _dot(p, 0, 0, 4.05, _INK)
        _dot(p, 0, 0, 2.95, _ACCENT)
        return
    p.scale(1.09, 1.09)
    if kind == "beam":
        for color, width in (("#ffffff", 3.25), (_INK, 1.4)):
            p.setPen(_stroke(color, width))
            p.drawPath(_BEAM)
        x, y = 5.95, 5.0
    else:
        p.scale(1 - 0.065 * press, 1 - 0.065 * press)
        shadow = _ARROW.translated(0.12, 0.96)
        for width, opacity in ((3.4, 12), (2.3, 26), (1.3, 45)):
            p.setPen(_stroke(QColor(4, 13, 27, opacity), width))
            p.drawPath(shadow)
        p.setPen(_stroke(QColor(255, 255, 255, 250), 2.78))
        p.drawPath(_ARROW)
        p.setPen(_stroke(_INK, 1.29))
        face = QLinearGradient(1, 2, 7, 19)
        face.setColorAt(0, QColor(round(162 - 88 * press), 255, round(229 - 23 * press)))
        face.setColorAt(0.56, QColor(round(41 - 17 * press), 248, round(202 - 34 * press)))
        face.setColorAt(1, QColor(7, round(199 - 25 * press), round(167 - 15 * press)))
        p.setBrush(face)
        p.drawPath(_ARROW)
        x, y = 14.1, 16.65
    # Small identity mark at the tail, far from the target pixel.
    r = 2.38 + 0.62 * press
    _dot(p, x, y + 0.45, r + 1.36, QColor(0, 15, 31, 48))
    _dot(p, x, y, r + 1.18, "#ffffff")
    _dot(p, x, y, r + 0.63, _INK)
    _dot(p, x, y, r, QColor(round(21 + 75 * press), round(223 + 29 * press), round(180 + 32 * press)))


def _feedback(p, tip, scale, phase, motion):
    """Short wake and paired rings in tip-monitor pixels. Leave the hotspot uncovered."""
    p.save()
    p.translate(tip)
    p.scale(scale, scale)
    if motion:
        dx, dy = motion
        distance = math.hypot(dx, dy)
        radius = min(19.0, distance)
        if radius > 3:
            # Fading segments follow actual movement, even around a retarget.
            for i in range(7, 0, -1):
                k = radius * i / (7 * distance)
                _dot(p, dx * k, dy * k, 2.7 - 0.23 * i, QColor(17, 225, 179, 165 - 21 * i))
    if 0 <= phase < _RIPPLE_TIME:
        p.setBrush(Qt.BrushStyle.NoBrush)
        for delay in (0.0, 0.048):
            if phase < delay:
                continue
            k = (phase - delay) / (_RIPPLE_TIME - delay)
            radius = 4 + (17 if not delay else 12) * (1 - (1 - k) ** 2)
            alpha = round(210 * (1 - k) ** 1.45)
            p.setPen(_stroke(QColor(6, 41, 59, alpha // 2), 2.9))
            p.drawEllipse(QPointF(), radius, radius)
            p.setPen(_stroke(QColor(28, 245, 198, alpha), 1.45))
            p.drawEllipse(QPointF(), radius, radius)
    p.restore()


@lru_cache(maxsize=160)
def _sprite(kind, dpr, step, flip_x, flip_y, sub_x=0, sub_y=0):
    # Rasterize at four samples per axis, then reduce once to native pixel size.
    # Every cached variant shares the exact same physical hotspot, including on clicks.
    half = math.ceil(_TIP * dpr)
    size = 2 * half
    image = QImage(4 * size, 4 * size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    p = QPainter(image)
    p.translate(4 * half + 2 + sub_x, 4 * half + 2 + sub_y)
    p.scale((-4 if flip_x else 4) * dpr, (-4 if flip_y else 4) * dpr)
    _paint_shape(p, kind, step / 12.0)
    p.end()
    return image.scaled(
        size, size, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation
    )


def draw_pointer(
    painter,
    tip: QPointF,
    phase: float = 0.0,
    action: str = "move",
    now: float | None = None,
    *,
    trail=(),
    flip_x=False,
    flip_y=False,
    scale=1.0,
    tap_phase=None,
):
    """Paint at the specified hotspot. Older callers may still supply trail/now."""
    if tap_phase is None:
        tap_phase = phase if action in _CLICK else -1.0
    press = _tap_weight(tap_phase) if action != "dock" else 0.0
    kind = "beam" if action in _TEXT and phase >= 0 else "dock" if action == "dock" else "arrow"
    p = painter
    # Paint in the target device's pixels. Do not let a fractional Qt transform
    # filter the supersampled sprite for a second time while it moves.
    transform = p.deviceTransform()
    ratio = max(0.5, math.hypot(transform.m11(), transform.m12()))
    point = transform.map(tip)
    dpr = round(max(0.5, min(6.0, ratio * scale)), 4)
    # Leave the native overlay on integer pixel boundaries. Move only the sprite
    # within the oversampled grid, at quarter-pixel resolution on each axis.
    qx, qy = round(4 * point.x()), round(4 * point.y())
    x, y = (qx + 2) // 4, (qy + 2) // 4
    sprite = _sprite(kind, dpr, round(12 * press), flip_x, flip_y, qx - 4 * x, qy - 4 * y)
    half = sprite.width() // 2
    p.save()
    p.resetTransform()
    base = p.device().devicePixelRatioF()
    p.scale(1 / base, 1 / base)
    p.drawImage(QPointF(x - half, y - half), sprite)
    p.restore()


class Ghost(QWidget):
    """Show a target without moving, capturing or hiding the operator's mouse."""

    def __init__(self):
        super().__init__(None, _FLAGS)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFixedSize(2 * _TIP, 2 * _TIP)
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._tick)
        self._pos = None
        self._precise = None
        self._last_tick = None
        self._tap_at = None
        self._tap_phase = -1.0
        self._wake = None
        self._paint_stamp = None
        self._hwnd = 0
        self._opacity = 0.0
        self._flip_x = self._flip_y = 1
        self._ring = -1.0
        self._tangent = (0.0, 0.0)
        self._action = "move"
        self._held = False
        self._until = 0.0
        self._began = 0.0
        self._flight = self._duration = 0.0
        self._path = []
        self._lengths = []
        self._docked = False
        self._dock = None
        self._park = None
        self._next_check = 0.0
        self._return = None
        self._layout = displays.current()
        self._managed = self._layout is not None or hasattr(QApplication.instance(), "_galf_displays")
        self._display = None
        # Qt normally supplies these styles. Keep them explicit for Win32 hit-testing.
        self._native = QApplication.platformName() == "windows"
        if self._native:
            handle = int(self.winId())
            style = win32gui.GetWindowLong(handle, wc.GWL_EXSTYLE)
            win32gui.SetWindowLong(handle, wc.GWL_EXSTYLE, style | _STYLES)
            # The user sees the AI cursor; screen captures do not (WDA_EXCLUDEFROMCAPTURE). With
            # the system mouse the cursor flies to the very point whose pixels are compared
            # before a click, and the model's own desktop pictures stay clean too.
            try:
                ctypes.windll.user32.SetWindowDisplayAffinity(handle, 0x11)
            except (AttributeError, OSError):
                pass

    def _refresh_layout(self):
        """Never resume old physical coordinates after a display configuration change."""
        layout = displays.current()
        if layout is self._layout:
            return False
        previous = self._layout
        self._layout = layout
        self._managed = self._managed or layout is not None
        if previous and layout and previous.revision == layout.revision:
            return False
        self.hide()
        self._display = None
        self._flip_x = self._flip_y = 1
        return True

    def _scale_at(self, point):
        if self._layout:
            screen = self._layout.at(round(point[0]), round(point[1]))
            if screen:
                return screen.scale
        return self.devicePixelRatioF()

    def _anchor(self):
        """Depart from our own island. Do not sample the user's mouse or active window."""
        layout = displays.current()
        if self._managed and not layout:
            return (0, 0)
        if self._native:
            with _physical():
                for widget in QApplication.topLevelWidgets():
                    if widget.metaObject().className() == "Island" and widget.isVisible():
                        left, top, right, bottom = win32gui.GetWindowRect(int(widget.winId()))
                        screen = layout.at((left + right) // 2, (top + bottom) // 2) if layout else None
                        scale = screen.scale if screen else widget.devicePixelRatioF()
                        x, y = right + round(12 * scale), top + round(32 * scale)
                        if not layout or layout.at(x, y):
                            return x, y
                        if screen:
                            return max(screen.work[0], left - round(32 * scale)), y
        if layout:
            left, top, right, _ = layout.primary.work
            scale = layout.primary.scale
        elif self._native:
            with _physical():
                primary = win32api.MonitorFromPoint((0, 0), wc.MONITOR_DEFAULTTOPRIMARY)
                left, top, right, _ = win32api.GetMonitorInfo(primary)["Work"]
            scale = QApplication.primaryScreen().devicePixelRatio()
        else:
            return (0, 0)
        return min(right - 8, (left + right) // 2 + round(211 * scale)), top + round(34 * scale)

    def _visible_at(self, x, y):
        if not self._hwnd:
            return True
        hit = NativeDesktop.window_at(x, y)
        if hit == self._hwnd:
            return True
        if not self._native or hit != int(self.winId()):
            return False
        # On some layered-window drivers the overlay itself wins the first hit test.
        return (
            sum(
                NativeDesktop.window_at(x + dx, y + dy) == self._hwnd
                for dx, dy in ((-3, -3), (3, -3), (-3, 3), (3, 3))
            )
            >= 3
        )

    def _edge(self, point, now):
        """Choose a verified visible part of the target. Otherwise park by our own island."""
        if self._docked and now < self._next_check:
            if self._dock is None:
                return self._anchor()
            if self._visible_at(*self._dock):
                return self._dock
        self._next_check = now + 0.22
        self._dock = None
        try:
            x, y, width, height = NativeDesktop.window_rect(self._hwnd)
        except (pywintypes.error, OSError, ValueError):
            return self._anchor()
        margin = min(round(12 * self._scale_at(point)), width // 3, height // 3)
        left, top = x + margin, y + margin
        right, bottom = x + width - margin - 1, y + height - margin - 1
        px = max(left, min(right, point[0]))
        py = max(top, min(bottom, point[1]))
        candidates = {(left, py), (right, py), (px, top), (px, bottom)}
        for i in range(9):
            a = left + round((right - left) * i / 8)
            b = top + round((bottom - top) * i / 8)
            candidates.update(((a, top), (a, bottom), (left, b), (right, b)))
        for pt in sorted(candidates, key=lambda pair: math.dist(pair, point)):
            if (not self._layout or self._layout.at(*pt)) and self._visible_at(*pt):
                self._dock = pt
                return pt
        return self._anchor()

    def hold(self, active: bool):
        """Keep the pointer visible while a task runs. Repeated state updates are harmless."""
        self._refresh_layout()
        if self._managed and not self._layout:
            return
        if self._held == active:
            return
        self._held = active
        if active:
            if not self._timer.isActive():
                self._target([self._anchor()], "move", 0, 0.0)
            return
        self._until = max(time.perf_counter(), self._began + self._flight + self._duration) + 2.0

    def aim(self, x: int, y: int, action: str, hwnd: int = 0):
        """Animate toward a screen pixel and return travel seconds for the action scheduler."""
        return self._target([(round(x), round(y))], action, hwnd, 0.0)

    def trace(self, points, hwnd=0, duration=0.45):
        """Animate a polyline at constant arc speed. Coordinates are physical, duration in seconds."""
        path = []
        for x, y in points:
            point = (round(x), round(y))
            if not path or point != path[-1]:
                path.append(point)
        if path:
            return self._target(
                path, "stroke", hwnd, max(0.016, float(duration)) if len(path) > 1 else 0.0
            )
        return 0.0

    def _target(self, path, action, hwnd, duration):
        self._refresh_layout()
        if self._managed and not self._layout:
            return 0.0
        if self._layout and not self._layout.at(*path[-1]):
            self.hide()
            return 0.0
        now = time.perf_counter()
        hwnd = int(hwnd or 0)
        elapsed = now - self._began
        tracking = (
            self._path and self._precise is not None and self._return is None and not self._docked
        )
        moving = tracking and elapsed < self._flight + self._duration
        if moving and len(path) == 1 and self._path == path and self._hwnd == hwnd:
            self._action = action
            if action in _CLICK:
                self._tap_at = self._began + self._flight
            return max(0.0, self._flight - elapsed)

        # Sample the active curve at the time of the command, not its last rendered
        # frame. Carry forward its velocity, with a cap for very sharp reversals.
        start = self._sample(elapsed) if tracking else self._precise or self._anchor()
        dx, dy = path[0][0] - start[0], path[0][1] - start[1]
        distance = math.hypot(dx, dy)
        ratio = self._scale_at(path[0])
        travel = flight_seconds(distance, ratio)
        tangent = (0.7 * dx, 0.7 * dy)
        if moving and elapsed > 0.0001:
            dt = min(0.001, elapsed)
            prev = self._sample(elapsed - dt)
            vx, vy = ((a - b) * travel / dt for a, b in zip(start, prev, strict=True))
            tangent = _carry(dx, dy, vx, vy, ratio)
        if action in _CLICK:
            self._tap_at = now + travel
        elif self._hwnd != hwnd or self._path != path:
            self._tap_at = None
        self._start = start
        self._end = path[0]
        self._tangent = tangent
        self._flight = travel
        self._hwnd = hwnd
        self._path = path
        self._duration = duration
        self._lengths = [0.0]
        for a, b in zip(path[:-1], path[1:], strict=True):
            self._lengths.append(self._lengths[-1] + math.dist(a, b))
        self._action = action
        self._dock = self._return = self._park = None
        self._next_check = 0.0
        self._began = now
        self._until = now + travel + duration + 2.0
        if not self._timer.isActive():
            self._timer.start(_ACTIVE_MS)
        self._tick()
        return travel

    def _sample(self, elapsed):
        if 0 <= elapsed < self._flight:
            t = elapsed / self._flight
            u = _smooth(t)
            v = t * (1 - t) ** 2
            return tuple(
                a + (b - a) * u + c * v
                for a, b, c in zip(self._start, self._end, self._tangent, strict=True)
            )
        if not self._duration or elapsed >= self._flight + self._duration:
            return self._path[-1]
        distance = (elapsed - self._flight) / self._duration * self._lengths[-1]
        right = min(len(self._path) - 1, bisect_right(self._lengths, distance))
        left = right - 1
        u = (distance - self._lengths[left]) / (self._lengths[right] - self._lengths[left])
        return tuple(a + (b - a) * u for a, b in zip(self._path[left], self._path[right], strict=True))

    def _locate(self, x, y):
        layout = displays.current()
        if layout:
            screen = layout.at(x, y)
            if not screen:
                return False
            if not self._display or screen.handle != self._display.handle:
                self._flip_x = self._flip_y = 1
            self._display = screen
            _, _, right, bottom = screen.bounds
        elif self._managed:
            return False
        elif self._native:
            self._display = None
            with _physical():
                monitor = win32api.MonitorFromPoint((x, y), wc.MONITOR_DEFAULTTONULL)
                if monitor is None:
                    return False
                _, _, right, bottom = win32api.GetMonitorInfo(monitor)["Monitor"]
        else:
            return True
        if self._native:
            self._move_native(x, y)
        ratio = self._display.scale if self._display else self.devicePixelRatioF()
        # Hysteresis prevents repeated flips when target coordinates vary by one pixel.
        self._flip_x = -1 if right - x < (14 if self._flip_x < 0 else 6) * ratio else 1
        self._flip_y = -1 if bottom - y < (14 if self._flip_y < 0 else 6) * ratio else 1
        return True

    def _move_native(self, x, y):
        with _physical():
            handle = int(self.winId())
            # Qt may acknowledge WM_DPICHANGED after the first move. Give Win32
            # the correct physical footprint immediately so the old size cannot
            # strand the window on the previous screen near the boundary.
            for _ in range(2):
                qt_ratio = self.devicePixelRatioF()
                ratio = self._display.scale if self._display else qt_ratio
                half = round(_TIP * ratio)
                flags = _PLACE | (wc.SWP_NOZORDER if self.isVisible() else 0)
                side = 0
                if not math.isclose(ratio, qt_ratio, abs_tol=0.001):
                    flags &= ~wc.SWP_NOSIZE
                    side = round(2 * _TIP * ratio)
                win32gui.SetWindowPos(handle, wc.HWND_TOPMOST, x - half, y - half, side, side, flags)
                if qt_ratio == self.devicePixelRatioF():
                    break

    def _tick(self):
        if self._refresh_layout():
            return
        now = time.perf_counter()
        if not self._path or (not self._held and now >= self._until):
            self.hide()
            return
        elapsed = now - self._began
        landed = elapsed - self._flight - self._duration
        try:
            point = self._sample(elapsed)
            destination = self._end if elapsed < self._flight else tuple(round(v) for v in point)
            # An obstruction changes the glyph to a dot immediately. Animate the
            # displacement to its safe parking spot instead of flashing there.
            docked = not self._visible_at(*destination)
            if docked:
                point = self._edge(destination, now)
                self._tap_at = None
            if self._precise is not None and (self._docked != docked or docked and self._park != point):
                distance = math.dist(self._precise, point)
                travel = flight_seconds(distance, self._scale_at(point))
                began = max(self._began, self._last_tick or now) if docked else now
                self._return = (began, self._precise, travel) if travel else None
            self._docked = docked
            self._park = point if docked else None
            self._last_tick = now
            if self._return:
                began, start, duration = self._return
                u = _smooth((now - began) / duration)
                if u < 1:
                    point = tuple(a + (b - a) * u for a, b in zip(start, point, strict=True))
                    landed = -1.0
                else:
                    self._return = None
            pixel = tuple(round(v) for v in point)
            previous = self._pos, self._precise
            # Set the new tip before Win32 can synchronously request a repaint.
            self._pos = pixel
            self._precise = point
            if (previous[0] != pixel or not self.isVisible()) and not self._locate(*pixel):
                # Keep the last valid frame while crossing a gap between monitors.
                self._pos, self._precise = previous
                if landed >= 0:
                    super().hide()
                elif self._timer.interval() != _ACTIVE_MS:
                    self._timer.setInterval(_ACTIVE_MS)
                return
            self._ring = landed
            self._wake = None
            if previous[1] is not None and landed < 0 and not self._docked and not self._return:
                scale = max(0.5, self._scale_at(point))
                self._wake = tuple((a - b) / scale for a, b in zip(previous[1], point, strict=True))
            self._tap_phase = -1.0 if self._tap_at is None else now - self._tap_at
            remaining = self._until - now
            self._opacity = 1.0 if self._held else _smooth(remaining / 0.30)
            ripple = 0 <= self._tap_phase < _RIPPLE_TIME
            if (
                self._return
                or (landed < 0 and not self._docked)
                or (not self._held and remaining < 0.40)
                or ripple
            ):
                interval = _next_frame(elapsed)
            else:
                interval = 40 if self._hwnd else 80
            if self._timer.interval() != interval:
                self._timer.setInterval(interval)
            if not self.isVisible():
                self.show()
                self._locate(*pixel)
            stamp = (
                point,
                self._action,
                self._docked,
                bool(self._return),
                self._wake,
                self._tap_phase if ripple else -1,
                self._opacity,
                0 <= landed < 0.9,
            )
            if stamp != self._paint_stamp:
                self._paint_stamp = stamp
                self.update()
        except (pywintypes.error, OSError, ValueError):
            # Losing a monitor or window must never disrupt the action loop.
            self.hide()

    def hide(self):
        self._timer.stop()
        self._held = self._docked = False
        self._path = []
        self._pos = self._precise = self._dock = self._park = self._return = None
        self._last_tick = self._tap_at = None
        self._wake = self._paint_stamp = None
        self._tap_phase = -1.0
        self._hwnd = 0
        super().hide()

    def closeEvent(self, event):
        self._timer.stop()
        super().closeEvent(event)

    def _hotspot(self, left, top, qt_ratio):
        # The backing device reports the Qt ratio. The artwork belongs to the
        # monitor containing the physical tip, even while Qt still reports the old DPI.
        tip = QPointF((self._precise[0] - left) / qt_ratio, (self._precise[1] - top) / qt_ratio)
        return tip, self._display.scale / qt_ratio if self._display else 1.0

    def paintEvent(self, event):
        if self._pos is None or self._layout is not displays.current():
            return
        # Windows can snap a Qt layered window by a pixel at 125% or 150% DPI.
        # Position the arrow tip against the actual native origin after that rounding.
        try:
            if self._native:
                with _physical():
                    left, top, _, _ = win32gui.GetWindowRect(int(self.winId()))
            else:
                ratio = self.devicePixelRatioF()
                left, top = self._pos[0] - round(_TIP * ratio), self._pos[1] - round(_TIP * ratio)
        except (pywintypes.error, OSError):
            return
        ratio = self.devicePixelRatioF()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setOpacity(self._opacity)
        tip, scale = self._hotspot(left, top, ratio)
        parked = self._docked or self._return is not None
        action = "dock" if parked else self._action if self._ring < 0.9 else "move"
        if not parked:
            _feedback(p, tip, scale, self._tap_phase, self._wake)
        draw_pointer(
            p,
            tip,
            self._ring,
            action,
            flip_x=self._flip_x < 0,
            flip_y=self._flip_y < 0,
            scale=scale if parked else scale * 1.10,
            tap_phase=self._tap_phase,
        )
        p.end()
