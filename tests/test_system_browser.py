"""Only synthetic handles, app paths and DNS answers. Never launch a real browser."""

import asyncio
import socket
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from galfdesk import system_browser as sb

CHROME = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
EDGE = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
OLD = {"hwnd": 15, "pid": 101, "exe": "chrome.exe", "title": "现有窗口 - Google Chrome"}
NEW = {**OLD, "hwnd": 20, "title": "新标签页 - Google Chrome"}
OTHER = {**NEW, "hwnd": 30, "pid": 202, "exe": "msedge.exe", "title": "新建标签页 - Microsoft Edge"}


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    def no_io(*args, **kwargs):
        pytest.fail("unexpected process, registry or DNS access")

    monkeypatch.setattr(sb.subprocess, "Popen", no_io)
    monkeypatch.setattr(sb.launcher, "_reg", no_io)
    monkeypatch.setattr(sb, "_https_default", lambda: "chrome.exe")
    monkeypatch.setattr(sb.launcher, "_image", lambda pid: {101: CHROME, 202: EDGE}.get(pid))
    monkeypatch.setattr(sb, "_birth", lambda pid: 235000 + pid)
    monkeypatch.setattr(sb, "_dwm", lambda *a: 0)
    monkeypatch.setattr(sb.win32api, "MonitorFromRect", lambda *_: 1)
    monkeypatch.setattr(
        sb.win32process, "GetWindowThreadProcessId", lambda h: (8, 202 if h == 30 else 101)
    )
    gui = Mock()
    gui.IsWindowVisible.return_value = True
    gui.IsWindowEnabled.return_value = True
    gui.IsIconic.return_value = False
    gui.GetAncestor.side_effect = lambda h, _: h
    gui.GetWindow.return_value = 0
    gui.GetWindowLong.return_value = 0
    gui.GetClassName.return_value = "Chrome_WidgetWin_1"
    gui.GetWindowRect.return_value = (15, 12, 1560, 930)
    monkeypatch.setattr(sb, "gui", gui)
    monkeypatch.setattr(
        sb, "_candidates", lambda image: [{"chrome.exe": CHROME, "msedge.exe": EDGE}[image]]
    )
    monkeypatch.setattr(sb.launcher, "_local", lambda path: path in (CHROME, EDGE))
    monkeypatch.setattr(
        sb.launcher,
        "_vendor",
        lambda path, *_: "google llc" if path == CHROME else "microsoft corporation",
    )
    monkeypatch.setattr(Path, "resolve", lambda path, **kwargs: path)
    monkeypatch.setattr(Path, "is_file", lambda path: True)
    original = Path.stat
    monkeypatch.setattr(
        Path,
        "stat",
        lambda path, *a, **kw: (
            Mock(st_size=1, st_mtime_ns=2, st_ino=3)
            if path in (CHROME, EDGE)
            else original(path, *a, **kw)
        ),
    )


@pytest.mark.parametrize(
    "text,brand",
    [
        ("用 Chrome 搜索火山引擎", "chrome"),
        ("打开谷歌浏览器", "chrome"),
        ("请打开微软 Edge", "edge"),
        ("用微软浏览器搜索 Chrome 教程", "edge"),
        ("打开浏览器", ""),
        ("搜索 Chrome 和 Edge", ""),
        ("Knowledge", ""),
    ],
)
def test_browser_hint(text, brand):
    assert sb.browser_hint(text) == brand


def test_default_and_explicit_issuer(monkeypatch):
    assert sb.resolve_browser() == CHROME
    assert sb.resolve_browser("Google Chrome") == CHROME
    assert sb.resolve_browser("微软浏览器") == EDGE
    assert sb.resolve_browser("edge") == EDGE
    monkeypatch.setattr(sb, "_https_default", lambda: "msedge.exe")
    assert sb.resolve_browser() == EDGE
    monkeypatch.setattr(sb.launcher, "_vendor", lambda path, *_: "google llc")
    assert sb.resolve_browser() == CHROME
    with pytest.raises(ValueError):
        sb.resolve_browser("edge")
    monkeypatch.setattr(sb.launcher, "_vendor", lambda *_: "")
    assert not sb.is_browser(OLD)
    with pytest.raises(ValueError):
        sb.resolve_browser()


@pytest.mark.parametrize(
    "browser", ["../chrome", "edge --kiosk", "foo.exe", r"C:\chrome.exe", "edge\n", "firefox", None]
)
def test_no_browser_command_lines(browser):
    with pytest.raises(ValueError):
        sb.resolve_browser(browser)


