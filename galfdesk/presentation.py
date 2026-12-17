"""One explicitly requested foreground transition on an already resolved Windows HWND."""

import asyncio
import re
import threading
import time

import pywintypes
import win32api
import win32con as C
import win32gui as gui

from . import accessibility
from . import window_ops as w
from .native import _foreground, _restore

_POLITE = re.compile(r"^(?:(?:请你|请|麻烦你|麻烦|帮我|给我|现在|你先|先|立刻|马上|再|把|将)[，,]*)+")
_EXCLUDE = re.compile(
    r"[?？;；]|别|不|勿|禁止|取消|怎么|如何|是否|能否|可以|如果|假如|吗|么|"
    r"置顶|永远|永久|一直|始终|保持|常驻|固定|锁定|钉住|并且|然后|接着|顺便"
)
_TO_FRONT = (
    r"(?:(?:移动|移|挪动|挪|调|切换|切|拉|放|拿|提|带|搬|展示|显示|置|转)"
    r"(?:到|至|在|于)?(?:那个|这个)?(?:屏幕)?(?:最上层|最上面|最前面|最前方|最前边|最前|前面|前方|前边|前台)(?:来|显示)?"
    r"|前置|置前|在前台显示|显示出来|调出来|切出来|提到最上面|激活)"
)
_PREFIX = re.compile(rf"^(?:{_TO_FRONT}|切换到|切换至|切换回|切到|切回|显示|调出|唤起|展示)(?:一下)?")
_SUFFIX = re.compile(rf"(?:给我|帮我|给)?{_TO_FRONT}$")
_SUBJECT = re.compile(w._SUBJECT)
_REF = re.compile(r"(?:它|这一个|那一个|这个|那个|刚才的|刚打开的|刚刚打开的)(?:窗口)?")


def parse_present(text: str) -> str | None:
    """A canonical application name, '' for an implicit target, or None for other tasks."""
    if not isinstance(text, str) or not text.isprintable() or not 1 <= len(text) <= 100:
        return None
    s = "".join(text.casefold().split()).strip("。.!！,，")
    if not s or _EXCLUDE.search(s):
        return None
    s = _POLITE.sub("", s)
    s = re.sub(r"(?:一下|啊|呀|吧|呗|啦|哈)$", "", s)
    if re.fullmatch(_TO_FRONT, s) and s != "激活":
        return ""
    if suffix := _SUFFIX.search(s):
        target = s[: suffix.start()]
    elif prefix := _PREFIX.match(s):
        target = s[prefix.end() :]
    else:
        return None
    target = re.sub(r"^(?:你|我)(?=刚)", "", target)
    target = re.sub(r"^(刚才|刚刚|刚|之前)(?:你|我)(?=打开的)", r"\1", target)
    if _REF.fullmatch(target):
        return ""
    subject = _SUBJECT.fullmatch(target)
    if not subject or not (subject["app"] or target.endswith("窗口")):
        return None
    return w._app_name(subject["app"])


# HWND_TOP changes order only in the ordinary window band, never HWND_TOPMOST.
_FLAGS = C.SWP_NOMOVE | C.SWP_NOSIZE | C.SWP_NOACTIVATE | C.SWP_NOOWNERZORDER | C.SWP_ASYNCWINDOWPOS


