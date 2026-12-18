"""Resolve existing windows; apply one state change and verify it on the same HWND.

All coordinates are physical screen pixels. No activation, global keyboard input,
cursor movement, application launch or fallback to a different window.
"""

import asyncio
import ctypes
import os
import re
import threading
import time
from ctypes import wintypes as W
from dataclasses import dataclass
from weakref import WeakKeyDictionary

import pywintypes
import win32api
import win32con as C
import win32gui as gui
import win32process

from . import launcher, system_browser
from .background import _birth, _send_to
from .contract import contains_key
from .desktop_screen import SHELL, protected
from .native import _bind, _dwm, _physical, _user

_zoomed = _bind(_user, "IsZoomed", W.BOOL, W.HWND)
_COMMAND = {"maximize": C.SC_MAXIMIZE, "minimize": C.SC_MINIMIZE, "restore": C.SC_RESTORE}
_FLAGS = C.SWP_NOZORDER | C.SWP_NOOWNERZORDER | C.SWP_NOACTIVATE | C.SWP_ASYNCWINDOWPOS
_LOCKS = WeakKeyDictionary()
_ACTIONS = {
    "maximize": r"(?:最大化|放大(?:到最大|至最大|一点)?|调到最大|开到最大|铺满屏幕|占满屏幕|拉满|拉到最大|变大)",
    "restore": r"(?:还原|恢复|恢复到|还原到)(?:正常(?:大小)?|默认大小|原(?:来|先)(?:的)?(?:大小|尺寸)?|原状)?|取消最大化|退出最大化",
    "minimize": r"最小化|缩到最小|缩小到最小|收到任务栏|缩到任务栏",
    "left": r"(?:靠|放到|放在|放|移到|挪到|贴到|贴|在|向)?(?:屏幕)?左(?:侧|边|半边|半屏|半部分|半个屏幕|边一半)?(?:分屏|停靠|靠齐)?",
    "right": r"(?:靠|放到|放在|放|移到|挪到|贴到|贴|在|向)?(?:屏幕)?右(?:侧|边|半边|半屏|半部分|半个屏幕|边一半)?(?:分屏|停靠|靠齐)?",
}
_NAMES = {
    "".join(label.split()).casefold(): launcher.canonical_name(label)
    for label in launcher.app_aliases()
}
_NAMES.update(
    {
        "系统计算器": "计算器",
        "微软计算器": "计算器",
        "wps.exe": "WPS",
        "wpscenter.exe": "WPS",
        "et.exe": "WPS表格",
        "wpspreadsheets": "WPS表格",
        "wpspreadsheet": "WPS表格",
        "wpsspreadsheets": "WPS表格",
        "wpsspreadsheet": "WPS表格",
        "wpsofficespreadsheets": "WPS表格",
        "wpsoffice表格": "WPS表格",
        "wps电子表格": "WPS表格",
        "wpp.exe": "WPS演示",
    }
)
_SHEET_TITLE = re.compile(
    r"\.(?:xls[xmb]?|et|ett|csv|ods)\b|工作簿|WPSpreadsheets?\b|WPS\s*(?:Office\s*)?(?:表格|Spreadsheets?\b)",
    re.I,
)
_OTHER_TITLE = re.compile(
    r"\.(?:docx?|wps|pdf|pptx?|dps)\b|WPS\s*(?:文字|演示|Writer|Presentation)", re.I
)
_APP_PATTERN = "|".join(re.escape(name) for name in sorted(_NAMES, key=len, reverse=True))
_SUBJECT = (
    r"(?:刚才|刚刚|之前|刚)?(?:打开的|选中的|操作的|的)?(?:目前|当前|这个|那个|我的)?"
    r"(?P<app>(?:(?:google|谷歌)?chrome|(?:microsoft|微软)?edge|谷歌|微软|默认|系统)?浏览器"
    rf"|(?:google|谷歌)?chrome|(?:microsoft|微软)?edge|{_APP_PATTERN}|窗口)?(?:的)?(?:窗口)?"
)
_CLICK = r"(?:点击|点|单击|按下|按)(?:一下|下)?"
_BUTTON = re.compile(
    rf"(?:{_CLICK})?{_SUBJECT}(?:{_CLICK})?(?:的)?(?:右上角(?:的|那个|的那个)?)?"
    r"(?P<verb>最大化|最小化|还原)(?:的)?(?:按钮|按键|图标|键)?"
)
# A window that changed, closed, was disabled by its own modal dialog or is not a plain app
# window: recoverable by looking again. A protected or private window is a different refusal
# (the planner stops on it), so it must not share this wording.
_BAD = "目标窗口已变化或暂时不可操作，请重新观察"
_PROTECTED_WINDOW = "目标窗口受保护或含私密内容，未操作"


