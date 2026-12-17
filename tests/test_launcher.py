"""Unit tests use synthetic paths and HWNDs, never launch or restore applications."""

import asyncio
from pathlib import Path
from unittest.mock import Mock

import pytest

from galfdesk import launcher as l

WEIXIN = Path(r"D:\Program Files\Weixin\Weixin.exe")
WINDOW = {"hwnd": 44, "pid": 99, "exe": "Weixin.exe", "title": "微信"}


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    monkeypatch.setattr(l, "_RECENT", {})
    monkeypatch.setattr(l, "_LOCKS", {})
    monkeypatch.setattr(l, "_restore", Mock(side_effect=AssertionError("unexpected restore")))
    monkeypatch.setattr(l.subprocess, "Popen", Mock(side_effect=AssertionError("unexpected launch")))
    l._vendor.cache_clear()
    yield
    l._vendor.cache_clear()


@pytest.mark.parametrize(
    "name,expected",
    [
        ("WeChat", "微信"),
        ("weixin", "微信"),
        ("微信", "微信"),
        ("微信电脑版", "微信"),
        ("WXWork", "企业微信"),
        ("Excel", "Excel"),
        ("WPS Office", "WPS"),
        ("Word", "Word"),
        ("文件管理器", "文件资源管理器"),
        ("calc", "计算器"),
        ("Notepad", "记事本"),
        ("Paint", "画图"),
    ],
)
def test_aliases(name, expected):
    assert l.canonical_name(name) == expected


@pytest.mark.parametrize(
    "bad",
    [
        "cmd",
        "WeChat.exe",
        "微信 -x",
        "文件资源管理器 /select,C:",
        "runas",
        "微信\n",
        r"D:\Apps\Weixin.exe",
        "微信.lnk",
        "微信&calc",
        "微信卸载",
        "QQ.exe -run",
        None,
    ],
)
def test_no_interpreters_paths_arguments_or_fuzzy_matches(bad):
    with pytest.raises(ValueError):
        l.canonical_name(bad)


def test_registry_first_without_start_menu_scan(monkeypatch):
    def reg(key, value=""):
        if key == r"Software\Tencent\Weixin" and value == "InstallPath":
            yield WEIXIN.parent

    monkeypatch.setattr(l, "_reg", reg)
    monkeypatch.setattr(l, "_verified", lambda path, _: path if path == WEIXIN else None)
    monkeypatch.setattr(l, "_links", Mock(side_effect=AssertionError("unnecessary menu scan")))
    assert l.resolve_application("WeChat") == WEIXIN


def test_shortcut_metadata_only(monkeypatch):
    link = Mock()
    link.QueryInterface.return_value.GetFlags.return_value = 0
    link.GetArguments.return_value = ""
    link.GetPath.return_value = (str(WEIXIN), None)
    monkeypatch.setattr(l.pythoncom, "CoCreateInstance", Mock(return_value=link))
    path = Path(r"C:\ProgramData\Start Menu\微信.lnk")
    assert l._shortcut(path) == WEIXIN
    link.GetArguments.return_value = "--some-switch"
    assert l._shortcut(path) is None
    link.GetArguments.return_value = ""
    link.QueryInterface.return_value.GetFlags.return_value = l.shellcon.SLDF_RUNAS_USER
    assert l._shortcut(path) is None
    link.Resolve.assert_not_called()


def test_shortcut_target_verification(monkeypatch):
    app = l._spec("微信")
    monkeypatch.setattr(l, "_local", lambda _: True)
    monkeypatch.setattr(Path, "resolve", lambda self, **kw: self)
    monkeypatch.setattr(Path, "is_file", lambda self: True)
    for bad in ("cmd.exe", "Weixin.cmd", "Weixin.bat", "微信.lnk", "powershell.exe"):
        assert not l._verified(WEIXIN.with_name(bad), app)


