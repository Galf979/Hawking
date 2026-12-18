"""Short foreground pointer actions on one previously authenticated physical window.

No activation, cursor restoration, hooks or background input fallback. The owner
supplies the live-view check and cancellation fence on its serial worker.
"""

import math
import time
from ctypes import wintypes as W
from time import perf_counter

import pywintypes
import win32api
import win32con as C
import win32process

from . import displays, native, window_ops
from .background import _polyline

_CHANGED = "目标窗口的身份、位置或前台状态已变化，未继续操作"
_BLOCKED = "实际落点被其他窗口遮挡，未继续操作"
_MOVED = "系统指针已偏离目标，未尝试移回"


def _near(a, b):
    """Within one pixel: SendInput's absolute coordinates can land a pixel off on a scaled
    display. A hand on the mouse moves it much further than that."""
    return a is not None and b is not None and abs(a[0] - b[0]) <= 1 and abs(a[1] - b[1]) <= 1
_BUTTON_KEYS = {"left": C.VK_LBUTTON, "right": C.VK_RBUTTON, "middle": C.VK_MBUTTON}
_WHEEL = ("scroll", "hscroll")
_MODIFIERS = {
    "ctrl": (C.VK_CONTROL, C.VK_LCONTROL),
    "shift": (C.VK_SHIFT, C.VK_LSHIFT),
    "alt": (C.VK_MENU, C.VK_LMENU),
}


def _held(ignore=None):
    # A transient boolean only. Do not install an input hook, decode or store keys.
    owned = ignore if isinstance(ignore, set) else {ignore}
    return any(key not in owned and win32api.GetAsyncKeyState(key) & 0x8000 for key in range(1, 255))


def _owner(point):
    leaf = native._at(W.POINT(*point))
    return win32process.GetWindowThreadProcessId(leaf)[1] if leaf else 0


def _pair(point):
    if (
        not isinstance(point, (tuple, list))
        or len(point) != 2
        or not all(type(n) is int for n in point)
    ):
        raise ValueError("物理坐标必须是两个整数")
    return tuple(point)


def _inside(rect, point):
    x, y, w, h = rect
    return x <= point[0] < x + w and y <= point[1] < y + h


def _motion(start, end, *, scale=1.0, dragging=False, wheel=False):
    """Travel in physical pixels with duration based on apparent distance."""
    if start == end:
        return
    dx, dy = end[0] - start[0], end[1] - start[1]
    distance = math.hypot(dx, dy) / max(0.5, scale)
    duration = min(0.120, 0.024 + math.sqrt(distance) * 0.0024)
    if dragging:
        duration = min(0.210, 0.055 + distance / 5600)
    elif wheel:
        duration *= 0.62
    count = max(3, math.ceil(duration * 100))
    previous = start
    previous_index = 0
    for index in range(1, count + 1):
        t = index / count
        curve = t * t * (3 - 2 * t)
        point = (start[0] + round(dx * curve), start[1] + round(dy * curve))
        if point != previous:
            yield point, duration * (index - previous_index) / count
            previous = point
            previous_index = index


def _pace(deadline):
    # Validation and Windows scheduling take time as well. Do not add that
    # cost again to every interpolated step of a long stroke.
    remaining = deadline - perf_counter()
    if remaining > 0:
        time.sleep(remaining)