def _app_name(subject):
    if not subject or subject == "窗口":
        return ""
    if subject in _NAMES:
        return _NAMES[subject]
    if "chrome" in subject or "谷歌" in subject:
        return "chrome"
    if "edge" in subject or "微软" in subject:
        return "edge"
    return "浏览器"


def parse_window_command(text):
    """Parse only standalone, unambiguous window commands. Page zoom is separate."""
    if not isinstance(text, str) or not text.isprintable() or len(text) > 100:
        return None
    s = re.sub(r"\s+", "", text).lower().strip("。.!！,， ")
    s = re.sub(r"^(?:请你|请|麻烦|帮我|给我|现在|先|你|能否|把|将)+", "", s)
    s = re.sub(r"(?:一下|啊|吧|好吗|呀|呢|啦|了)$", "", s)
    button = _BUTTON.fullmatch(s)
    if button:
        action = {"最大化": "maximize", "最小化": "minimize", "还原": "restore"}[button["verb"]]
        return action, _app_name(button["app"])
    for action, verbs in _ACTIONS.items():
        verb = rf"(?:{verbs})"
        match = re.fullmatch(_SUBJECT + r"(?:给我|帮我|给|再)?" + verb, s) or re.fullmatch(
            verb + r"(?:一下)?" + _SUBJECT, s
        )
        if match:
            if action in ("left", "right") and s in ("左", "右", "左边", "右边"):
                return None
            return action, _app_name(match["app"])
    return None


@dataclass(frozen=True)
class _Identity:
    hwnd: int
    pid: int
    tid: int
    created: object
    cls: str
    exe: str


def _modal_dialog(h, pid, exe):
    """`h` is the modal dialog an application window opened (Save As, a confirmation): its
    owner is disabled, names `h` as its enabled popup, belongs to the same process and is
    itself an acceptable application window."""
    try:
        owner = gui.GetWindow(h, C.GW_OWNER)
        if (
            not owner
            or gui.IsWindowEnabled(owner)
            or gui.GetWindow(owner, 6) != h  # GW_ENABLEDPOPUP
            or win32process.GetWindowThreadProcessId(owner)[1] != pid
            or gui.GetWindow(owner, C.GW_OWNER)
        ):
            return False
        # The owner must pass the same checks a target does, apart from being disabled now.
        info = {"hwnd": owner, "pid": pid, "exe": exe, "title": gui.GetWindowText(owner)}
        return bool(_identify(info, modal_owner=True))
    except (ValueError, pywintypes.error):
        return False