def _in_front(io, hwnd, state):
    """Check actual visible surface ownership in physical pixels, without reading any pixel."""
    if state.minimized or not state.visible:
        return False
    x1, y1, x2, y2 = state.visible
    lft, top, right, bottom = state.work
    left, up, xmax, ymax = max(lft, x1), max(top, y1), min(right, x2), min(bottom, y2)
    if (
        xmax - left < 16
        or ymax - up < 16
        or (xmax - left) * (ymax - up)
        < 0.4 * min((x2 - x1) * (y2 - y1), (right - lft) * (bottom - top))
    ):
        return False

    def hit(fx, fy):
        return io.window_at(left + (xmax - left) * fx // 6, up + (ymax - up) * fy // 6) == hwnd

    # Include the margins, not just the center of a partially hidden window.
    # A small overlay is tolerable, but an entire obscured side is not.
    return (
        hit(3, 3)
        and sum(hit(fx, fy) for fx in (1, 3, 5) for fy in (1, 3, 5) if (fx, fy) != (3, 3)) >= 6
    )


def _check_target(io, win, identity):
    hwnd = identity.hwnd
    info = io.window_info(hwnd)
    if w._identify(info) != identity or not w._same_document(win, info, identity):
        raise ValueError("目标窗口或工作簿已变更，已停止切换")
    if getattr(io, "target", 0) == hwnd and getattr(io, "_created", None) not in (
        None,
        identity.created,
    ):
        raise ValueError("原窗口已被替换，未切换应用")
    if identity.exe in {"chrome.exe", "msedge.exe"} and w.system_browser._SENSITIVE.search(
        info.get("title", "")
    ):
        raise ValueError("该浏览器窗口涉及受保护内容，已停止切换")


def _status(io, hwnd):
    if not _in_front(io, hwnd, w._read(io, hwnd)):
        return None
    return "active" if io.foreground() == hwnd else "visible"


def visibility(io, win) -> str | None:
    """Read-only verification for a previously selected target. Never change focus."""
    try:
        identity = w._identify(win)
        _check_target(io, win, identity)
        result = _status(io, identity.hwnd)
        _check_target(io, win, identity)
        return result
    except (ValueError, OSError, pywintypes.error, KeyError):
        return None


def _request_focus(hwnd, pid, check):
    """Explicit presentation only. Never focus a child field or another window."""

    def focus(api, lib):
        element = api.ElementFromHandle(hwnd)
        if (
            element
            and element.CurrentProcessId == pid
            and element.CurrentNativeWindowHandle == hwnd
            and element.CurrentIsEnabled
            and not element.CurrentIsOffscreen
            and not element.CurrentIsPassword
        ):
            check()
            element.SetFocus()

    try:
        accessibility._query(focus)
    except (accessibility.comtypes.COMError, OSError):
        pass


def _present(io, win, cancelled):
    def guard():
        if cancelled():
            raise asyncio.CancelledError

    guard()
    identity = w._identify(win)
    hwnd = identity.hwnd

    def check():
        guard()
        _check_target(io, win, identity)
        guard()

    def observe():
        check()
        return _status(io, hwnd)

    check()
    if w.is_minimized(win):
        guard()
        _restore(hwnd, C.SW_RESTORE)
        until = time.monotonic() + 1.1
        while w.is_minimized(win):
            check()
            if time.monotonic() >= until:
                raise ValueError("目标仍处于最小化状态，未能还原")
            time.sleep(0.035)
    check()
    prior = io.foreground()
    stamp = win32api.GetLastInputInfo()
    if io.foreground() != hwnd:
        guard()
        _foreground(hwnd)

    deadline = time.monotonic() + 1.1
    raised = False
    focused = False
    last = None
    while True:
        result = observe()
        if result and result == last:
            check()
            return result
        if not result and not raised:
            check()
            if io.foreground() not in (prior, hwnd) or win32api.GetLastInputInfo() != stamp:
                raise ValueError("你正在操作其他窗口，已停止调整窗口层级")
            if not gui.GetWindowLong(hwnd, C.GWL_EXSTYLE) & C.WS_EX_TOPMOST:
                guard()
                gui.SetWindowPos(hwnd, C.HWND_TOP, 0, 0, 0, 0, _FLAGS)
            raised = True
        elif not result and raised and not focused:
            focused = True

            def still_requested():
                check()
                if io.foreground() not in (prior, hwnd) or win32api.GetLastInputInfo() != stamp:
                    raise ValueError("你正在操作其他窗口，未再次切换焦点")

            if io.foreground() == prior and prior != hwnd and win32api.GetLastInputInfo() == stamp:
                _request_focus(hwnd, identity.pid, still_requested)
        if time.monotonic() >= deadline:
            raise ValueError("没有确认目标窗口已显示到前面，请手动切换")
        last = result
        time.sleep(0.04)


async def present_window(io, win, *, cancelled=lambda: False) -> str:
    """Present one selected window once. Never launch, send input or switch targets."""
    if not isinstance(win, dict) or not win:
        raise ValueError("未找到需要显示的窗口")
    if cancelled():
        raise asyncio.CancelledError
    abort = threading.Event()
    loop = asyncio.get_running_loop()

    def stale():
        return abort.is_set() or cancelled()

    try:
        async with w._LOCKS.setdefault(loop, asyncio.Lock()):
            return await asyncio.to_thread(_present, io, win.copy(), stale)
    except asyncio.CancelledError:
        abort.set()
        raise
    except (OSError, pywintypes.error, KeyError) as exc:
        raise ValueError("Windows 未能确认目标窗口状态，未再次请求切换") from exc
