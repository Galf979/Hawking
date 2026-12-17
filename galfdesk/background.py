"""Explicit HWND-bound control operations. No physical input or foreground fallback."""

import ctypes as ct
import threading
import time
from ctypes import wintypes as W
from dataclasses import dataclass

import pywintypes
import win32api as api
import win32con as C
import win32gui as gui
import win32process as process

from . import accessibility
from .native import NativeDesktop, _bind, _physical

_user = ct.WinDLL("user32", use_last_error=True)
_timeout = _bind(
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
_unicode = _bind(_user, "IsWindowUnicode", W.BOOL, W.HWND)
_MESSAGE_FLAGS = 0x23  # SMTO_BLOCK | SMTO_ABORTIFHUNG | SMTO_ERRORONEXIT
_INVALID = "目标窗口已更换、被禁用或关闭，请重新选择"
_UNSUPPORTED = "此控件不支持无焦点后台操作，请选择其他控件"
_PRIVATE = "禁止在密码框中执行后台操作"
_real_child = _bind(_user, "RealChildWindowFromPoint", W.HWND, W.HWND, W.POINT)
_BUTTON_EVENTS = {
    "left": (C.WM_LBUTTONDOWN, C.WM_LBUTTONDBLCLK, C.WM_LBUTTONUP, C.MK_LBUTTON),
    "right": (C.WM_RBUTTONDOWN, C.WM_RBUTTONDBLCLK, C.WM_RBUTTONUP, C.MK_RBUTTON),
}
_LAYERS = ("canvas", "paintview", "drawing", "drawview", "afxframeorview", "drawsurface")
_SCROLL_CLASSES = {"syslistview32", "systreeview32", "listbox", "sysheader32", "scrollbar"}


class UnsupportedAction(ValueError):
    """No suitable method was found. No mouse action has been sent."""

    def __init__(self, action):
        self.action = action
        super().__init__(
            {
                "click": "这里未找到可以点击的控件，未发出点击。可按按钮名称重新定位。",
                "double": "这个控件没有提供后台双击方式，未双击。请使用对应的打开操作。",
                "right": "此处无法在后台调出右键菜单，未点击。",
                "drag": "起点没有可拖动的控件或画布，未拖动。",
                "scroll": "当前位置没有可滚动的容器，未发送滚轮操作。",
            }[action]
        )


def _xy(x, y):
    if not (-32768 <= x <= 32767 and -32768 <= y <= 32767):
        raise ValueError("鼠标消息坐标超出有符号 16 位范围")
    return (x & 0xFFFF) | ((y & 0xFFFF) << 16)


def _polyline(points):
    if not isinstance(points, (list, tuple)) or not 1 <= len(points) <= 1024:
        raise ValueError("一条笔迹需要 1 到 1024 个坐标点")
    path = []
    for pair in points:
        if (
            not isinstance(pair, (tuple, list))
            or len(pair) != 2
            or not all(type(i) is int for i in pair)
        ):
            raise ValueError("笔迹点必须是整数坐标对")
        x, y = pair
        if not path:
            path.append((x, y))
            continue
        x0, y0 = path[-1]
        distance = max(abs(x - x0), abs(y - y0))
        steps = (distance + 5) // 6
        if len(path) + steps > 4096:
            raise ValueError("笔迹过长，请分段绘制")
        for i in range(1, steps + 1):
            path.append((x0 + round((x - x0) * i / steps), y0 + round((y - y0) * i / steps)))
    return path


def _send_to(hwnd, msg, wp=0, lp=0):
    # Limit waiting per message. Never retry an ambiguous delivery.
    result = ct.c_size_t()
    if not _timeout(hwnd, msg, wp, lp, _MESSAGE_FLAGS, 250, ct.byref(result)):
        raise InterruptedError("后台控件未响应，已停止，未重发")
    return result.value


@dataclass(frozen=True)
class _Window:
    hwnd: int
    pid: int
    tid: int
    cls: str
    control_id: int

    @property
    def edit(self):
        return self.cls == "edit" or self.cls.startswith(("richedit", "windowsforms10.edit."))


def _identify(hwnd, *, release=False):
    try:
        if (
            not hwnd
            or not gui.IsWindow(hwnd)
            or (not release and (not gui.IsWindowVisible(hwnd) or not gui.IsWindowEnabled(hwnd)))
        ):
            raise ValueError(_INVALID)
        tid, pid = process.GetWindowThreadProcessId(hwnd)
        return _Window(hwnd, pid, tid, gui.GetClassName(hwnd).lower(), gui.GetDlgCtrlID(hwnd))
    except pywintypes.error as exc:
        raise ValueError(_INVALID) from exc


def _birth(pid):
    try:
        handle = api.OpenProcess(C.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        try:
            return process.GetProcessTimes(handle)["CreationTime"]
        finally:
            handle.Close()
    except pywintypes.error as exc:
        raise ValueError("无法验证窗口所属进程") from exc


def _editable(item):
    style = gui.GetWindowLong(item.hwnd, C.GWL_STYLE)
    if style & C.ES_PASSWORD or _send_to(item.hwnd, C.EM_GETPASSWORDCHAR):
        raise ValueError(_PRIVATE)
    if style & C.ES_READONLY or not _unicode(item.hwnd):
        raise ValueError("请指定可写的 Unicode 输入框")
    return style


def _local(hwnd, point):
    x, y = gui.ScreenToClient(hwnd, point)
    _, _, width, height = gui.GetClientRect(hwnd)
    if not (0 <= x < width and 0 <= y < height):
        raise ValueError("坐标不在目标窗口客户区内")
    return x, y


class BackgroundDesktop(NativeDesktop):
    """A private logical target, pointer and edit destination, independent of OS focus."""

    keys = ("ctrl+a", "ctrl+end", "ctrl+home", "enter", "return", "space", "backspace")

    def __init__(self):
        super().__init__()
        self._root = None
        self._created = None
        self.reset_input()

    @property
    def target(self):
        return self._root.hwnd if self._root else 0

    def _emit(self, *args, **kwargs):
        raise ValueError("后台模式禁用物理输入")

    def activate(self, hwnd):
        raise ValueError("后台模式不能激活前台窗口，请改用 bind")

    def start_monitor(self, callback):
        if self._thread is not None:
            raise RuntimeError("接管监控已经启动")
        self._closing.clear()

        def watch():
            down = False
            while not self._closing.wait(0.012):
                pressed = bool(api.GetAsyncKeyState(C.VK_ESCAPE) & 0x8000)
                if pressed and not down:
                    callback("escape")
                down = pressed

        self._thread = threading.Thread(target=watch, name="background-escape", daemon=True)
        self._thread.start()

    def close(self):
        self._closing.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(0.25)
        self._thread = None
        self._clear()

    def _clear(self):
        self._root = self._created = None
        self.reset_input()

    def release(self, hwnd=None, pid=None):
        root = self._root
        if (
            root is None
            or (hwnd is not None and root.hwnd != hwnd)
            or (pid is not None and root.pid != pid)
        ):
            return False
        self._clear()
        return True

    def reset_input(self):
        """Start a new instruction without carrying over a virtual selection."""
        self.scroll_report = None
        self.last_value_verified = False
        self._editor = self.point = None
        self._semantic = None
        self._auto_entry = True
        self._replace = False

    def bind(self, hwnd, *, force=False):
        """Select a visible top-level window. Rebinding the same HWND keeps its logical caret."""
        self._check()
        if type(hwnd) is not int or hwnd <= 0:
            self._clear()
            raise ValueError(_INVALID)
        if self.target == hwnd:
            self._validate()
            if force:
                self.reset_input()
            return True
        self._clear()
        item = _identify(hwnd)
        if gui.GetAncestor(hwnd, C.GA_ROOT) != hwnd or gui.IsIconic(hwnd):
            raise ValueError("请先还原目标窗口")
        self._created = _birth(item.pid)
        self._root = item
        self._validate()
        return True

    def _validate(self, item=None):
        self._check()
        root = self._root
        if not root:
            raise ValueError("请先选择后台窗口")
        try:
            if (
                _identify(root.hwnd) != root
                or _birth(root.pid) != self._created
                or gui.IsIconic(root.hwnd)
                or gui.GetAncestor(root.hwnd, C.GA_ROOT) != root.hwnd
            ):
                raise ValueError(_INVALID)
            if item and (
                _identify(item.hwnd) != item
                or item.pid != root.pid
                or gui.GetAncestor(item.hwnd, C.GA_ROOT) != root.hwnd
            ):
                raise ValueError(_INVALID)
        except (ValueError, pywintypes.error) as exc:
            self._clear()
            raise InterruptedError(_INVALID) from exc
        self._check()
        return root

    def _composition_plane(self, root, parent, child):
        """Recognize a disabled Chromium renderer layer, never an input destination."""
        if not root.cls.startswith("chrome_widgetwin_") or gui.IsWindowEnabled(child):
            return False
        try:
            if (
                gui.GetClassName(child) != "Intermediate D3D Window"
                or not gui.IsWindowVisible(child)
                or gui.GetParent(child) != parent
                or gui.GetAncestor(child, C.GA_ROOT) != root.hwnd
                or gui.GetWindow(child, C.GW_CHILD)
            ):
                return False
            _, pid = process.GetWindowThreadProcessId(child)
            if not pid or pid == root.pid:
                return False
            owner = self.window_info(root.hwnd)
            plane = self.window_info(child)
            exe = owner.get("exe", "").casefold()
            if (
                not exe
                or owner.get("pid") != root.pid
                or plane.get("pid") != pid
                or plane.get("exe", "").casefold() != exe
            ):
                return False
            if exe not in {"chrome.exe", "msedge.exe"}:
                # Renderer and host must come from the same actual executable.
                # An unrelated process with a matching basename is insufficient.
                from .launcher import _image

                parent_image = _image(root.pid)
                child_image = _image(pid)
                if (
                    not parent_image
                    or not child_image
                    or not parent_image.is_absolute()
                    or parent_image.name.casefold() != exe
                    or child_image != parent_image
                ):
                    return False
            return (
                not gui.IsWindowEnabled(child)
                and gui.GetParent(child) == parent
                and gui.GetAncestor(child, C.GA_ROOT) == root.hwnd
                and process.GetWindowThreadProcessId(child)[1] == pid
            )
        except pywintypes.error as exc:
            raise ValueError(_INVALID) from exc

    @_physical()
    def _at_point(self, x, y):
        if type(x) is not int or type(y) is not int:
            raise ValueError("后台坐标必须是整数")
        root = self._validate()
        hwnd = root.hwnd
        for _ in range(20):
            coord = _local(hwnd, (x, y))
            child = gui.ChildWindowFromPointEx(hwnd, coord, C.CWP_SKIPINVISIBLE)
            if not child or child == hwnd:
                item = _identify(hwnd)
                self._validate(item)
                return item, coord
            if self._composition_plane(root, hwnd, child):
                # Resolve the logical control through the bound window's own UIA
                # tree. Never send window messages to the foreign GPU process.
                self._validate(root)
                return root, _local(root.hwnd, (x, y))
            candidate = _identify(child)
            if candidate.pid != root.pid:
                raise ValueError(_INVALID)
            if candidate.edit:
                # A transparent, disabled or password field must not fall through to its parent.
                _editable(candidate)
            elif gui.GetWindowLong(child, C.GWL_EXSTYLE) & C.WS_EX_TRANSPARENT:
                child = gui.ChildWindowFromPointEx(
                    hwnd, coord, C.CWP_SKIPINVISIBLE | C.CWP_SKIPTRANSPARENT
                )
                if not child or child == hwnd:
                    # Chromium often exposes a transparent composition host. Let UIA
                    # resolve the logical child of its verified owner, without focus.
                    parent = _identify(hwnd)
                    self._validate(parent)
                    if parent.cls.startswith("chrome_widgetwin"):
                        return parent, coord
                    raise ValueError(_UNSUPPORTED)
            elif (
                candidate.cls == "button"
                and gui.GetWindowLong(child, C.GWL_STYLE) & 15 == C.BS_GROUPBOX
            ):
                child = _real_child(hwnd, W.POINT(*coord))
                if not child or child == hwnd or child == candidate.hwnd:
                    raise ValueError(_UNSUPPORTED)
            # Recheck the effective child after transparent layers or group boxes.
            layer = _identify(child)
            if layer.pid != root.pid:
                raise ValueError(_INVALID)
            if layer.edit and layer != candidate:
                _editable(layer)
            hwnd = child
        raise ValueError("窗口层级过深，无法确认目标")

    def _message(self, item, msg, wp=0, lp=0):
        self._validate(item)
        if item.edit:
            _editable(item)
        self._check()
        return _send_to(item.hwnd, msg, wp, lp)

    def _entry(self):
        root = self._validate()
        if self._editor is None:
            if not self._auto_entry:
                raise ValueError("请先指定可编辑输入框")
            # No global focus lookup. Only infer a destination when there is one native editor.
            candidates = []

            def visit(hwnd, _):
                if gui.IsWindowVisible(hwnd) and gui.IsWindowEnabled(hwnd):
                    item = _identify(hwnd)
                    if item.pid == root.pid and item.edit:
                        candidates.append(item)
                return True

            if root.edit:
                candidates.append(root)
            gui.EnumChildWindows(root.hwnd, visit, None)
            if len(candidates) != 1:
                raise ValueError("请先点击目标输入框，无法自动确定唯一编辑器")
            self._editor = candidates[0]
        self._validate(self._editor)
        _editable(self._editor)
        return self._editor

    def protect_entry(self, hwnd):
        if self.target != hwnd:
            raise ValueError(_INVALID)
        if self._semantic:
            self._invoke(*self._semantic)
        else:
            self._entry()
        return True

    def _surface(self, item, *, wheel=False):
        root = self._validate(item)
        cls = item.cls
        if (
            item.edit
            or cls in {"button", "combobox", "comboboxex32", "static", "syslink", "#32768", "#32770"}
            or any(
                token in cls for token in ("password", "credential", "textbox", "inputedit", "secure")
            )
        ):
            return False
        if any(token in cls for token in _LAYERS) or wheel and cls in _SCROLL_CLASSES:
            return True
        # Desktop bridge classes are shared by unrelated applications.
        # Restrict their raw-message path to the Paint application family.
        app = self.window_info(root.hwnd)
        return (
            app.get("pid") == root.pid
            and app.get("exe", "").casefold() in ("mspaint.exe", "paintapp.exe")
            and cls.startswith(("mspaint", "afx", "windows.ui.", "microsoft.ui.", "winui", "paint"))
        )

    @_physical()
    def _check_surface(self, item, point, *, wheel=False, path=False, action="click"):
        if not self._surface(item, wheel=wheel):
            raise UnsupportedAction("scroll" if wheel else "drag" if path else action)
        regions = ()
        if path:
            regions = accessibility.password_regions(self.target, point)
        elif accessibility.password_at(self.target, *point):
            raise ValueError("未能排除受保护输入框，已停止后台指针")
        self._validate(item)
        return regions

    @staticmethod
    def _release(item, root, birth, up, position):
        # Stop may clear the live binding while DOWN is pending. Release only on
        # the original HWND if it still belongs to the same process and root.
        try:
            if (
                _identify(item.hwnd, release=True) == item
                and _identify(root.hwnd, release=True) == root
                and _birth(item.pid) == birth
                and gui.GetAncestor(item.hwnd, C.GA_ROOT) == root.hwnd
            ):
                _send_to(item.hwnd, up, 0, position)
        except (ValueError, pywintypes.error):
            return

    @_physical()
    def _path(self, points, button="left", count=1):
        path = _polyline(points)
        item, start = self._at_point(*path[0])
        root = self._validate(item)
        birth = self._created
        origin = gui.ClientToScreen(item.hwnd, (0, 0))
        bounds = gui.GetClientRect(item.hwnd)
        regions = self._check_surface(
            item,
            path[0],
            path=len(path) > 1,
            action="right" if button == "right" else "double" if count == 2 else "click",
        )

        def checked(point):
            self._check()
            hit, coord = self._at_point(*point)
            if (
                hit != item
                or self._root != root
                or origin != gui.ClientToScreen(item.hwnd, (0, 0))
                or bounds != gui.GetClientRect(item.hwnd)
            ):
                raise ValueError("轨迹跨控件或目标已移动，已停止")
            return _xy(*coord)

        # Check the complete path before starting, then repeat hit-testing during execution.
        for p in path:
            if any(lx <= p[0] < rx and ty <= p[1] < by for lx, ty, rx, by in regions):
                raise ValueError(_PRIVATE)
            checked(p)
        down, double, up, held = _BUTTON_EVENTS[button]
        self._message(item, C.WM_MOUSEMOVE, 0, _xy(*start))
        for index in range(count):
            last = checked(path[0])
            self._check()
            try:
                _send_to(item.hwnd, down if index == 0 else double, held, last)
                self.point = path[0]
                for i, p in enumerate(path[1:], 1):
                    pos = checked(p)
                    self._check()
                    _send_to(item.hwnd, C.WM_MOUSEMOVE, held, pos)
                    last = pos
                    self.point = p
                    if i % 12 == 0:
                        time.sleep(0.001)
            except (ValueError, pywintypes.error) as exc:
                raise InterruptedError("目标发生变化，已中断笔迹") from exc
            finally:
                self._release(item, root, birth, up, last)
            self._check()

    def stroke(self, points):
        """A single press, a continuous path in absolute physical pixels, then release."""
        self.reset_input()
        self._auto_entry = False
        self._path(points)

    def move(self, x, y):
        item, coord = self._at_point(x, y)
        if self._surface(item, wheel=True):
            self._check_surface(item, (x, y), wheel=True)
            if self._at_point(x, y) != (item, coord):
                raise ValueError(_INVALID)
            self._message(item, C.WM_MOUSEMOVE, 0, _xy(*coord))
        self.point = (x, y)

    def _index(self, item, position):
        # RichEdit requires a process-local POINTL pointer for this particular message.
        if item.cls.startswith("richedit"):
            raise ValueError("该富文本框只支持当前插入点或全文替换")
        x, y = position
        if max(x, y) > 32767:
            raise ValueError(_UNSUPPORTED)
        result = self._message(item, C.EM_CHARFROMPOS, 0, x | (y << 16))
        if result & 0xFFFFFFFF == 0xFFFFFFFF:
            raise ValueError("无法定位该文本位置")
        return result & 0xFFFF

    def click(self, x, y, button="left", count=1):
        self.reset_input()
        self._auto_entry = False
        if (
            not isinstance(button, str)
            or button not in _BUTTON_EVENTS
            or type(count) is not int
            or count not in (1, 2)
        ):
            raise ValueError("仅支持左、右键单击或双击")
        item, coord = self._at_point(x, y)
        self.point = (x, y)
        if button != "left" or count != 1:
            return self._path([(x, y)], button, count)
        if item.edit:
            _editable(item)
            if not item.cls.startswith("richedit"):
                pos = self._index(item, coord)
                self._message(item, C.EM_SETSEL, pos, pos)
            self._editor = item
            return
        if item.cls == "button" and (gui.GetWindowLong(item.hwnd, C.GWL_STYLE) & 15) in (0, 1):
            # BM_CLICK may send WM_LBUTTONDOWN and take focus. Notify the owner directly.
            owner = _identify(gui.GetParent(item.hwnd))
            self._validate(item)
            self._message(owner, C.WM_COMMAND, item.control_id & 0xFFFF, item.hwnd)
            return
        try:
            self._invoke(item, x, y)
        except accessibility.NoTarget:
            self._path([(x, y)])

    @_physical()
    def _invoke(self, item, x, y, expected=None, *, text=None):
        root = self._validate(item)

        def check():
            self._validate(item)
            if self._at_point(x, y)[0] != item:
                raise ValueError(_INVALID)

        def verified():
            self.last_value_verified = True

        ref = accessibility.dispatch_at(
            root.hwnd,
            x,
            y,
            expected=expected,
            text=text,
            check=check,
            verified=verified if text is not None else None,
        )
        if ref is not None:
            self._semantic = (item, x, y, ref)

    @_physical()
    def semantic_click(self, x, y, hint):
        self.reset_input()
        self._auto_entry = False
        root = self._validate()
        title = self.window_info(root.hwnd)["title"]
        if (
            not hint.get("runtime_id")
            or hint.get("expected_href")
            or (x, y) != (hint["x"], hint["y"])
            or hint.get("role")
            not in ("button", "tabitem", "menuitem", "listitem", "treeitem", "checkbox", "radiobutton")
        ):
            raise ValueError("目标不是可核实的标准控件")
        item, _ = self._at_point(x, y)

        def check():
            self._validate(item)
            if self._at_point(x, y)[0] != item or self.window_info(root.hwnd)["title"] != title:
                raise ValueError("窗口移动或标题更新，重新读取后再执行")

        self.point = (x, y)
        accessibility.dispatch_at(root.hwnd, x, y, semantic=hint, check=check)

    def toggle_control(self, x, y, hint):
        """Tick a checkbox or select a radio through UI Automation. No pointer input."""
        self.reset_input()
        self._auto_entry = False
        root = self._validate()
        if (x, y) != (hint["x"], hint["y"]):
            raise ValueError("目标不是可核实的复选框或单选框")
        self.point = (x, y)
        return accessibility.toggle_control(root.hwnd, hint)

    def select_option(self, x, y, hint, option):
        """Choose one dropdown option through UI Automation. No pointer or keyboard input."""
        self.reset_input()
        self._auto_entry = False
        root = self._validate()
        if hint.get("role") != "combobox" or (x, y) != (hint["x"], hint["y"]):
            raise ValueError("目标不是可核实的下拉框")
        self.point = (x, y)
        return accessibility.select_option(root.hwnd, x, y, hint, option)

    @_physical()
    def check_surface_point(self, x, y):
        """An unobstructed point in one foreground client area (including child panes)."""
        root = self._validate()
        if self.foreground() != root.hwnd or gui.GetWindow(root.hwnd, C.GW_OWNER):
            raise ValueError("目标窗口需要处于前台，未点击")
        if any(
            self.window_at(x + dx, y + dy) != root.hwnd
            for dx, dy in ((0, 0), (4, 0), (-4, 0), (0, 4), (0, -4))
        ):
            raise ValueError("落点有遮挡，未点击")
        item, coords = self._at_point(x, y)
        if item.edit:
            raise ValueError("区域为原生输入框，未使用画面导航点击")
        if not accessibility.empty_surface(root.hwnd, x, y):
            raise ValueError("无法排除敏感或已有控件，未点击")
        return item, coords

    @_physical()
    def navigate_surface(self, x, y):
        item, coord = self.check_surface_point(x, y)
        root = self._validate(item)
        self.reset_input()
        self._auto_entry = False
        self.point = (x, y)
        birth = self._created
        position = _xy(*coord)
        if (
            self.foreground() != root.hwnd
            or self.window_at(x, y) != root.hwnd
            or self._at_point(x, y) != (item, coord)
        ):
            raise ValueError("目标已变化，未点击")
        self._check()
        try:
            _send_to(item.hwnd, C.WM_LBUTTONDOWN, C.MK_LBUTTON, position)
        finally:
            self._release(item, root, birth, C.WM_LBUTTONUP, position)
        self._check()

    @_physical()
    def correct_value(self, hint, previous, text):
        """Compare and replace our own verified edit, without replaying keyboard input."""
        self.reset_input()
        root = self._validate()
        x, y = hint["x"], hint["y"]
        item, _ = self._at_point(x, y)
        title = self.window_info(root.hwnd)["title"]

        def check():
            self._validate(item)
            if self._at_point(x, y)[0] != item or self.window_info(root.hwnd)["title"] != title:
                raise ValueError("控件身份已变化，取消纠正")

        def confirmed():
            self.last_value_verified = True

        accessibility.dispatch_at(
            root.hwnd,
            x,
            y,
            expected=hint["runtime_id"],
            text=text,
            check=check,
            verified=confirmed,
            hint=hint if hint.get("in_document") else None,
            previous=previous,
        )
        if not self.last_value_verified:
            raise InterruptedError("已派发纠正但未核实，不会重发")

    @_physical()
    def web_action(self, x, y, hint, text=None):
        """Single UIA lookup at dispatch. No global hit test, focus or input."""
        self.reset_input()
        self._auto_entry = False
        root = self._validate()
        win = self.window_info(root.hwnd)
        role = hint.get("role")
        exe = win.get("exe", "").casefold()
        chromium_host = exe in {"chrome.exe", "msedge.exe"} or root.cls.startswith("chrome_widgetwin_")
        if (
            not chromium_host
            or not hint.get("in_document")
            or not hint.get("runtime_id")
            or (hint["x"], hint["y"]) != (x, y)
            or (text is not None and role != "edit")
            or (text is None and role not in ("button", "hyperlink"))
        ):
            raise ValueError("网页控件身份不一致")
        item, _ = self._at_point(x, y)

        def check():
            self._validate(item)
            if (
                self._at_point(x, y)[0] != item
                or self.window_info(root.hwnd).get("title") != win["title"]
            ):
                raise ValueError("窗口移动或标题更新，重新读取后再执行")

        def verified():
            self.last_value_verified = True

        self.point = (x, y)
        accessibility.dispatch_at(
            root.hwnd,
            x,
            y,
            hint=hint,
            expected=hint["runtime_id"] if text is not None else None,
            text=text,
            check=check,
            verified=verified,
        )

    @_physical()
    def click_navigation(self, win, region, scale, entry):
        """One left click in a revalidated painted navigation rail only."""
        from . import wecom

        root = self._validate()
        if (
            root.hwnd != win["hwnd"]
            or root.pid != win["pid"]
            or root.cls != "weworkwindow"
            or not entry.get("wecom")
            or entry["name"] not in wecom.LABELS
            or entry.get("selected")
            or wecom.geometry(self, win) != (region, scale)
        ):
            raise ValueError("企业微信主窗口或导航已变化，未点击")
        x, y = entry["x"], entry["y"]
        if not (
            region[0] + 24 * scale <= x < region[0] + 36 * scale
            and region[1] < y < region[1] + region[3]
        ):
            raise ValueError("落点不在企业微信左侧导航，未点击")
        if accessibility.password_at(root.hwnd, x, y):
            raise ValueError("无法排除敏感控件，未点击")
        item, coord = self._at_point(x, y)
        if item != root or wecom.geometry(self, win) != (region, scale):
            raise ValueError("企业微信导航被其他控件遮挡，未点击")
        self.reset_input()
        self._auto_entry = False
        self.point = (x, y)
        birth = self._created
        pos = _xy(*coord)
        self._validate(root)
        try:
            _send_to(root.hwnd, C.WM_LBUTTONDOWN, C.MK_LBUTTON, pos)
        finally:
            self._release(root, root, birth, C.WM_LBUTTONUP, pos)
        self._check()

    def drag(self, x1, y1, x2, y2):
        item, begin = self._at_point(x1, y1)
        end, finish = self._at_point(x2, y2)
        if item != end:
            raise ValueError("后台拖动不能跨越不同控件")
        if not item.edit:
            return self.stroke([(x1, y1), (x2, y2)])
        start_index = self._index(item, begin)
        end_index = self._index(item, finish)
        self._message(item, C.EM_SETSEL, start_index, end_index)
        self._semantic = None
        self._editor = item
        self._replace = False
        self.point = (x2, y2)

    def scroll(self, steps):
        self.scroll_report = None
        if type(steps) is not int or not 1 <= abs(steps) <= 20:
            raise ValueError("滚动范围为 1 至 20 格")
        item = self._at_point(*self.point)[0] if self.point else self._entry()
        if item.edit:
            if not gui.GetWindowLong(item.hwnd, C.GWL_STYLE) & C.ES_MULTILINE:
                raise ValueError("请将虚拟指针移动至可滚动区域内")
            self._message(item, C.EM_LINESCROLL, 0, steps * 3)
            return
        if self.point and not self._surface(item, wheel=True):
            in_document = False

            def receipt(kind, old, new):
                nonlocal in_document
                if kind == "document":
                    in_document = True
                else:
                    self.scroll_report = (kind, old, new)

            if accessibility.scroll_at(
                self.target, *self.point, steps, check=lambda: self._validate(item), receipt=receipt
            ):
                return
            if in_document and item.cls.startswith("chrome_widgetwin_"):
                from .system_browser import is_browser

                root = self._validate(item)
                win = self.window_info(root.hwnd)
                if (
                    win
                    and win["pid"] == root.pid
                    and is_browser(win)
                    and self._at_point(*self.point)[0] == item
                ):
                    self._message(
                        item,
                        C.WM_MOUSEWHEEL,
                        ((-C.WHEEL_DELTA * steps) & 0xFFFF) << 16,
                        _xy(*self.point),
                    )
                    return
            raise UnsupportedAction("scroll")
        self._check_surface(item, self.point, wheel=True)
        if self._at_point(*self.point)[0] != item:
            raise ValueError(_INVALID)
        self._message(
            item, C.WM_MOUSEWHEEL, ((-C.WHEEL_DELTA * steps) & 0xFFFF) << 16, _xy(*self.point)
        )

    def _insert(self, item, text):
        replace, self._replace = self._replace, False
        limit = self._message(item, C.EM_GETLIMITTEXT)
        if limit and len(text.encode("utf-16-le")) // 2 > limit:
            raise ValueError("输入超过控件容量，未写入")
        if replace:
            self._message(item, C.EM_SETSEL, 0, -1)
        buf = ct.create_unicode_buffer(text)
        self._message(item, C.EM_REPLACESEL, 1, ct.addressof(buf))

    def type_text(self, text):
        self.last_value_verified = False
        if not isinstance(text, str) or not text or not text.isprintable() or len(text) > 4096:
            raise ValueError("请输入可见单行文本，最多 4096 字")
        if self._semantic:
            if not self._replace:
                raise ValueError("此控件只支持明确指定整框替换，不会读取原文进行拼接")
            self._replace = False
            self._invoke(*self._semantic, text=text)
            return
        self._insert(self._entry(), text)

    def press(self, keys):
        key = keys.lower().strip()
        if self._semantic and key == "ctrl+a":
            self._validate(self._semantic[0])
            self._replace = True
            return
        if key not in self.keys:
            raise ValueError("该快捷键未派发。请依据实际可用控件换一种方法。")
        item = self._entry()
        if key == "ctrl+a":
            self._replace = True
        elif key in ("ctrl+end", "ctrl+home"):
            index = 0 if key == "ctrl+home" else 0x7FFFFFFF
            self._message(item, C.EM_SETSEL, index, index)
            self._replace = False
        elif key == "space":
            self._insert(item, " ")
        elif key == "backspace":
            if self._replace:
                self._insert(item, "")
            else:
                self._message(item, C.WM_CHAR, C.VK_BACK, 1)
        elif _editable(item) & C.ES_MULTILINE:
            self._insert(item, "\r" if item.cls.startswith("richedit") else "\r\n")
        else:
            self._message(item, C.WM_KEYDOWN, C.VK_RETURN, 1)
            self._replace = False