@pytest.mark.parametrize(
    "query,url",
    [
        ("--new-window", ""),
        ("  --remote-debugging-port=9222", ""),
        ("file:///etc/passwd", ""),
        (r"C:\private", ""),
        ("javascript:alert(1)", ""),
        ("sk-" + "a" * 22, ""),
        ("x", "https://example.com"),
        ("", "file:///c:/x"),
        ("", "http://example.com"),
        ("", "https://localhost/x"),
        ("", "https://users.internal"),
        ("", "https://192.168.0.42"),
        ("", "https://[::1]"),
        ("", "https://example.com:8443"),
        ("", "https://example.com --foo"),
        ("", "https://user:pass@example.com"),
        ("", "https://example.com/x?password=demo"),
        ("", "https://example.com/a%0ab"),
        ("", "edge://settings"),
        ("", "chrome://extensions"),
        ("", "https://example.com/login"),
    ],
)
def test_invalid_input(query, url):
    with pytest.raises(ValueError):
        sb._destination(query, url)


def test_launch_only_fixed_switch_and_data(monkeypatch):
    launch = Mock()
    monkeypatch.setattr(sb.subprocess, "Popen", launch)
    sb._launch(CHROME, "")
    argv = launch.call_args.args[0]
    assert argv == [str(CHROME)]
    assert launch.call_args.kwargs["executable"] == str(CHROME)
    assert launch.call_args.kwargs["shell"] is False
    assert launch.call_args.kwargs["startupinfo"].wShowWindow == sb.C.SW_SHOWNOACTIVATE
    query = "火山引擎 FORCE 2026 &a=1 / 中文"
    destination = sb._destination(query, "")
    sb._launch(EDGE, destination)
    argv = launch.call_args.args[0]
    assert argv == [str(EDGE), destination]
    sb._launch(EDGE, destination, fresh=True)
    assert launch.call_args.args[0] == [str(EDGE), "--new-window", destination]
    assert urlsplit(destination).hostname == "www.so.com"
    assert parse_qs(urlsplit(destination).query) == {"q": [query]}
    assert sb._destination("", "https://www.example.com/资料?x=1").endswith("/%E8%B5%84%E6%96%99?x=1")


@pytest.mark.asyncio
async def test_dns_mixed_private(monkeypatch):
    async def local(*a, **kw):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", (ip, 443)) for ip in ("8.8.8.8", "10.0.0.4")
        ]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", local)
    with pytest.raises(ValueError, match="非公开"):
        await sb.open_browser(Mock(), url="https://example.com")


def test_real_frame_and_process_identity(monkeypatch):
    assert sb.is_browser(OLD) and sb.is_browser(OTHER)
    assert not sb.is_browser({**OLD, "exe": "chrome_driver.exe"})
    assert not sb.is_browser({**OLD, "pid": 202})
    assert not sb.is_browser({**OLD, "title": "登录账户"})
    sb.gui.IsIconic.return_value = True
    assert not sb.is_browser(NEW)
    sb.gui.IsIconic.return_value = False
    sb.gui.IsWindowVisible.return_value = False
    assert not sb.is_browser(OLD)
    sb.gui.IsWindowVisible.return_value = True
    sb.gui.GetClassName.return_value = "ToolWindow"
    assert not sb.is_browser(OLD)
    sb.gui.GetClassName.return_value = "Chrome_WidgetWin_1"
    monkeypatch.setattr(sb, "_birth", Mock(side_effect=[32, 33]))
    assert not sb.is_browser(OLD)


def sequence_io(launch, *after, target=0):
    io = Mock(target=target)
    io.windows.side_effect = lambda: [OLD, *after] if launch.called else [OLD]
    io.window_info.side_effect = lambda h: next((w for w in (OLD, *after) if w["hwnd"] == h), {})
    return io


def changing_io(launch, before, after, *, target=0, foreground=0):
    io = Mock(target=target)
    io.windows.side_effect = lambda: after if launch.called else before
    io.window_info.side_effect = lambda h: next((w for w in io.windows() if w["hwnd"] == h), {})
    io.foreground.return_value = foreground
    return io


@pytest.mark.asyncio
async def test_present_only_for_explicit_open_no_activate_or_launch(monkeypatch):
    launch = Mock()
    monkeypatch.setattr(sb, "_launch", launch)
    io = changing_io(launch, [OLD], [OLD, NEW], foreground=37)
    assert await sb.open_browser(io) == OLD
    sb.gui.SetWindowPos.assert_not_called()
    assert await sb.open_browser(io, present=True) == OLD
    assert sb.gui.SetWindowPos.call_args.args[:2] == (OLD["hwnd"], sb.C.HWND_TOP)
    assert sb.gui.SetWindowPos.call_args.args[-1] & sb.C.SWP_NOACTIVATE
    launch.assert_not_called()
    io.activate.assert_not_called()


