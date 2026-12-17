"""Windows input in physical desktop pixels. The owning runtime decides which targets are allowed."""

import ctypes as ct
import os
import threading
import time
from contextlib import contextmanager
from ctypes import wintypes as W

import pywintypes
import win32api as api
import win32con as C
import win32gui as gui
import win32process


class _Mouse(ct.Structure):
    _fields_ = [
        ("dx", W.LONG),
        ("dy", W.LONG),
        ("data", W.DWORD),
        ("flags", W.DWORD),
        ("time", W.DWORD),
        ("tag", ct.c_size_t),
    ]


class _Key(ct.Structure):
    _fields_ = [
        ("vk", W.WORD),
        ("scan", W.WORD),
        ("flags", W.DWORD),
        ("time", W.DWORD),
        ("tag", ct.c_size_t),
    ]


class _Payload(ct.Union):
    _fields_ = [("mouse", _Mouse), ("key", _Key)]


class _Input(ct.Structure):
    _fields_ = [("kind", W.DWORD), ("payload", _Payload)]


def _bind(lib, name, result, *args):
    f = getattr(lib, name)
    f.restype = result
    f.argtypes = args
    return f


_user = ct.WinDLL("user32", use_last_error=True)
_dpi = _bind(_user, "SetThreadDpiAwarenessContext", W.HANDLE, W.HANDLE)
_hook = ct.WINFUNCTYPE(W.LPARAM, ct.c_int, W.WPARAM, W.LPARAM)
_install = _bind(_user, "SetWindowsHookExW", W.HHOOK, ct.c_int, _hook, W.HINSTANCE, W.DWORD)
_remove = _bind(_user, "UnhookWindowsHookEx", W.BOOL, W.HHOOK)
_next = _bind(_user, "CallNextHookEx", W.LPARAM, W.HHOOK, ct.c_int, W.WPARAM, W.LPARAM)
_send = _bind(_user, "SendInput", W.UINT, W.UINT, ct.POINTER(_Input), ct.c_int)
_at = _bind(_user, "WindowFromPhysicalPoint", W.HWND, W.POINT)
_restore = _bind(_user, "ShowWindowAsync", W.BOOL, W.HWND, ct.c_int)
_foreground = _bind(_user, "SetForegroundWindow", W.BOOL, W.HWND)
_hit = _bind(
    _user,
    "SendMessageTimeoutW",
    W.LPARAM,
    W.HWND,
    W.UINT,
    W.WPARAM,
    W.LPARAM,
    W.UINT,
    W.UINT,
    ct.POINTER(ct.c_size_t),
)
_dwm = _bind(
    ct.WinDLL("dwmapi"), "DwmGetWindowAttribute", W.LONG, W.HWND, W.DWORD, ct.c_void_p, W.DWORD
)
_query_exe = _bind(
    ct.WinDLL("kernel32"),
    "QueryFullProcessImageNameW",
    W.BOOL,
    W.HANDLE,
    W.DWORD,
    W.LPWSTR,
    ct.POINTER(W.DWORD),
)
_MOVE = C.MOUSEEVENTF_MOVE | C.MOUSEEVENTF_ABSOLUTE | C.MOUSEEVENTF_VIRTUALDESK
_BUTTONS = {
    "left": (C.MOUSEEVENTF_LEFTDOWN, C.MOUSEEVENTF_LEFTUP),
    "right": (C.MOUSEEVENTF_RIGHTDOWN, C.MOUSEEVENTF_RIGHTUP),
    "middle": (C.MOUSEEVENTF_MIDDLEDOWN, C.MOUSEEVENTF_MIDDLEUP),
}
_MODIFIERS = {
    "ctrl": C.VK_CONTROL,
    "control": C.VK_CONTROL,
    "shift": C.VK_SHIFT,
    "alt": C.VK_MENU,
    "win": C.VK_LWIN,
}
_KEYS = {
    "enter": C.VK_RETURN,
    "return": C.VK_RETURN,
    "esc": C.VK_ESCAPE,
    "escape": C.VK_ESCAPE,
    "space": C.VK_SPACE,
    "tab": C.VK_TAB,
    "backspace": C.VK_BACK,
    "del": C.VK_DELETE,
    "delete": C.VK_DELETE,
    "insert": C.VK_INSERT,
    "left": C.VK_LEFT,
    "right": C.VK_RIGHT,
    "up": C.VK_UP,
    "down": C.VK_DOWN,
    "home": C.VK_HOME,
    "end": C.VK_END,
    "pageup": C.VK_PRIOR,
    "pagedown": C.VK_NEXT,
    "pgup": C.VK_PRIOR,
    "pgdn": C.VK_NEXT,
    "plus": 0xBB,
    "=": 0xBB,
    "minus": 0xBD,
    "-": 0xBD,
    ",": 0xBC,
    ".": 0xBE,
    "/": 0xBF,
    # Numeric keypad operators: calculators and number entry. "+" separates chord parts.
    "add": 0x6B,
    "subtract": 0x6D,
    "multiply": 0x6A,
    "divide": 0x6F,
    "decimal": 0x6E,
    **{chr(n).lower(): n for n in (*range(48, 58), *range(65, 91))},
    **{f"f{i + 1}": C.VK_F1 + i for i in range(24)},
}
_EXTENDED = {C.VK_INSERT, C.VK_DELETE, C.VK_LWIN, *range(C.VK_PRIOR, C.VK_DOWN + 1)}


