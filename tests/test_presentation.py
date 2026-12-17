"""No actual windows, input, private metadata, processes, or network are accessed."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from galfdesk import presentation as p


@pytest.mark.parametrize(
    ("command", "target"),
    [
        ("把浏览器移到前面", "浏览器"),
        ("把企业微信调到前台", "企业微信"),
        ("把刚打开的窗口放到最前面", ""),
        ("显示刚才的窗口", ""),
        ("切换到Chrome", "chrome"),
        ("切到 Edge 浏览器", "edge"),
        ("切到谷歌浏览器", "chrome"),
        ("请把你刚才打开的浏览器窗口放在最前面吧", "浏览器"),
        ("给我把它移到前方", ""),
        ("先帮我把那个窗口拉到前台来！", ""),
        ("把 WPS 文字窗口放前面", "WPS"),
        ("麻烦将计算器的窗口提到前台", "计算器"),
        ("把刚才的那个窗口放到前面", ""),
        ("将 Microsoft Excel 窗口置于最前方", "Excel"),
        ("把刚打开的 WeCom 窗口切到前台", "企业微信"),
        ("把当前窗口调出来", ""),
        ("切换到前台", ""),
    ],
)
def test_parse_standalone(command, target):
    assert p.parse_present(command) == target


@pytest.mark.parametrize(
    "command",
    [
        None,
        True,
        "",
        "显示",
        "切换到",
        "切换到Chrome吗",
        "为什么切换到浏览器",
        "能否帮我切到微信",
        "请问把浏览器移到前面好吗",
        "把窗口移到前面？",
        "先别把窗口移到前面",
        "不用切换到Chrome",
        "请勿调出企业微信",
        "把浏览器调到前台并打开新窗口",
        "显示企业微信然后点击通讯录",
        "把浏览器移到前面，再用微信",
        "把浏览器放到前面并一直置顶",
        "显示桌面",
        "切换到Chrome标签页",
        "打开浏览器",
        "把窗口放到左半屏",
        "把浏览器永久置顶",
        "把微信固定在前台",
        "把它放前面一直显示",
        "把窗口置顶",
        "把网址移到前面",
        "将浏览器和企业微信调至前台",
        "显示刚才的窗口\n",
        "显示C:\\example.exe",
        "切换到https://example.invalid/",
        "请" * 105,
    ],
)
def test_reject_ambiguous_or_non_window(command):
    assert p.parse_present(command) is None


@pytest.fixture
def setup(monkeypatch):
    window = {"hwnd": 123, "pid": 901, "exe": "chrome.exe", "title": "Synthetic"}
    state = NS(
        window=window,
        created=9010,
        front=200,
        owner=200,
        minimized=False,
        bounds=(-1550, 100, -800, 670),
        clock=0.0,
        cancelled=False,
    )

    def identify(win):
        if not win or win["title"] == "protected":
            raise ValueError("受保护")
        return p.w._Identity(
            win["hwnd"], win["pid"], 11, state.created, "Chrome_WidgetWin_1", win["exe"]
        )

    monkeypatch.setattr(p.w, "_identify", identify)
    monkeypatch.setattr(
        p.w,
        "_read",
        lambda io, hwnd: NS(visible=state.bounds, work=(-1920, 0, 0, 1080), minimized=state.minimized),
    )
    monkeypatch.setattr(p.w, "is_minimized", lambda win: state.minimized)

    state.io = NS(
        target=123,
        _created=9010,
        window_info=Mock(side_effect=lambda hwnd: dict(state.window)),
        foreground=Mock(side_effect=lambda: state.front),
        window_at=Mock(side_effect=lambda x, y: state.owner),
    )

    def restore(hwnd, verb):
        assert hwnd == 123 and verb == p.C.SW_RESTORE
        state.minimized = False

    def activate(hwnd):
        assert hwnd == 123
        state.front = state.owner = hwnd
        return 1

    def place(hwnd, after, x, y, w, h, flags):
        assert hwnd == 123 and after == p.C.HWND_TOP
        assert after != p.C.HWND_TOPMOST
        required = p.C.SWP_NOACTIVATE | p.C.SWP_NOSIZE | p.C.SWP_NOMOVE
        assert flags & required == required
        assert (x, y, w, h) == (0, 0, 0, 0)
        state.owner = hwnd

    def advance(delta):
        state.clock += delta

    state.restore = Mock(side_effect=restore)
    state.activate = Mock(side_effect=activate)
    state.place = Mock(side_effect=place)
    state.gui = NS(SetWindowPos=state.place, GetWindowLong=Mock(return_value=0))
    monkeypatch.setattr(p, "time", NS(sleep=advance, monotonic=lambda: state.clock))
    monkeypatch.setattr(p, "_restore", state.restore)
    monkeypatch.setattr(p, "_foreground", state.activate)
    monkeypatch.setattr(p, "win32api", NS(GetLastInputInfo=lambda: 1))
    monkeypatch.setattr(p, "_request_focus", Mock())
    monkeypatch.setattr(p, "gui", state.gui)
    return state


@pytest.mark.asyncio
async def test_active_after_restore(setup):
    setup.minimized = True
    assert await p.present_window(setup.io, setup.window) == "active"
    setup.restore.assert_called_once_with(123, p.C.SW_RESTORE)
    setup.activate.assert_called_once_with(123)
    setup.place.assert_not_called()
    assert all(x < 0 for (x, _), _ in setup.io.window_at.call_args_list)


@pytest.mark.asyncio
async def test_already_active_uses_readback_only(setup):
    setup.front = setup.owner = 123
    assert await p.present_window(setup.io, setup.window) == "active"
    setup.restore.assert_not_called()
    setup.activate.assert_not_called()
    setup.place.assert_not_called()


@pytest.mark.asyncio
async def test_only_visible_when_system_denies_focus(setup):
    setup.activate.side_effect = lambda hwnd: 0
    assert await p.present_window(setup.io, setup.window) == "visible"
    setup.activate.assert_called_once()
    setup.place.assert_called_once()
    assert setup.front != 123


@pytest.mark.asyncio
async def test_visible_window_needs_no_extra_raise(setup):
    setup.owner = 123
    setup.activate.side_effect = lambda hwnd: 0
    assert await p.present_window(setup.io, setup.window) == "visible"
    setup.place.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["occluded", "active_hidden", "offscreen", "sliver", "topmost", "unstable"]
)
async def test_state_must_be_stably_verified(setup, failure):
    setup.activate.side_effect = lambda hwnd: 1
    setup.place.side_effect = lambda *args: None
    if failure == "active_hidden":
        setup.front = 123
    elif failure == "offscreen":
        setup.owner = 123
        setup.bounds = (100, 100, 1500, 900)
    elif failure == "sliver":
        setup.owner = 123
        setup.bounds = (-22, 50, 1200, 650)
    elif failure == "topmost":
        setup.gui.GetWindowLong.return_value = p.C.WS_EX_TOPMOST
    elif failure == "unstable":
        setup.io.window_at.side_effect = lambda x, y: 123 if setup.clock == 0.0 else 200
    with pytest.raises(ValueError, match="没有确认"):
        await p.present_window(setup.io, setup.window)
    assert setup.activate.call_count <= 1 and setup.place.call_count <= 1
    if failure == "topmost":
        setup.place.assert_not_called()


@pytest.mark.asyncio
async def test_restore_timeout_does_not_retry(setup):
    setup.minimized = True
    setup.restore.side_effect = lambda *args: None
    with pytest.raises(ValueError, match="最小化"):
        await p.present_window(setup.io, setup.window)
    setup.restore.assert_called_once()
    setup.activate.assert_not_called()
    setup.place.assert_not_called()


@pytest.mark.asyncio
async def test_pid_change_during_restore_does_not_activate(setup):
    win = setup.window.copy()
    setup.minimized = True

    def change(*args):
        setup.window["pid"] = 902
        setup.minimized = False

    setup.restore.side_effect = change
    with pytest.raises(ValueError, match="变更"):
        await p.present_window(setup.io, win)
    setup.activate.assert_not_called()
    setup.place.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["birth", "sensitive", "invalid"])
async def test_protected_targets_never_acted_on(setup, change):
    if change == "birth":
        setup.created += 1
    elif change == "sensitive":
        setup.window["title"] = "验证码"
    else:
        setup.window["title"] = "protected"
    with pytest.raises(ValueError):
        await p.present_window(setup.io, setup.window)
    setup.restore.assert_not_called()
    setup.activate.assert_not_called()
    setup.place.assert_not_called()


@pytest.mark.asyncio
async def test_cancellation_after_restore_stops_remaining_actions(setup):
    setup.minimized = True

    def interrupt(*args):
        setup.minimized = False
        setup.cancelled = True

    setup.restore.side_effect = interrupt
    with pytest.raises(asyncio.CancelledError):
        await p.present_window(setup.io, setup.window, cancelled=lambda: setup.cancelled)
    setup.restore.assert_called_once()
    setup.activate.assert_not_called()
    setup.place.assert_not_called()