def perform(
    io,
    win,
    rect,
    action,
    xy,
    *,
    button="left",
    count=1,
    end=None,
    steps=None,
    points=None,
    duration_ms=None,
    origin=None,
    modifiers=None,
    embedded=None,
    cancelled=lambda: False,
    check=None,
):
    """Run a single requested action. Successful delivery still needs a result check."""
    if action not in ("move", "hover", "click", "hold", "drag", "stroke", *_WHEEL):
        raise ValueError("不支持的指针动作")
    if (
        not isinstance(button, str)
        or button not in _BUTTON_KEYS
        or type(count) is not int
        or count not in (1, 2)
    ):
        raise ValueError("无效的鼠标按键或次数")
    if (action != "click" and count != 1) or (
        action in ("move", "hover", *_WHEEL) and button != "left"
    ):
        raise ValueError("无效的指针参数")
    if (
        (action == "drag") != (end is not None)
        or (action in _WHEEL) != (steps is not None)
        or (action == "stroke") != (points is not None)
    ):
        raise ValueError("请按操作提供终点或滚动格数")
    if action in _WHEEL and (type(steps) is not int or not 1 <= abs(steps) <= 20):
        raise ValueError("滚动范围为 1 至 20 格")
    if origin is not None:
        if action != "move":
            raise ValueError("只允许移动手势指定当前指针位置")
        origin = _pair(origin)
    if duration_ms is not None and (
        action not in ("hold", "hover", "stroke", "drag")
        or type(duration_ms) is not int
        or not 20 <= duration_ms <= 1800
    ):
        raise ValueError("手势时长为 20 至 1800 毫秒")
    if modifiers is not None and (
        action not in ("click", "hold", "drag", "stroke")
        or modifiers not in ("ctrl", "shift", "alt", "ctrl+shift")
    ):
        raise ValueError("无效的修饰键组合")
    if (
        not isinstance(win, dict)
        or not isinstance(rect, (tuple, list))
        or len(rect) != 4
        or not all(type(n) is int for n in rect)
    ):
        raise ValueError(_CHANGED)
    xy = _pair(xy)
    end = _pair(end) if end is not None else None
    if (
        not _inside(rect, xy)
        or (end is not None and not _inside(rect, end))
        or (origin is not None and not _inside(rect, origin))
    ):
        raise ValueError(_CHANGED)
    stroke_pts = None
    if points is not None:
        if not isinstance(points, (list, tuple)) or not 2 <= len(points) <= 1024:
            raise ValueError("连续笔迹需要 2 至 1024 个坐标点")
        stroke_pts = tuple(_pair(pt) for pt in points)
        if stroke_pts[0] != xy or len(set(stroke_pts)) < 2:
            raise ValueError("笔迹起点不一致或没有可绘制的线段")
        if not all(_inside(rect, pt) for pt in stroke_pts):
            raise ValueError("笔迹超出原窗口")
    if end == xy:
        raise ValueError("拖动起点和终点不能相同")
    if cancelled():
        raise InterruptedError("指针动作已取消")
    with native._physical():
        _perform(
            io,
            dict(win),
            tuple(rect),
            action,
            xy,
            button,
            count,
            end,
            steps,
            cancelled,
            check,
            stroke_pts,
            origin,
            duration_ms,
            modifiers,
            embedded,
        )