def _identify(win, *, modal_owner=False):
    if not isinstance(win, dict):
        raise ValueError(_BAD)
    h, pid = win.get("hwnd"), win.get("pid")
    exe = str(win.get("exe") or "").casefold()
    title = win.get("title") or ""
    if protected(win) or contains_key(title) or launcher._PRIVATE.search(title):
        raise ValueError(_PROTECTED_WINDOW)
    if (
        type(h) is not int
        or h <= 0
        or type(pid) is not int
        or pid <= 0
        or pid == os.getpid()
        or not exe
        or SHELL.fullmatch(exe)
        or not gui.IsWindowVisible(h)
        or (not gui.IsWindowEnabled(h) and not modal_owner)
        or gui.GetAncestor(h, C.GA_ROOT) != h
        or (gui.GetWindow(h, C.GW_OWNER) and not _modal_dialog(h, pid, exe))
        or gui.GetWindowLong(h, C.GWL_EXSTYLE) & (C.WS_EX_TOOLWINDOW | C.WS_EX_NOACTIVATE)
    ):
        raise ValueError(_BAD)
    cloaked = ctypes.c_ulong()
    if _dwm(h, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0 and cloaked.value:
        raise ValueError(_BAD)
    tid, actual = win32process.GetWindowThreadProcessId(h)
    if actual != pid:
        raise ValueError(_BAD)
    cls = gui.GetClassName(h)
    if cls in {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "#32768"} or (
        cls == "#32770" and not _modal_dialog(h, pid, exe)
    ):
        raise ValueError(_BAD)
    return _Identity(h, pid, tid, _birth(pid), cls, exe)


def _family(app):
    if not isinstance(app, str):
        raise ValueError("请指定应用名称")
    key = "".join(app.split()).casefold()
    if key in {"", "当前窗口", "窗口", "当前", "这个窗口"}:
        return ""
    if key in {"browser", "浏览器", "系统浏览器", "默认浏览器", "网页"}:
        return "browser"
    if key in {"chrome.exe", "msedge.exe"}:
        return key
    if name := _NAMES.get(key.removesuffix("窗口")):
        return name
    try:
        return system_browser._choice(key)
    except ValueError:
        return launcher.canonical_name(app)


def _wps_sheet(win, ident):
    """Evidence of an active spreadsheet, independent of the suite's entry point."""
    title = win.get("title") or ""
    return (
        ident.exe in ("wps.exe", "et.exe")
        and not _OTHER_TITLE.search(title)
        and (
            ident.exe == "et.exe"
            or ident.cls.casefold() in ("xlmain", "wpspreadsheets", "wpsspreadsheets")
            or bool(_SHEET_TITLE.search(title))
        )
    )


def _same_document(before, current, ident):
    # A WPS tab switch can replace the active document without changing HWND or PID.
    if not _wps_sheet(before, ident):
        return True
    return _wps_sheet(current, ident) and (before.get("title") or "").strip(" *") == (
        current.get("title") or ""
    ).strip(" *")


def _matches(win, ident, family):
    if family in ("browser", "chrome.exe", "msedge.exe"):
        if ident.exe not in ("chrome.exe", "msedge.exe") or family not in ("browser", ident.exe):
            return False
        # is_browser normally requires a non-minimized window. A restore request
        # needs the same signed browser check even when the window is iconic.
        if gui.IsIconic(ident.hwnd):
            return bool(
                ident.cls == "Chrome_WidgetWin_1"
                and not system_browser._SENSITIVE.search(win["title"])
                and system_browser._verified(launcher._image(ident.pid), ident.exe)
            )
        return system_browser.is_browser(win)
    if family == "WPS":
        # Verify each component against its own signed executable, including
        # standalone spreadsheet windows already bound by the workbook driver.
        family = {"et.exe": "WPS表格", "wpp.exe": "WPS演示"}.get(ident.exe, family)
    if family == "WPS表格" and not _wps_sheet(win, ident):
        return False
    return not family or launcher._matches(launcher._spec(family), win)


def _select(io, app, preferred, excluded, allowed, current_only):
    family = _family(app)
    excluded = set(excluded)
    bound = getattr(io, "target", 0)
    preferred_id = preferred.get("hwnd") if isinstance(preferred, dict) else preferred
    seen = set()

    def candidates():
        if current_only:
            yield preferred_id, preferred if isinstance(preferred, dict) else None
            return
        yield bound, None
        yield preferred_id, preferred if isinstance(preferred, dict) else None
        yield io.foreground(), None
        # Avoid enumeration if a valid pinned handle was already found.
        if family:
            if allowed is not None:
                for h in allowed:
                    yield h, None
            else:
                for w in io.windows():
                    yield w["hwnd"], w

    minimized = None
    for h, expected in candidates():
        if type(h) is not int or h <= 0 or h in seen or h in excluded:
            continue
        if allowed is not None and h not in allowed:
            continue
        seen.add(h)
        try:
            win = io.window_info(h)
            if not win or win.get("hwnd") != h:
                continue
            if expected and (win["pid"] != expected["pid"] or win["exe"] != expected["exe"]):
                continue
            if (
                current_only
                and expected
                and "title" in expected
                and win.get("title") != expected["title"]
            ):
                continue
            if isinstance(allowed, dict) and allowed.get(h) != win["pid"]:
                continue
            if (
                family in ("browser", "chrome.exe", "msedge.exe")
                and win["exe"].casefold() not in system_browser._BROWSERS
            ):
                continue
            ident = _identify(win)
            if h == bound and getattr(io, "__dict__", {}).get("_created", ident.created) not in (
                None,
                ident.created,
            ):
                continue
            if not _matches(win, ident, family):
                continue
            current = io.window_info(h)
            if _identify(current) != ident or not _same_document(win, current, ident):
                continue
            if h in (bound, preferred_id) or not gui.IsIconic(h):
                return current
            minimized = minimized or current
        except (ValueError, OSError, pywintypes.error, KeyError):
            continue
    return minimized


async def select_window(io, app="", *, preferred=0, excluded=(), allowed=None, current_only=False):
    """Resolve a specific app by affinity. Current-only requests pin preferred or fail."""
    return await asyncio.to_thread(_select, io, app, preferred, excluded, allowed, current_only)


async def select_observed(io, windows, window, app="", *, excluded=(), allowed=None):
    """Resolve a current observation ID only. Never interpret it as an HWND or launch request."""
    if type(window) is not int or window <= 0 or not isinstance(windows, dict):
        return None
    observed = windows.get(window)
    if not isinstance(observed, dict) or not isinstance(app, str):
        return None
    expected = observed.copy()
    exe, title = expected.get("exe"), expected.get("title")
    if (
        type(expected.get("hwnd")) is not int
        or type(expected.get("pid")) is not int
        or not isinstance(exe, str)
        or not exe.casefold().endswith(".exe")
        or re.search(r'[\\/:*?"<>|]', exe)
        or not isinstance(title, str)
        or not title.strip()
        or system_browser._SENSITIVE.search(title)
    ):
        return None
    if app:
        if not app.isprintable() or not app.strip() or re.search(r'[\\/:*?"<>|]', app):
            return None
        try:
            if not _family(app):
                return None
        except ValueError:
            # Unregistered applications are addressable only by the exact image
            # already observed at this ID. Never substring-match a window title.
            if app.strip().casefold() not in (exe.casefold(), exe[:-4].casefold()):
                return None
            app = ""
    current = await select_window(
        io, app, preferred=expected, current_only=True, allowed=allowed, excluded=excluded
    )
    if (
        not current
        or windows.get(window) != expected
        or any(current.get(k) != expected[k] for k in ("hwnd", "pid", "exe", "title"))
    ):
        return None
    return current


def is_minimized(win):
    return bool(gui.IsIconic(win["hwnd"]))


@dataclass(frozen=True)
class _State:
    monitor: int
    work: tuple
    minimized: bool
    maximized: bool
    raw: tuple = ()
    visible: tuple = ()


@_physical()
def _read(io, h):
    from .displays import current

    layout = current()
    monitor = win32api.MonitorFromWindow(h, C.MONITOR_DEFAULTTONEAREST)
    display = layout.by_handle(monitor) if layout else None
    work = display.work if display else tuple(win32api.GetMonitorInfo(monitor)["Work"])
    if work[2] <= work[0] or work[3] <= work[1]:
        raise ValueError("不能确定显示器工作区")
    if gui.IsIconic(h):
        return _State(int(monitor), work, True, False)
    raw = tuple(gui.GetWindowRect(h))
    x, y, w, height = io.window_rect(h)
    if w <= 0 or height <= 0:
        raise ValueError("未能确认窗口大小")
    return _State(int(monitor), work, False, bool(_zoomed(h)), raw, (x, y, x + w, y + height))


def _half(work, action):
    left, top, right, bottom = work
    mid = (left + right) // 2
    return (left, top, mid, bottom) if action == "left" else (mid, top, right, bottom)


def _near(actual, goal, tolerance=5):
    return len(actual) == 4 and all(abs(a - b) <= tolerance for a, b in zip(actual, goal, strict=True))


def _normal(state):
    if state.minimized or state.maximized or not state.visible:
        return False
    left, top, right, bottom = state.visible
    x1, y1, x2, y2 = state.work
    return max(left, x1) < min(right, x2) and max(top, y1) < min(bottom, y2)


def _arrived(state, action, goal=None):
    if action == "minimize":
        return state.minimized
    if action == "maximize":
        return not state.minimized and state.maximized and _near(state.visible, state.work, 18)
    if action == "restore":
        return _normal(state) and (goal is None or _near(state.visible, goal))
    return _normal(state) and _near(state.visible, _half(state.work, action))


@_physical()
def _position(h, state, goal):
    # SetWindowPos includes the invisible resize border. DWM's visible bounds do not.
    offsets = [a - b for a, b in zip(state.raw, state.visible, strict=True)]
    if any(abs(n) > 48 for n in offsets):
        raise ValueError("无法确定窗口边框，请稍后重试")
    x1, y1, x2, y2 = (v + delta for v, delta in zip(goal, offsets, strict=True))
    gui.SetWindowPos(h, 0, x1, y1, x2 - x1, y2 - y1, _FLAGS)


def _send(h, action):
    # A timeout does not establish non-delivery. Never send a second command on timeout.
    try:
        _send_to(h, C.WM_SYSCOMMAND, _COMMAND[action])
    except InterruptedError:
        pass


def _apply(io, win, action, cancelled, timeout):
    ident = _identify(win)
    h = ident.hwnd
    deadline = time.monotonic() + timeout

    def check():
        if cancelled():
            raise asyncio.CancelledError
        current = io.window_info(h)
        if _identify(current) != ident:
            raise ValueError(_BAD)
        if cancelled():
            raise asyncio.CancelledError
        return current

    check()
    before = _read(io, h)

    def observe():
        check()
        view = _read(io, h)
        if (view.monitor, view.work) != (before.monitor, before.work):
            raise ValueError("监视器工作区变化，已停止窗口调整")
        return view

    def wait(condition):
        previous = None
        while True:
            view = observe()
            if condition(view) and view == previous:
                return view
            previous = view
            if time.monotonic() >= deadline:
                raise ValueError("未核验到请求的窗口状态或尺寸，未重复操作")
            time.sleep(0.045)

    # A manually resized half-window has no automatic OS restore rectangle.
    # Remember the original bounds only while our last split is still in place.
    saved = getattr(io, "_galf_splits", None)
    if not isinstance(saved, dict):
        saved = {}
        io._galf_splits = saved
    prior = saved.get(ident)
    if prior and (
        prior[2:] != (before.monitor, before.work)
        or (_normal(before) and not _near(before.visible, prior[0]))
    ):
        prior = None
        saved.pop(ident, None)
    if action in ("minimize", "maximize"):
        if not _arrived(before, action):
            check()
            _send(h, action)
        wait(lambda view: _arrived(view, action))
        return check()

    state = before
    if state.minimized:
        check()
        _send(h, "restore")
        state = wait(lambda view: not view.minimized)
    if state.maximized:
        check()
        _send(h, "restore")
        state = wait(_normal)

    if action == "restore":
        goal = prior[1] if prior and _near(state.visible, prior[0]) else None
    else:
        goal = _half(state.work, action)
    if goal and not _near(state.visible, goal):
        check()
        _position(h, state, goal)
    actual = wait(lambda view: _arrived(view, action, goal))
    if action == "restore":
        saved.pop(ident, None)
    else:
        original = prior[1] if prior else state.visible
        saved[ident] = (actual.visible, original, before.monitor, before.work)
    return check()


async def set_window_state(
    io,
    win,
    action,
    *,
    cancelled=lambda: False,
    timeout=2.5,  # noqa: ASYNC109
):
    """Verify the result on the originating monitor; never activate or start an app."""
    if not isinstance(action, str) or action not in (*_COMMAND, "left", "right"):
        raise ValueError("不支持此窗口操作")
    if not win:
        raise ValueError("未找到目标窗口")
    if cancelled():
        raise asyncio.CancelledError
    loop = asyncio.get_running_loop()
    abort = threading.Event()

    def stale():
        return abort.is_set() or cancelled()

    try:
        async with _LOCKS.setdefault(loop, asyncio.Lock()):
            return await asyncio.to_thread(_apply, io, win.copy(), action, stale, max(0.0, timeout))
    except asyncio.CancelledError:
        abort.set()
        raise
    except (OSError, pywintypes.error) as exc:
        raise ValueError("Windows 未能核验窗口状态，请检查窗口权限") from exc