@contextmanager
def _physical():
    # Python worker threads may inherit DPI virtualization even with Qt on the UI thread.
    old = _dpi(-4)  # PER_MONITOR_AWARE_V2
    if not old:
        raise ct.WinError(ct.get_last_error())
    try:
        yield
    finally:
        _dpi(old)


def _mouse(flags, x=0, y=0, data=0):
    return _Input(0, _Payload(mouse=_Mouse(x, y, data, flags)))


def _key(vk, scan=0, flags=0):
    if vk in _EXTENDED:
        flags |= C.KEYEVENTF_EXTENDEDKEY
    return _Input(1, _Payload(key=_Key(vk, scan, flags)))


def _keys(chord):
    parts = [k.strip().lower() for k in chord.split("+")]
    modifiers = [_MODIFIERS.get(k) for k in parts[:-1]]
    main = _KEYS.get(parts[-1])
    if not main or None in modifiers or len(set(modifiers)) != len(modifiers):
        raise ValueError("不支持的按键组合")
    return [*modifiers, main]


class UserActive(InterruptedError):
    """The user is holding a key or a mouse button: their input, never ours."""


class NativeDesktop:
    """One instance per desktop controller. All hooks are removed on close."""

    def __init__(self):
        self.cancelled = lambda: False
        self._thread = None
        self._closing = threading.Event()

    def start_monitor(self, callback):
        """Install pass-through takeover notifications. The callback must never block."""
        if self._thread is not None:
            raise RuntimeError("接管监控已经启动")
        ready = threading.Event()
        self._closing.clear()
        self._error = None
        self._thread = threading.Thread(
            target=self._monitor, args=(callback, ready), name="desktop-takeover", daemon=True
        )
        self._thread.start()
        if not ready.wait(3) or self._error:
            self.close()
            raise OSError("无法启动手动接管保护，未启用桌面操作") from self._error

    def _monitor(self, callback, ready):
        anchor = None
        last = 0.0
        buttons = {
            C.WM_LBUTTONDOWN,
            C.WM_RBUTTONDOWN,
            C.WM_MBUTTONDOWN,
            C.WM_MOUSEWHEEL,
            0x020B,
            0x020E,
        }  # WM_XBUTTONDOWN, WM_MOUSEHWHEEL

        def notify(kind):
            try:
                callback(kind)
            except Exception:
                self._closing.set()
                gui.PostQuitMessage(0)

        @_hook
        def keyboard(code, msg, ptr):
            if code == 0 and msg in (C.WM_KEYDOWN, C.WM_SYSKEYDOWN) and not self._closing.is_set():
                # KBDLLHOOKSTRUCT.flags: ignore synthetic input. Only Esc is distinguished.
                if not ct.c_uint32.from_address(ptr + 8).value & 0x10:
                    notify("escape" if ct.c_uint32.from_address(ptr).value == C.VK_ESCAPE else "key")
            return _next(None, code, msg, ptr)

        @_hook
        def mouse(code, msg, ptr):
            nonlocal anchor, last
            if code == 0 and not self._closing.is_set():
                # MSLLHOOKSTRUCT.flags: input marked INJECTED cannot interrupt our own action.
                injected = ct.c_uint32.from_address(ptr + 12).value & 1
                if msg == C.WM_MOUSEMOVE:
                    pos = W.POINT.from_address(ptr)
                    now = time.monotonic()
                    if injected or not anchor or now - last > 0.26:
                        anchor = (pos.x, pos.y)
                    elif (pos.x - anchor[0]) ** 2 + (pos.y - anchor[1]) ** 2 >= 8**2:
                        anchor = (pos.x, pos.y)
                        notify("mouse")
                    last = now
                elif not injected and msg in buttons:
                    notify("mouse")
            return _next(None, code, msg, ptr)

        handles = []
        try:
            gui.PeekMessage(None, 0, 0, C.PM_NOREMOVE)  # Create thread message queue before close().
            for kind, handler in ((C.WH_KEYBOARD_LL, keyboard), (C.WH_MOUSE_LL, mouse)):
                handle = _install(kind, handler, api.GetModuleHandle(None), 0)
                if not handle:
                    raise ct.WinError(ct.get_last_error())
                handles.append(handle)
            ready.set()
            if not self._closing.is_set():
                gui.PumpMessages()
        except Exception as exc:
            self._error = exc
        finally:
            for handle in reversed(handles):
                _remove(handle)
            ready.set()

    def close(self):
        worker = self._thread
        if worker is None:
            return
        self._closing.set()
        if worker.is_alive():
            try:
                api.PostThreadMessage(worker.native_id, C.WM_QUIT, 0, 0)
            except pywintypes.error:
                pass
            if worker is not threading.current_thread():
                worker.join(1)
        if not worker.is_alive():
            self._thread = None

    def _check(self):
        if (
            self.cancelled()
            or self._closing.is_set()
            or (self._thread is not None and not self._thread.is_alive())
        ):
            raise InterruptedError("桌面操作已取消")

    def _guard(self):
        self._check()
        held = (
            C.VK_CONTROL,
            C.VK_SHIFT,
            C.VK_MENU,
            C.VK_LWIN,
            C.VK_RWIN,
            C.VK_LBUTTON,
            C.VK_RBUTTON,
            C.VK_MBUTTON,
        )
        if any(api.GetAsyncKeyState(k) & 0x8000 for k in held):
            raise UserActive("检测到用户仍按住按键或鼠标，操作暂停")

    def _emit(self, *events, release=False):
        if not release:
            self._check()
        data = (_Input * len(events))(*events)
        count = _send(len(events), data, ct.sizeof(_Input))
        if count != len(events):
            # Complete only the up events whose paired down was accepted.
            if count and not release:
                pending = []
                for entry in events[:count]:
                    if entry.kind == 1:
                        k = entry.payload.key
                        if k.flags & C.KEYEVENTF_KEYUP:
                            pending.pop()
                        else:
                            pending.append(_key(k.vk, k.scan, k.flags | C.KEYEVENTF_KEYUP))
                    else:
                        for down, up in _BUTTONS.values():
                            if entry.payload.mouse.flags == down:
                                pending.append(_mouse(up))
                            elif entry.payload.mouse.flags == up:
                                pending.pop()
                if pending:
                    self._emit(*reversed(pending), release=True)
            raise OSError("Windows 未接收全部输入，请检查目标窗口和权限")

    @staticmethod
    @_physical()
    def virtual_rect():
        from .displays import current

        layout = current()
        if layout is not None:
            return layout.virtual
        return tuple(
            api.GetSystemMetrics(k)
            for k in (
                C.SM_XVIRTUALSCREEN,
                C.SM_YVIRTUALSCREEN,
                C.SM_CXVIRTUALSCREEN,
                C.SM_CYVIRTUALSCREEN,
            )
        )

    @_physical()
    def _point(self, x, y):
        from .displays import current

        layout = current()
        left, top, width, height = self.virtual_rect()
        if (
            type(x) is not int
            or type(y) is not int
            or not (left <= x < left + width and top <= y < top + height)
            or not (
                layout.at(x, y) if layout else api.MonitorFromPoint((x, y), C.MONITOR_DEFAULTTONULL)
            )
        ):
            raise ValueError("坐标不在有效显示器上")
        return _mouse(
            _MOVE, ((x - left) * 65536 + 32768) // width, ((y - top) * 65536 + 32768) // height
        )

    def move(self, x, y):
        self._guard()
        self._emit(self._point(x, y))

    def click(self, x, y, button="left", count=1):
        if button not in _BUTTONS or type(count) is not int or count not in (1, 2):
            raise ValueError("仅支持左、右、中键单击或双击")
        self._guard()
        down, up = _BUTTONS[button]
        self._emit(self._point(x, y), *([_mouse(down), _mouse(up)] * count))

    def scroll(self, steps):
        if type(steps) is not int or not 1 <= abs(steps) <= 20:
            raise ValueError("滚动范围为 1 至 20 格")
        self._guard()
        self._emit(_mouse(C.MOUSEEVENTF_WHEEL, data=-120 * steps))

    def drag(self, x1, y1, x2, y2):
        if any(type(k) is not int for k in (x1, y1, x2, y2)):
            raise ValueError("坐标必须为整数")
        self._guard()
        points = [
            self._point(round(x1 + (x2 - x1) * i / 16), round(y1 + (y2 - y1) * i / 16))
            for i in range(17)
        ]
        self._emit(points[0], _mouse(C.MOUSEEVENTF_LEFTDOWN))
        try:
            for p in points[1:]:
                time.sleep(0.009)
                self._emit(p)
        finally:
            self._emit(_mouse(C.MOUSEEVENTF_LEFTUP), release=True)

    def type_text(self, text):
        if not isinstance(text, str) or not text or not text.isprintable():
            raise ValueError("只支持可见单行文本，请单独发送回车或 Tab")
        self._guard()
        target = self.foreground()
        if not target:
            raise InterruptedError("没有前台窗口")
        for i in range(0, len(text), 8):
            if self.foreground() != target:
                raise InterruptedError("输入期间前台窗口已变化")
            units = memoryview(text[i : i + 8].encode("utf-16-le")).cast("H")
            self._emit(
                *(
                    _key(0, u, C.KEYEVENTF_UNICODE | flags)
                    for u in units
                    for flags in (0, C.KEYEVENTF_KEYUP)
                )
            )

    def press(self, keys):
        self._guard()
        vk = _keys(keys)
        self._emit(*[_key(k) for k in vk], *[_key(k, flags=C.KEYEVENTF_KEYUP) for k in reversed(vk)])

    @staticmethod
    def foreground():
        return gui.GetForegroundWindow() or 0

    @staticmethod
    @_physical()
    def window_at(x, y):
        handle = _at(W.POINT(x, y))
        return (gui.GetAncestor(handle, C.GA_ROOT) or handle) if handle else 0

    def activate(self, hwnd):
        self._check()
        if not gui.IsWindow(hwnd) or not gui.IsWindowVisible(hwnd):
            return False
        if gui.IsIconic(hwnd):
            _restore(hwnd, C.SW_RESTORE)
        self._check()
        if self.foreground() != hwnd:
            _foreground(hwnd)
        return self.foreground() == hwnd

    def caption_point(self, hwnd):
        """A visible title-bar point confirmed by the OS. Never guess a client-area point."""
        x, y, width, _ = self.window_rect(hwnd)
        for dy in (16, 10, 23):
            pt = (x + width // 2, y + dy)
            self._check()
            if self.window_at(*pt) != hwnd:
                continue
            packed = (pt[0] & 65535) | ((pt[1] & 65535) << 16)
            hit = ct.c_size_t()
            if (
                _hit(hwnd, C.WM_NCHITTEST, 0, packed, 2, 120, ct.byref(hit))
                and hit.value == C.HTCAPTION
            ):
                return pt
        return None

    @staticmethod
    @_physical()
    def window_rect(hwnd):
        if not gui.IsWindow(hwnd) or not gui.IsWindowVisible(hwnd) or gui.IsIconic(hwnd):
            raise ValueError("窗口不可见或已最小化")
        rect = W.RECT()
        if _dwm(hwnd, 9, ct.byref(rect), ct.sizeof(rect)) == 0:  # DWMWA_EXTENDED_FRAME_BOUNDS
            left, top, right, bottom = rect.left, rect.top, rect.right, rect.bottom
        else:
            left, top, right, bottom = gui.GetWindowRect(hwnd)
        return left, top, right - left, bottom - top

    @staticmethod
    def window_info(hwnd):
        if not gui.IsWindow(hwnd):
            return {}
        exe = ""
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        try:
            process = api.OpenProcess(C.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            try:
                size = W.DWORD(32768)
                path = ct.create_unicode_buffer(size.value)
                if _query_exe(int(process), 0, path, ct.byref(size)):
                    exe = os.path.basename(path.value)
            finally:
                process.Close()
        except pywintypes.error:
            pass
        return {"hwnd": hwnd, "title": gui.GetWindowText(hwnd), "exe": exe, "pid": pid}

    def windows(self):
        results = []

        def collect(hwnd, _):
            if len(results) < 50 and gui.IsWindowVisible(hwnd):
                cloaked = W.DWORD()
                _dwm(hwnd, 14, ct.byref(cloaked), ct.sizeof(cloaked))  # DWMWA_CLOAKED
                if not cloaked.value:
                    try:
                        info = self.window_info(hwnd)
                        if info.get("title"):
                            results.append(info)
                    except pywintypes.error:
                        pass  # The window may close while enumerating.
            return True

        gui.EnumWindows(collect, None)
        return results