@pytest.mark.asyncio
async def test_explicit_fresh_requires_new_hwnd_but_not_new_pid(monkeypatch):
    launch = Mock(return_value=Mock(pid=303))
    io = sequence_io(launch, OTHER, NEW)
    monkeypatch.setattr(sb, "_launch", launch)
    assert await sb.open_browser(io, fresh=True) == NEW
    launch.assert_called_once_with(CHROME, "", fresh=True)
    io.activate.assert_not_called()
    io.click.assert_not_called()


@pytest.mark.asyncio
async def test_reuse_bound_browser_then_new_window(monkeypatch):
    launch = Mock()
    io = sequence_io(launch, NEW, target=OLD["hwnd"])
    monkeypatch.setattr(sb, "_launch", launch)
    assert await sb.open_browser(io) == OLD
    launch.assert_not_called()
    assert await sb.open_browser(io, fresh=True) == NEW
    launch.assert_called_once_with(CHROME, "", fresh=True)


@pytest.mark.asyncio
async def test_explicit_choice_wins_over_prior_binding(monkeypatch):
    launch = Mock()
    io = sequence_io(launch, OTHER, target=OLD["hwnd"])
    monkeypatch.setattr(sb, "_launch", launch)
    assert await sb.open_browser(io, browser="Edge") == OTHER
    launch.assert_called_once_with(EDGE, "", fresh=False)


@pytest.mark.asyncio
async def test_search_launch_with_existing_window(monkeypatch):
    launch = Mock()
    changed = {**OLD, "title": "火山引擎 FORCE 大会_360搜索 - Google Chrome"}
    io = changing_io(launch, [OLD], [changed], target=OLD["hwnd"])
    monkeypatch.setattr(sb, "_launch", launch)
    assert await sb.open_browser(io, query="火山引擎 FORCE 大会") == changed
    assert launch.call_count == 1
    assert launch.call_args.kwargs == {"fresh": False}
    assert parse_qs(urlsplit(launch.call_args.args[1]).query)["q"] == ["火山引擎 FORCE 大会"]


@pytest.mark.asyncio
async def test_cancellation_never_replays(monkeypatch):
    launch = Mock()
    io = sequence_io(launch, NEW)
    monkeypatch.setattr(sb, "_launch", launch)
    with pytest.raises(asyncio.CancelledError):
        await sb.open_browser(io, cancelled=lambda: True)
    launch.assert_not_called()
    with pytest.raises(asyncio.CancelledError):
        await sb.open_browser(io, fresh=True, cancelled=lambda: launch.called)
    assert launch.call_count == 1


@pytest.mark.asyncio
async def test_unknown_or_multiple_new_windows(monkeypatch):
    launch = Mock()
    monkeypatch.setattr(sb, "_launch", launch)
    with pytest.raises(RuntimeError, match="暂未确认"):
        await sb.open_browser(sequence_io(launch, OTHER), fresh=True, timeout=0)
    launch.reset_mock()
    with pytest.raises(RuntimeError, match="多个"):
        result = {**NEW, "title": "网页搜索_360搜索"}
        await sb.open_browser(
            sequence_io(launch, result, {**result, "hwnd": 32}), fresh=True, query="网页搜索", timeout=0
        )


@pytest.mark.asyncio
async def test_existing_without_binding_uses_matching_foreground_or_z_order(monkeypatch):
    launch = Mock()
    monkeypatch.setattr(sb, "_launch", launch)
    io = changing_io(launch, [OLD, OTHER, NEW], [], foreground=30)
    assert await sb.open_browser(io) == OTHER
    assert await sb.open_browser(io, browser="Chrome") == OLD
    io.target = NEW["hwnd"]
    assert await sb.open_browser(io) == NEW
    io.target = 0
    io.foreground.return_value = 0
    assert await sb.open_browser(io) == OLD
    launch.assert_not_called()
    io.activate.assert_not_called()


@pytest.mark.asyncio
async def test_cold_start_has_no_new_window_switch_and_serializes(monkeypatch):
    launch = Mock()
    monkeypatch.setattr(sb, "_launch", launch)
    io = changing_io(launch, [], [NEW])
    results = await asyncio.gather(sb.open_browser(io), sb.open_browser(io))
    assert results == [NEW, NEW]
    launch.assert_called_once_with(CHROME, "", fresh=False)


@pytest.mark.asyncio
async def test_bound_window_beyond_enumeration_limit(monkeypatch):
    launch = Mock()
    monkeypatch.setattr(sb, "_launch", launch)
    io = Mock(target=OLD["hwnd"])
    io.windows.return_value = []
    io.window_info.return_value = OLD
    assert await sb.open_browser(io) == OLD
    launch.assert_not_called()