def test_vendor_and_renamed_executable(monkeypatch):
    metadata = {"CompanyName": "Tencent", "OriginalFilename": "cmd.exe"}
    monkeypatch.setattr(
        l.api,
        "GetFileVersionInfo",
        lambda _, k: [(1, 2)] if k.endswith("Translation") else metadata[k.split("\\")[-1]],
    )
    monkeypatch.setattr(l, "_signed", lambda p: True)
    assert l._vendor(WEIXIN, 1, 1, 1) == ""
    metadata["OriginalFilename"] = "Weixin.exe"
    monkeypatch.setattr(l, "_signed", lambda p: False)
    assert l._vendor(WEIXIN, 1, 1, 2) == ""
    monkeypatch.setattr(l, "_signed", lambda p: True)
    assert l._vendor(WEIXIN, 1, 1, 3) == "tencent"


def test_no_shell_or_arguments(monkeypatch):
    run = Mock()
    monkeypatch.setattr(l.subprocess, "Popen", run)
    l._launch(WEIXIN)
    args, kwargs = run.call_args
    assert args == ([str(WEIXIN)],)
    assert kwargs["executable"] == str(WEIXIN)
    assert kwargs["shell"] is False
    assert kwargs["startupinfo"].wShowWindow == l.C.SW_SHOWNOACTIVATE


def test_title_does_not_match_and_login_is_not_actionable(monkeypatch):
    app = l._spec("微信")
    assert not l._matches(app, {**WINDOW, "exe": "notepad.exe"})
    monkeypatch.setattr(l, "_matches", lambda *_: True)
    monkeypatch.setattr(l.gui, "IsWindowVisible", lambda h: True)
    monkeypatch.setattr(l.gui, "GetAncestor", lambda h, _: h)
    monkeypatch.setattr(l.gui, "GetClassName", lambda h: "WeChatLoginWndForPC")
    io = Mock()
    io.windows.return_value = [WINDOW]
    with pytest.raises(ValueError, match="登录"):
        l._find(app, io)


@pytest.mark.asyncio
async def test_existing_window_is_reused(monkeypatch):
    monkeypatch.setattr(l, "_find", lambda *_: (WINDOW, False))
    assert await l.open_application("微信", Mock()) == WINDOW


@pytest.mark.asyncio
async def test_minimized_window_is_restored_without_activation(monkeypatch):
    io = Mock()
    io.window_info.return_value = WINDOW
    restore = Mock()
    monkeypatch.setattr(l, "_restore", restore)
    monkeypatch.setattr(l, "_find", Mock(side_effect=[(WINDOW, True), (WINDOW, False)]))
    assert await l.open_application("WeChat", io) == WINDOW
    restore.assert_called_once_with(WINDOW["hwnd"], l.C.SW_SHOWNOACTIVATE)
    io.activate.assert_not_called()


@pytest.mark.asyncio
async def test_tray_or_cold_start_once_and_wait_for_actual_window(monkeypatch):
    launch = Mock()
    monkeypatch.setattr(l, "_launch", launch)
    monkeypatch.setattr(l, "resolve_application", lambda _: WEIXIN)
    monkeypatch.setattr(l, "_find", lambda *_: (WINDOW, False) if launch.called else (None, False))
    both = await asyncio.gather(
        l.open_application("微信", Mock()), l.open_application("weixin", Mock())
    )
    assert both == [WINDOW, WINDOW]
    launch.assert_called_once_with(WEIXIN)


@pytest.mark.asyncio
async def test_no_success_or_duplicate_launch_when_no_window_appears(monkeypatch):
    launch = Mock()
    monkeypatch.setattr(l, "_launch", launch)
    monkeypatch.setattr(l, "resolve_application", lambda _: WEIXIN)
    monkeypatch.setattr(l, "_find", lambda *_: (None, False))
    for _ in range(2):
        with pytest.raises(ValueError, match="未确认"):
            await l.open_application("微信", Mock(), timeout=0)
    launch.assert_called_once_with(WEIXIN)


@pytest.mark.asyncio
async def test_cancel_before_launch_and_during_window_poll(monkeypatch):
    launch = Mock()
    monkeypatch.setattr(l, "_launch", launch)
    monkeypatch.setattr(l, "resolve_application", lambda _: WEIXIN)
    monkeypatch.setattr(l, "_find", lambda *_: (None, False))
    with pytest.raises(InterruptedError):
        await l.open_application("微信", Mock(), lambda: True)
    launch.assert_not_called()
    with pytest.raises(InterruptedError):
        await l.open_application("微信", Mock(), lambda: launch.called)
    launch.assert_called_once_with(WEIXIN)
