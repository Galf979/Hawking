"""One immutable physical-pixel display map, initialized by Qt before the island.

The GUI thread publishes a complete map in one assignment. Workers use Win32
physical pixels; only placement of Qt widgets uses device-independent units.
"""

from dataclasses import dataclass

import pywintypes
import win32api
from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtGui import QGuiApplication


@dataclass(frozen=True)
class Display:
    handle: int
    bounds: tuple
    work: tuple
    scale: float
    qt_origin: tuple
    primary: bool = False

    def to_qt(self, x, y):
        return (
            self.qt_origin[0] + round((x - self.bounds[0]) / self.scale),
            self.qt_origin[1] + round((y - self.bounds[1]) / self.scale),
        )

    def physical(self, x, y):
        return (
            self.bounds[0] + round((x - self.qt_origin[0]) * self.scale),
            self.bounds[1] + round((y - self.qt_origin[1]) * self.scale),
        )

    def contains(self, x, y):
        left, top, right, bottom = self.bounds
        return left <= x < right and top <= y < bottom


@dataclass(frozen=True)
class Layout:
    revision: int
    displays: tuple[Display, ...]
    virtual: tuple

    @property
    def primary(self):
        return next((d for d in self.displays if d.primary), self.displays[0])

    def at(self, x, y):
        return next((d for d in self.displays if d.contains(x, y)), None)

    def by_handle(self, h):
        return next((d for d in self.displays if d.handle == int(h)), None)

    def for_rect(self, rect):
        x, y, w, h = rect

        def area(display):
            lft, up, r, b = display.bounds
            return max(0, min(x + w, r) - max(lft, x)) * max(0, min(y + h, b) - max(up, y))

        display = max(self.displays, key=area)
        return display if area(display) else None


def build(monitors, version=1):
    displays = tuple(sorted(monitors, key=lambda m: m.handle))
    if not displays or any(
        d.scale <= 0 or d.bounds[0] >= d.bounds[2] or d.bounds[1] >= d.bounds[3] for d in displays
    ):
        raise ValueError("没有可用的显示器布局")
    x = min(d.bounds[0] for d in displays)
    y = min(d.bounds[1] for d in displays)
    width = max(d.bounds[2] for d in displays) - x
    height = max(d.bounds[3] for d in displays) - y
    return Layout(version, displays, (x, y, width, height))


_layout = None
_changing = False


def current():
    return _layout


def usable(version):
    return not _changing and version == revision()


def revision():
    data = _layout
    return data.revision if data is not None else 0


def _enumerate(app):
    from .native import _physical

    screens = {s.name().casefold(): s for s in app.screens()}
    monitors = []
    with _physical():
        for handle, _, _ in win32api.EnumDisplayMonitors():
            info = win32api.GetMonitorInfo(handle)
            screen = screens.get(info["Device"].casefold())
            if screen is None:
                raise ValueError("正在切换显示器配置")
            rect = screen.geometry()
            scale = float(screen.devicePixelRatio())
            x, y, r, b = info["Monitor"]
            if abs(rect.width() * scale - (r - x)) > 3 or abs(rect.height() * scale - (b - y)) > 3:
                raise ValueError("等待 Windows 和 Qt 的缩放信息同步")
            monitors.append(
                Display(
                    int(handle),
                    tuple(info["Monitor"]),
                    tuple(info["Work"]),
                    scale,
                    (rect.x(), rect.y()),
                    bool(info["Flags"] & 1),
                )
            )
    return monitors


class DisplayWatch(QObject):
    changed = Signal()

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.attached = set()
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.refresh)
        self.retries = 0
        for signal in (app.screenAdded, app.screenRemoved, app.primaryScreenChanged):
            signal.connect(self.schedule)
        self.refresh()

    def schedule(self, *_):
        self.retries = 0
        # Invalidate immediately, then coalesce the burst of screen/DPI signals.
        self.publish(None)
        self.timer.start(50)

    def publish(self, new):
        global _layout, _changing
        _changing = new is None
        if new is None:
            if _layout is None:
                return
            self.serial = _layout.revision
        else:
            self.serial = new.revision
        _layout = new
        self.changed.emit()

    def refresh(self):
        for screen in self.app.screens():
            if screen not in self.attached:
                for event in (
                    screen.geometryChanged,
                    screen.availableGeometryChanged,
                    screen.logicalDotsPerInchChanged,
                    screen.physicalDotsPerInchChanged,
                    screen.virtualGeometryChanged,
                    screen.orientationChanged,
                ):
                    event.connect(self.schedule)
                self.attached.add(screen)
        self.attached.intersection_update(self.app.screens())
        try:
            monitors = _enumerate(self.app)
            self.publish(build(monitors, getattr(self, "serial", revision()) + 1))
            self.retries = 0
        except (OSError, RuntimeError, ValueError, pywintypes.error):
            self.publish(None)
            if self.retries < 8:
                self.retries += 1
                self.timer.start(120)
            else:
                # No Qt/Win32 match after a mode switch. Native reads remain
                # possible, but never reuse positions from before the event.
                global _changing
                _changing = False


def install(app):
    if not isinstance(app, QGuiApplication) or app.platformName() != "windows":
        return None
    if not hasattr(app, "_galf_displays"):
        app._galf_displays = DisplayWatch(app)
    return app._galf_displays