@pytest.mark.asyncio
async def test_unbound_minimized_prefers_nonminimized_then_restores_bound(monkeypatch):
    from galfdesk import window_ops

    launch = Mock()
    monkeypatch.setattr(sb, "_launch", launch)
    io = changing_io(launch, [OLD, NEW], [])
    minimized = {OLD["hwnd"]}
    sb.gui.IsIconic.side_effect = lambda h: h in minimized

    async def restore(owner, win, action, **kw):
        assert owner is io and win == OLD and action == "restore"
        minimized.clear()

    monkeypatch.setattr(window_ops, "set_window_state", restore)
    assert await sb.open_browser(io) == NEW
    assert minimized
    io.target = OLD["hwnd"]
    assert await sb.open_browser(io) == OLD
    assert not minimized
    launch.assert_not_called()


@pytest.mark.asyncio
async def test_minimized_restore_must_be_verified(monkeypatch):
    from galfdesk import window_ops

    launch = Mock()
    monkeypatch.setattr(sb, "_launch", launch)
    io = changing_io(launch, [OLD], [])
    sb.gui.IsIconic.return_value = True

    async def still_minimized(*args, **kw):
        return OLD

    monkeypatch.setattr(window_ops, "set_window_state", still_minimized)
    with pytest.raises(RuntimeError, match="恢复"):
        await sb.open_browser(io)
    launch.assert_not_called()


@pytest.mark.asyncio
async def test_search_follows_receiver_not_previous_target(monkeypatch):
    launch = Mock()
    monkeypatch.setattr(sb, "_launch", launch)
    result = {**NEW, "title": "火山引擎 FORCE 大会 - 360搜索"}
    other = {**OLD, "title": "无关网页 - Google Chrome"}
    io = changing_io(launch, [OLD, NEW], [other, result], target=OLD["hwnd"])
    assert await sb.open_browser(io, query="火山引擎 force大会", timeout=0) == result
    assert launch.call_count == 1


@pytest.mark.asyncio
async def test_same_results_do_not_open_another_tab(monkeypatch):
    launch = Mock()
    monkeypatch.setattr(sb, "_launch", launch)
    result = {**OLD, "title": "火山引擎 FORCE 大会_360搜索 - Google Chrome"}
    io = changing_io(launch, [result], [])
    assert await sb.open_browser(io, query="火山引擎 FORCE 大会", timeout=0) == result
    launch.assert_not_called()


@pytest.mark.asyncio
async def test_unverified_navigation_never_opens_an_extra_window(monkeypatch):
    launch = Mock()
    monkeypatch.setattr(sb, "_launch", launch)
    io = changing_io(launch, [OLD], [{**OLD, "title": "其他内容 - Google Chrome"}])
    for _ in range(2):
        with pytest.raises(RuntimeError, match="未重复"):
            await sb.open_browser(io, query="火山引擎", timeout=0)
    assert launch.call_count == 1


@pytest.mark.asyncio
async def test_pid_reuse_not_matched_on_new_title(monkeypatch):
    launch = Mock()
    monkeypatch.setattr(sb, "_launch", launch)
    monkeypatch.setattr(sb, "_birth", lambda pid: 10 if not launch.called else 12)
    io = changing_io(launch, [OLD], [{**OLD, "title": "火山引擎_360搜索"}])
    with pytest.raises(RuntimeError, match="未重复"):
        await sb.open_browser(io, query="火山引擎", timeout=0)
    assert launch.call_count == 1


@pytest.mark.asyncio
async def test_blank_new_tab_is_a_fixed_data_argument_only(monkeypatch):
    launch = Mock()
    monkeypatch.setattr(sb, "_launch", launch)
    blank = {**OLD, "title": "about:blank - Google Chrome"}
    io = changing_io(launch, [OLD], [blank])
    assert await sb.open_browser(io, new_tab=True, timeout=0) == blank
    launch.assert_called_once_with(CHROME, "about:blank", fresh=False)
    with pytest.raises(ValueError):
        await sb.open_browser(io, url="about:blank")


@pytest.mark.asyncio
async def test_url_tab_handoff(monkeypatch):
    async def fake_public(url):
        assert url == "https://example.com/"

    launch = Mock()
    monkeypatch.setattr(sb, "_launch", launch)
    monkeypatch.setattr(sb, "_public", fake_public)
    changed = {**OTHER, "title": "Example Domain - Microsoft Edge"}
    io = changing_io(launch, [OTHER, OLD], [changed, OLD], target=OTHER["hwnd"])
    assert await sb.open_browser(io, url="https://example.com/", timeout=0) == changed
    launch.assert_called_once_with(EDGE, "https://example.com/", fresh=False)