def _perform(
    io,
    win,
    rect,
    action,
    xy,
    button,
    count,
    end,
    steps,
    cancelled,
    check,
    stroke_pts=None,
    origin=None,
    duration_ms=None,
    modifiers=None,
    embedded=None,
):
    identity = window_ops._identify(win)
    hwnd = identity.hwnd
    version = displays.revision()
    layout = getattr(displays, "current", lambda: None)()
    device = native.NativeDesktop()
    device.cancelled = lambda: cancelled() or not displays.usable(version)
    held = None
    pressed = []
    delivered = False
    duration = duration_ms / 1000 if duration_ms else None

    def owned(point):
        if io.window_at(*point) != hwnd:
            return False
        pid = _owner(point)
        if pid == identity.pid:
            return embedded is None or embedded.host_hit(point)
        return bool(pid and embedded is not None and embedded.permits(point, pid))

    def guard(point, cursor=None, *, transit=False):
        if device.cancelled():
            raise InterruptedError("指针操作已取消或显示布局变化")
        if (
            io.target != hwnd
            or io.foreground() != hwnd
            or getattr(io, "_created", None) != identity.created
            or io.window_rect(hwnd) != rect
            or (not transit and not _inside(rect, point))
        ):
            raise ValueError(_CHANGED)
        current = io.window_info(hwnd)
        if (
            not current
            or current.get("title") != win.get("title")
            or window_ops._identify(current) != identity
        ):
            raise ValueError(_CHANGED)
        # Mapping also rejects gaps between monitors; it emits no input.
        move = device._point(*point)
        if not transit and not owned(point):
            raise ValueError(_BLOCKED)
        if io.target != hwnd or io.foreground() != hwnd:
            raise ValueError(_CHANGED)
        ignored = {held}
        for name in pressed:
            ignored.update(_MODIFIERS[name])
        if _held(ignored):
            raise InterruptedError("检测到仍有按键或鼠标键按下，已停止本次操作")
        if cursor is not None and not _near(win32api.GetCursorPos(), cursor):
            raise ValueError(_MOVED)
        if device.cancelled():
            raise InterruptedError("指针动作已取消")
        return move

    def verify(cursor):
        guard(xy, cursor)
        if check is not None and check() is False:
            raise ValueError("画面变化，未执行原指令")
        # The callback can take time. Check again immediately before SendInput.
        guard(xy, cursor)

    def advance(point, previous, *, transit=False):
        move = guard(point, previous, transit=transit)
        device._emit(move)
        # The OS can acknowledge SendInput before updating the cursor. Wait
        # only for our own destination, never issue a corrective second move.
        for _ in range(4):
            actual = win32api.GetCursorPos()
            if _near(actual, point):
                return
            if not _near(actual, previous):
                raise ValueError(_MOVED)
            time.sleep(0.002)
        if not _near(win32api.GetCursorPos(), point):
            raise ValueError(_MOVED)

    def glide(start, goal):
        previous = start
        screen = layout.at(*goal) if layout else None
        deadline = perf_counter()
        motions = list(
            _motion(
                start,
                goal,
                scale=screen.scale if screen else 1.0,
                dragging=held is not None,
                wheel=action in _WHEEL,
            )
        )
        factor = 1
        if held is not None and duration and motions:
            factor = duration / sum(delay for _, delay in motions)
        for point, delay in motions:
            transit = held is None and point != goal
            # Do not land in a monitor gap. An unpressed approach can skip
            # it, while a drag must be continuously valid.
            if transit and (not _inside(rect, point) or (layout and not layout.at(*point))):
                continue
            deadline += delay * factor
            if held is None:
                _pace(deadline)
            else:
                wait_until(deadline, previous)
            advance(point, previous, transit=transit)
            previous = point

    def wait_until(deadline, position):
        # Once DOWN is active, cancel within one short slice even during a long hold.
        remaining = max(0, deadline - perf_counter())
        if remaining > 0.016:
            count = math.ceil(remaining / 0.016)
            for i in range(1, count):
                _pace(deadline - remaining * (count - i) / count)
                guard(position, position)
        _pace(deadline)

    try:
        start = win32api.GetCursorPos()
        if origin is not None:
            if start != origin:
                raise ValueError(_MOVED)
            guard(origin, start)
        verify(start)
        if end is not None:
            guard(end, start)
        path = _polyline(stroke_pts or (xy, end)) if stroke_pts or end else ()
        if path:
            # Preflight every six pixels before button-down. Ownership of every
            # emitted point is checked again while holding the button.
            for i, point in enumerate(path):
                if i % 12 == 0 and device.cancelled():
                    raise InterruptedError("指针操作已取消")
                if layout and not layout.at(*point):
                    raise ValueError(_BLOCKED)
                if not owned(point):
                    raise ValueError(_BLOCKED)
        glide(start, xy)
        if action == "move":
            verify(xy)
            return
        if action == "hover":
            guard(xy, xy)
            wait_until(perf_counter() + (duration or 0.45), xy)
            guard(xy, xy)
            return
        down, up = native._BUTTONS[button]
        for index in range(count):
            if index:
                wait_until(perf_counter() + 0.045, xy)
            if end is not None:
                guard(end, xy)
            verify(xy)
            if not index and modifiers:
                for name in modifiers.split("+"):
                    guard(xy, xy)
                    device._emit(native._key(_MODIFIERS[name][0]))
                    pressed.append(name)
                guard(xy, xy)
            delivered = True
            if action in _WHEEL:
                # Positive WM_MOUSEHWHEEL values turn right, positive WHEEL values turn up.
                horizontal = action == "hscroll"
                flag = getattr(C, "MOUSEEVENTF_HWHEEL", 0x1000) if horizontal else C.MOUSEEVENTF_WHEEL
                device._emit(native._mouse(flag, data=(120 if horizontal else -120) * steps))
            elif action == "click":
                # One inseparable down/up pair. NativeDesktop closes a partial
                # SendInput pair; a second click gets its own fresh guard.
                device._emit(native._mouse(down), native._mouse(up))
            else:
                device._emit(native._mouse(down))
                try:
                    held = _BUTTON_KEYS[button]
                    if action == "hold":
                        wait_until(perf_counter() + (duration or 0.6), xy)
                        guard(xy, xy)
                        continue
                    if action == "stroke":
                        deadline = perf_counter()
                        previous = xy
                        total = sum(math.dist(a, b) for a, b in zip(path, path[1:], strict=False))
                        for point in path[1:]:
                            monitor = layout.at(*point) if layout else None
                            scale = monitor.scale if monitor else 1.0
                            rate = duration / total if duration else 1 / (2800 * scale)
                            deadline += math.dist(previous, point) * rate
                            wait_until(deadline, previous)
                            advance(point, previous)
                            previous = point
                    else:
                        glide(xy, end)
                    guard(path[-1], path[-1])
                finally:
                    device._emit(native._mouse(up), release=True)
    except InterruptedError:
        raise
    except (ValueError, OSError, pywintypes.error) as error:
        if delivered or pressed:
            raise InterruptedError("指针操作可能已生效，剩余动作已停止，未重发") from error
        if isinstance(error, ValueError):
            raise
        raise ValueError("系统未能核验指针位置，已停止本次操作") from error
    finally:
        try:
            failed = False
            while pressed:
                key = _MODIFIERS[pressed.pop()][0]
                try:
                    device._emit(native._key(key, flags=C.KEYEVENTF_KEYUP), release=True)
                except (OSError, ValueError, pywintypes.error):
                    failed = True
            if failed:
                raise InterruptedError("Windows 未确认修饰键释放，已停止本次操作。")
        finally:
            device.close()
