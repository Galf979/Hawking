"""Synthetic HWNDs only. No calls to an actual window, input subsystem or application."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from galfdesk import window_ops as w

CHROME = {"hwnd": 3101, "pid": 7101, "title": "Example", "exe": "chrome.exe"}
EDGE = {"hwnd": 3102, "pid": 7102, "title": "Example", "exe": "msedge.exe"}
CALC = {"hwnd": 3103, "pid": 7103, "title": "Calculator", "exe": "CalculatorApp.exe"}
SECOND = {**CHROME, "hwnd": 3104}
WORK = (-1921, 34, 0, 1060)
NORMAL = (-1430, 122, -400, 870)
MAX = w._State(1, WORK, False, True, WORK, WORK)
RESTORE = w._State(1, WORK, False, False, NORMAL, NORMAL)
MIN = w._State(1, WORK, True, False)


@pytest.fixture
def fake(monkeypatch):
    windows = {win["hwnd"]: win.copy() for win in (CHROME, EDGE, CALC, SECOND)}
    state = SimpleNamespace(current=RESTORE, windows=windows, created=111, focused=EDGE["hwnd"])
    io = SimpleNamespace(
        target=CHROME["hwnd"],
        window_info=Mock(side_effect=lambda h: windows.get(h, {})),
        foreground=Mock(side_effect=lambda: state.focused),
        windows=Mock(side_effect=lambda: list(windows.values())),
        activate=Mock(side_effect=AssertionError("no foreground input")),
    )
    state.io = io
    gui = Mock()
    gui.IsWindowVisible.return_value = True
    gui.IsWindowEnabled.return_value = True
    gui.GetAncestor.side_effect = lambda h, _: h
    gui.GetWindow.return_value = 0
    gui.GetWindowLong.return_value = 0
    gui.IsIconic.side_effect = lambda _: state.current.minimized
    gui.GetClassName.return_value = "Chrome_WidgetWin_1"
    state.gui = gui
    monkeypatch.setattr(w, "gui", gui)
    monkeypatch.setattr(
        w, "win32process", SimpleNamespace(GetWindowThreadProcessId=lambda h: (11, windows[h]["pid"]))
    )
    monkeypatch.setattr(w, "_birth", lambda pid: state.created)
    monkeypatch.setattr(w, "_dwm", lambda *a: 0)
    monkeypatch.setattr(
        w.system_browser, "is_browser", lambda win: win["exe"] in ("chrome.exe", "msedge.exe")
    )
    monkeypatch.setattr(w.system_browser, "_verified", lambda *unused: True)
    monkeypatch.setattr(
        w.launcher,
        "_matches",
        lambda app, win: app.name == "计算器" and win["exe"] == "CalculatorApp.exe",
    )
    monkeypatch.setattr(w.launcher, "_image", lambda pid: None)
    monkeypatch.setattr(w, "_read", lambda io, h: state.current)

    def send(hwnd, msg, verb):
        assert hwnd in windows and msg == w.C.WM_SYSCOMMAND
        state.current = {w.C.SC_MAXIMIZE: MAX, w.C.SC_MINIMIZE: MIN, w.C.SC_RESTORE: RESTORE}[verb]

    def place(hwnd, before, goal):
        assert hwnd in windows
        state.current = replace(before, raw=goal, visible=goal)

    state.send = Mock(side_effect=send)
    state.place = Mock(side_effect=place)
    state.place_raw = w._position.__wrapped__
    monkeypatch.setattr(w, "_send_to", state.send)
    monkeypatch.setattr(w, "_position", state.place)
    return state


@pytest.mark.parametrize(
    ("command", "action", "app"),
    [
        ("把浏览器放大", "maximize", "浏览器"),
        ("请把刚才打开的谷歌浏览器窗口给我最大化！", "maximize", "chrome"),
        ("帮我把  Edge  浏览器最小化", "minimize", "edge"),
        ("恢复原来的大小", "restore", ""),
        ("将计算器还原", "restore", "计算器"),
        ("浏览器窗口取消最大化", "restore", "浏览器"),
        ("Microsoft Edge 靠左分屏", "left", "edge"),
        ("请把计算器放在右半屏", "right", "计算器"),
        ("最大化当前窗口", "maximize", ""),
        ("谷歌 Chrome 放大到最大", "maximize", "chrome"),
        ("右侧分屏", "right", ""),
        ("把这个窗口缩到任务栏", "minimize", ""),
    ],
)
def test_window_semantics(command, action, app):
    assert w.parse_window_command(command) == (action, app)


@pytest.mark.parametrize(
    "command",
    [
        "浏览器页面放大",
        "把字体放大",
        "放大到120%",
        "最大化吗？",
        "切换到全屏模式",
        "不要最大化",
        "打开浏览器并最大化",
        "点击最大化按钮后搜索",
        "窗口向右滚动",
        "最小化 Chrome 再关闭",
        "左",
        "帮我把浏览器和计算器一起放到右边",
        "如果我想放大",
        "放大图片",
        "缩小网页",
        "",
    ],
)
def test_other_semantics(command):
    assert w.parse_window_command(command) is None


@pytest.mark.parametrize("name", w.launcher.app_aliases())
def test_launcher_application_names(name):
    expected = w.launcher.canonical_name(name)
    assert w.parse_window_command(f"把{name}窗口最大化") == ("maximize", expected)
    assert w.parse_window_command(f"{name}靠右分屏") == ("right", expected)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("点一下浏览器右上角的最大化按钮", ("maximize", "浏览器")),
        ("点击最大化", ("maximize", "")),
        ("点击一下当前窗口的最大化按键", ("maximize", "")),
        ("点击画图窗口右上角的最小化按钮", ("minimize", "画图")),
        ("请按下 Excel 的还原按钮", ("restore", "Excel")),
        ("单击微软 Edge 窗口的右上角的最大化图标", ("maximize", "edge")),
        ("记事本窗口点一下右上角的最大化", ("maximize", "记事本")),
        ("照片放大", None),
        ("把浏览器页面放大", None),
        ("把画图里的图片放大", None),
        ("把空调器开到最大", None),
        ("不要点击最大化", None),
        ("点击浏览器上的最大化广告", None),
        ("打开记事本然后将其最大化", None),
        ("点击网页最大化", None),
    ],
)
def test_button_requests_and_non_window_content(text, expected):
    assert w.parse_window_command(text) == expected


@pytest.mark.asyncio
async def test_current_only_never_uses_bound_or_fallback(fake):
    assert await w.select_window(fake.io, current_only=True, preferred=EDGE) == EDGE
    assert await w.select_window(fake.io, "Chrome", current_only=True, preferred=3102) is None
    assert await w.select_window(fake.io, current_only=True, preferred=0) is None
    assert await w.select_window(fake.io, current_only=True, preferred=99) is None
    assert await w.select_window(fake.io, current_only=True, preferred=3102, excluded=(3102,)) is None
    assert await w.select_window(fake.io, current_only=True, preferred={**EDGE, "pid": 4}) is None
    fake.io.foreground.assert_not_called()
    fake.io.windows.assert_not_called()
    assert not any(call.args[0] == 3101 for call in fake.io.window_info.call_args_list)


@pytest.mark.asyncio
async def test_choose_named_family_before_bound_or_foreground(fake):
    assert await w.select_window(fake.io, "浏览器") == CHROME
    fake.io.foreground.assert_not_called()
    fake.io.windows.assert_not_called()
    assert await w.select_window(fake.io, "Edge") == EDGE
    assert await w.select_window(fake.io, "计算器") == CALC
    assert await w.select_window(fake.io, "chrome", excluded=[3101]) == SECOND
    assert await w.select_window(fake.io, "Chrome", allowed={3101: 100}) is None
    assert await w.select_window(fake.io, "Edge", allowed={3102: 7102}) == EDGE
    fake.io.activate.assert_not_called()
    fake.send.assert_not_called()
    fake.place.assert_not_called()


@pytest.mark.asyncio
async def test_selection_explicit_priority_and_exclusions(fake):
    fake.io.target = 0
    assert await w.select_window(fake.io, "", preferred=SECOND) == SECOND
    assert await w.select_window(fake.io, "") == EDGE
    assert await w.select_window(fake.io, "计算器", excluded=(3103,)) is None
    fake.io.windows.reset_mock()
    assert await w.select_window(fake.io, "", preferred=3101, allowed={3102: 2}) is None
    fake.io.windows.assert_not_called()
    fake.io.target = 3101
    fake.io._created = 900
    assert await w.select_window(fake.io, "chrome", allowed={3101: 7101}) is None


@pytest.mark.asyncio
async def test_reuse_minimized_browser_without_activation(fake):
    fake.current = MIN
    assert await w.select_window(fake.io, "chrome") == CHROME
    assert w.is_minimized(CHROME)
    assert await w.set_window_state(fake.io, CHROME, "restore") == CHROME
    assert fake.current == RESTORE
    fake.send.assert_called_once_with(3101, w.C.WM_SYSCOMMAND, w.C.SC_RESTORE)


@pytest.mark.asyncio
@pytest.mark.parametrize(("action", "expected"), [("maximize", MAX), ("minimize", MIN)])
async def test_success_requires_readback_and_duplicate_is_noop(fake, action, expected):
    await asyncio.gather(
        w.set_window_state(fake.io, CHROME, action), w.set_window_state(fake.io, CHROME, action)
    )
    assert fake.current == expected
    fake.send.assert_called_once()
    fake.place.assert_not_called()
    fake.io.activate.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid", [RESTORE, replace(MAX, visible=(-1921, 34, -952, 1060)), replace(MAX, maximized=False)]
)
async def test_lying_display_api_does_not_pass(fake, invalid):
    fake.send.side_effect = lambda *a: setattr(fake, "current", invalid)
    with pytest.raises(ValueError, match="未核验"):
        await w.set_window_state(fake.io, CHROME, "maximize", timeout=0.05)
    fake.send.assert_called_once()


@pytest.mark.asyncio
async def test_split_negative_origin_odd_width_then_restore(fake):
    fake.current = MAX
    await w.set_window_state(fake.io, CHROME, "left")
    assert fake.current.visible == (-1921, 34, -961, 1060)
    fake.send.assert_called_once_with(3101, w.C.WM_SYSCOMMAND, w.C.SC_RESTORE)
    await w.set_window_state(fake.io, CHROME, "right")
    assert fake.current.visible == (-961, 34, 0, 1060)
    await w.set_window_state(fake.io, CHROME, "restore")
    assert fake.current.visible == NORMAL


def test_real_frame_insets_and_no_zorder(fake):
    state = replace(RESTORE, raw=(-1438, 122, -392, 878))
    fake.place_raw(3101, state, (-1921, 34, -961, 1060))
    args = fake.gui.SetWindowPos.call_args.args
    assert args[:-1] == (3101, 0, -1929, 34, 976, 1034)
    assert args[-1] & w.C.SWP_NOACTIVATE and args[-1] & w.C.SWP_NOZORDER


@pytest.mark.asyncio
async def test_moved_monitor_and_stale_pid_cannot_be_retargeted(fake):
    fake.send.side_effect = lambda *_: setattr(fake, "current", replace(MAX, monitor=2))
    with pytest.raises(ValueError, match="工作区变化"):
        await w.set_window_state(fake.io, CHROME, "maximize")
    fake.windows[3101]["pid"] += 1
    with pytest.raises(ValueError):
        await w.set_window_state(fake.io, CHROME, "restore")
    fake.send.assert_called_once()


@pytest.mark.asyncio
async def test_same_pid_process_reuse_and_user_cancellation(fake):
    fake.send.side_effect = lambda *_: setattr(fake, "created", 222)
    with pytest.raises(ValueError, match="目标窗口"):
        await w.set_window_state(fake.io, CHROME, "maximize")
    fake.send.assert_called_once()
    fake.send.reset_mock()
    with pytest.raises(asyncio.CancelledError):
        await w.set_window_state(fake.io, CHROME, "right", cancelled=lambda: True)
    fake.send.assert_not_called()
    fake.place.assert_not_called()


@pytest.mark.asyncio
async def test_cancel_after_restore_before_resize(fake):
    fake.current = MIN
    with pytest.raises(asyncio.CancelledError):
        await w.set_window_state(fake.io, CHROME, "left", cancelled=lambda: fake.send.called)
    fake.send.assert_called_once()
    fake.place.assert_not_called()


@pytest.mark.asyncio
async def test_exclude_protected_and_forbid_unknown_command(fake):
    for win in ({**CHROME, "exe": "cmd.exe"}, {**CHROME, "title": "密码管理工具"}, {}):
        with pytest.raises(ValueError):
            await w.set_window_state(fake.io, win, "maximize")
    with pytest.raises(ValueError):
        await w.set_window_state(fake.io, CHROME, "close")
    fake.send.assert_not_called()
    fake.place.assert_not_called()
