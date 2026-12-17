"""Only touch windows created by this test, hidden outside the visible desktop."""

import ctypes as ct
import threading
from dataclasses import replace
from types import SimpleNamespace

import pytest
import win32api as api
import win32con as C
import win32gui as gui

from galfdesk import background as bg
from galfdesk import native


@pytest.fixture
def desktop(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("background attempted foreground input or activation")

    for api_name in ("_send", "_foreground", "_restore"):
        monkeypatch.setattr(native, api_name, fail)
    monkeypatch.setattr(api, "SetCursorPos", fail)
    monkeypatch.setattr(gui, "SetForegroundWindow", fail)
    io = bg.BackgroundDesktop()
    try:
        yield io
    finally:
        io.close()


@pytest.fixture
def host():
    with native._physical():
        left, top, *_ = bg.BackgroundDesktop.virtual_rect()
        hwnd = gui.CreateWindowEx(
            C.WS_EX_NOACTIVATE | C.WS_EX_TOOLWINDOW,
            "STATIC",
            "",
            C.WS_POPUP,
            left - 500,
            top - 300,
            440,
            240,
            0,
            0,
            0,
            None,
        )
        gui.ShowWindow(hwnd, C.SW_SHOWNOACTIVATE)
        try:
            yield hwnd
        finally:
            gui.DestroyWindow(hwnd)


def child(parent, cls="EDIT", style=0, offset=0):
    return gui.CreateWindowEx(
        0,
        cls,
        "",
        C.WS_VISIBLE | C.WS_CHILD | style,
        10,
        offset + 10,
        320,
        80,
        parent,
        10 + offset,
        0,
        None,
    )


def at(hwnd, x=10, y=12):
    return gui.ClientToScreen(hwnd, (x, y))


def test_unfocused_unicode_replace_without_clipboard_or_activation(desktop, host):
    field = child(host)
    desktop.bind(host)
    desktop.move(*at(field))
    desktop.click(*at(field))
    desktop.type_text("中文 / 😀 42")
    assert gui.GetWindowText(field) == "中文 / 😀 42"
    desktop.press("ctrl+a")
    desktop.type_text("新草稿")
    assert gui.GetWindowText(field) == "新草稿"
    with pytest.raises(ValueError):
        desktop.activate(host)


def test_offscreen_richedit_can_be_the_unique_editor(desktop, host):
    rich = ct.WinDLL("msftedit.dll")
    assert rich
    field = child(host, "RICHEDIT50W", C.ES_MULTILINE)
    desktop.bind(host)
    assert desktop.protect_entry(host)
    desktop.type_text("第一行")
    desktop.press("enter")
    desktop.type_text("第二行")
    assert gui.GetWindowText(field) == "第一行\r\n第二行"
    desktop.click(*at(field))
    desktop.press("ctrl+a")
    desktop.type_text("整篇替换")
    desktop.scroll(1)
    assert gui.GetWindowText(field) == "整篇替换"


def test_two_fields_must_be_targeted(desktop, host):
    first = child(host)
    second = child(host, offset=100)
    desktop.bind(host)
    with pytest.raises(ValueError, match="唯一编辑器"):
        desktop.type_text("x")
    desktop.click(*at(second))
    desktop.type_text("second")
    assert not gui.GetWindowText(first) and gui.GetWindowText(second) == "second"
    with pytest.raises(ValueError):
        desktop.drag(*at(first), *at(second))


def test_password_protection_on_each_operation(desktop, host):
    private = child(host, style=C.ES_PASSWORD)
    desktop.bind(host)
    with pytest.raises(ValueError, match="密码"):
        desktop.click(*at(private))
    with pytest.raises(ValueError, match="指定"):
        desktop.type_text("不能推断到别的控件")
    desktop.reset_input()
    with pytest.raises(ValueError, match="密码"):
        desktop.type_text("拒绝")
    gui.DestroyWindow(private)
    public = child(host)
    desktop.reset_input()
    desktop.click(*at(public))
    gui.SendMessage(public, C.EM_SETPASSWORDCHAR, ord("*"), 0)
    with pytest.raises(ValueError, match="密码"):
        desktop.press("ctrl+a")


def test_reset_drops_virtual_selection(desktop, host):
    field = child(host)
    desktop.bind(host)
    desktop.type_text("开头")
    desktop.press("ctrl+a")
    desktop.reset_input()
    desktop.type_text("追加")
    assert gui.GetWindowText(field) == "开头追加"


def test_control_replacement_invalidates_entry(desktop, host):
    field = child(host)
    desktop.bind(host)
    desktop.click(*at(field))
    gui.DestroyWindow(field)
    another = child(host)
    with pytest.raises(InterruptedError):
        desktop.type_text("不应落入新输入框")
    assert not gui.GetWindowText(another)


def test_stale_binding_and_cancellation(desktop, host):
    field = child(host)
    desktop.bind(host)
    desktop.cancelled = lambda: True
    with pytest.raises(InterruptedError):
        desktop.type_text("取消")
    desktop.cancelled = lambda: False
    desktop._root = replace(desktop._root, pid=0)
    with pytest.raises(InterruptedError):
        desktop.click(*at(field))
    assert desktop.target == 0 and not gui.GetWindowText(field)


def test_unsupported_gestures_fail_closed(desktop, host):
    field = child(host)
    desktop.bind(host)
    for key in ("ctrl+v", "ctrl+c", "win+d", "alt+tab", "ctrl+x"):
        with pytest.raises(ValueError):
            desktop.press(key)
    with pytest.raises(ValueError):
        desktop.click(*at(field), button="right")
    with pytest.raises(ValueError):
        desktop.click(*at(field), count=2)
    with pytest.raises(ValueError):
        desktop.click(*at(host, -50, -20))


def test_timeout_prevents_redelivery(desktop, host, monkeypatch):
    child(host)
    desktop.bind(host)
    sent = []

    def timeout(*args):
        sent.append(args[1])
        return 0

    monkeypatch.setattr(bg, "_timeout", timeout)
    with pytest.raises(InterruptedError):
        desktop.type_text("不能重试")
    assert sent == [C.EM_GETPASSWORDCHAR]


def test_only_escape_is_polled(desktop, monkeypatch):
    requested = []
    observed = []
    stopped = threading.Event()

    def state(vk):
        requested.append(vk)
        return 0x8000

    def callback(kind):
        observed.append(kind)
        stopped.set()

    monkeypatch.setattr(api, "GetAsyncKeyState", state)
    desktop.start_monitor(callback)
    assert stopped.wait(1)
    desktop.close()
    assert set(requested) == {C.VK_ESCAPE} and observed == ["escape"]


@pytest.fixture
def canvas(desktop, host, monkeypatch):
    """A real native drawing surface with no activation, no files, and no external input."""
    events = []
    state = SimpleNamespace(events=events, after=None, pixels=set())
    messages = {
        C.WM_MOUSEMOVE,
        C.WM_LBUTTONDOWN,
        C.WM_LBUTTONDBLCLK,
        C.WM_LBUTTONUP,
        C.WM_RBUTTONDOWN,
        C.WM_RBUTTONDBLCLK,
        C.WM_RBUTTONUP,
        C.WM_MOUSEWHEEL,
    }

    def proc(hwnd, msg, wp, lp):
        if msg in messages:
            point = ct.c_short(lp).value, ct.c_short(lp >> 16).value
            events.append((msg, wp, point))
            if msg == C.WM_MOUSEMOVE and wp & C.MK_LBUTTON:
                state.pixels.add(point)
            if state.after:
                state.after(msg, wp)
            return 0
        return gui.DefWindowProc(hwnd, msg, wp, lp)

    # Mock UIA only. Every mouse message is delivered to the real HWND.
    monkeypatch.setattr(bg.accessibility, "password_at", lambda *_: False, raising=False)

    monkeypatch.setattr(bg.accessibility, "password_regions", lambda *_: [], raising=False)

    def no_semantics(*_):
        raise bg.accessibility.NoTarget()

    monkeypatch.setattr(desktop, "_invoke", no_semantics)
    parent = child(host, "STATIC")
    cls = gui.WNDCLASS()
    cls.lpszClassName = f"GalfDeskTestCanvas{id(state)}"
    cls.hInstance = api.GetModuleHandle(None)
    cls.lpfnWndProc = proc
    cls.style = C.CS_DBLCLKS
    gui.RegisterClass(cls)
    h = gui.CreateWindowEx(
        0,
        cls.lpszClassName,
        "",
        C.WS_VISIBLE | C.WS_CHILD,
        20,
        8,
        190,
        64,
        parent,
        202,
        cls.hInstance,
        None,
    )
    try:
        state.hwnd = h
        desktop.bind(host)
        yield state
    finally:
        if gui.IsWindow(h):
            gui.DestroyWindow(h)
        gui.UnregisterClass(cls.lpszClassName, cls.hInstance)


@pytest.mark.parametrize(
    ("button", "count", "expected"),
    [
        ("left", 1, [C.WM_LBUTTONDOWN, C.WM_LBUTTONUP]),
        ("right", 1, [C.WM_RBUTTONDOWN, C.WM_RBUTTONUP]),
        ("left", 2, [C.WM_LBUTTONDOWN, C.WM_LBUTTONUP, C.WM_LBUTTONDBLCLK, C.WM_LBUTTONUP]),
        ("right", 2, [C.WM_RBUTTONDOWN, C.WM_RBUTTONUP, C.WM_RBUTTONDBLCLK, C.WM_RBUTTONUP]),
    ],
)
def test_nested_canvas_click(desktop, canvas, button, count, expected):
    desktop.click(*at(canvas.hwnd, 24, 32), button=button, count=count)
    assert [msg for msg, _, _ in canvas.events] == [C.WM_MOUSEMOVE, *expected]
    assert all(pt == (24, 32) for _, _, pt in canvas.events)
    assert canvas.events[1][1] == (C.MK_LBUTTON if button == "left" else C.MK_RBUTTON)
    assert canvas.events[-1][1] == 0


def test_canvas_move_and_wheel_use_different_coordinate_spaces(desktop, canvas):
    pos = at(canvas.hwnd, 7, 33)
    desktop.move(*pos)
    desktop.scroll(2)
    desktop.scroll(-1)
    assert canvas.events[0] == (C.WM_MOUSEMOVE, 0, (7, 33))
    assert canvas.events[1][0] == C.WM_MOUSEWHEEL and canvas.events[1][2] == pos
    assert ct.c_short(canvas.events[1][1] >> 16).value == -240
    assert ct.c_short(canvas.events[2][1] >> 16).value == 120


def test_stroke_interpolates_points_and_drag_releases(desktop, canvas):
    pts = [(1, 4), (141, 44), (81, 59)]
    path = [at(canvas.hwnd, *p) for p in pts]
    desktop.stroke(path)
    assert canvas.events[0] == (C.WM_MOUSEMOVE, 0, pts[0])
    assert canvas.events[1] == (C.WM_LBUTTONDOWN, C.MK_LBUTTON, pts[0])
    assert canvas.events[-1] == (C.WM_LBUTTONUP, 0, pts[-1])
    assert set(pts[1:]).issubset(canvas.pixels) and len(canvas.pixels) > 20
    assert desktop.point == path[-1]
    canvas.events.clear()
    desktop.drag(*path[0], *path[1])
    assert canvas.events[-1] == (C.WM_LBUTTONUP, 0, pts[1])


def test_canceled_stroke_releases_previous_target_even_if_rebound(desktop, canvas, host):
    def cancel(msg, _):
        if msg == C.WM_LBUTTONDOWN:
            desktop.cancelled = lambda: True

    canvas.after = cancel
    with pytest.raises(InterruptedError):
        desktop.stroke([at(canvas.hwnd), at(canvas.hwnd, 70, 44)])
    assert [m for m, _, _ in canvas.events] == [C.WM_MOUSEMOVE, C.WM_LBUTTONDOWN, C.WM_LBUTTONUP]


def test_failed_down_always_releases(desktop, canvas, monkeypatch):
    original = bg._send_to

    def disconnect(hwnd, msg, *args):
        original(hwnd, msg, *args)
        if msg == C.WM_RBUTTONDOWN:
            raise InterruptedError("lost acknowledgment")

    monkeypatch.setattr(bg, "_send_to", disconnect)
    with pytest.raises(InterruptedError):
        desktop.click(*at(canvas.hwnd), button="right")
    assert [m for m, _, _ in canvas.events] == [C.WM_MOUSEMOVE, C.WM_RBUTTONDOWN, C.WM_RBUTTONUP]


def test_cross_window_or_password_path_rejected_before_first_down(desktop, canvas, host, monkeypatch):
    with pytest.raises(ValueError):
        desktop.stroke([at(canvas.hwnd), at(host, 40, 185)])
    secret = gui.CreateWindowEx(
        0,
        "EDIT",
        "",
        C.WS_CHILD | C.WS_VISIBLE | C.ES_PASSWORD,
        40,
        5,
        30,
        25,
        canvas.hwnd,
        808,
        0,
        None,
    )
    with pytest.raises(ValueError, match="密码"):
        desktop.stroke([at(canvas.hwnd), at(canvas.hwnd, 150, 12)])
    with pytest.raises(ValueError, match="密码"):
        desktop.move(*at(secret))
    monkeypatch.setattr(bg.accessibility, "password_at", lambda *_: True)
    with pytest.raises(ValueError):
        desktop.click(*at(canvas.hwnd))
    assert not canvas.events


def test_reject_ambiguous_semantic_error_without_fallback(desktop, canvas, monkeypatch):
    def semantic_error(*_):
        raise ValueError("protected content")

    monkeypatch.setattr(desktop, "_invoke", semantic_error)
    with pytest.raises(ValueError, match="protected"):
        desktop.click(*at(canvas.hwnd))
    assert not canvas.events
