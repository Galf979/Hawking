"""No real shortcut enumeration, processes or UI in these tests."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import app_catalog as c
from galfdesk import system_browser

ROOT = Path(r"R:\Applications\Studio")
TARGET = ROOT / "Studio.exe"
ROW = c._Entry("Studio Office", True, TARGET, (8, 9, 10))
WIN = {"hwnd": 14, "pid": 70, "exe": "Studio.exe", "title": "Studio"}
WPS_ARGS = "/prometheus /fromksolaunch /from=desktop_shortcut"
BROWSER_ARGS = "--source-shortcut-location=desktop"


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    fail = Mock(side_effect=AssertionError("unexpected live access"))
    monkeypatch.setattr(c, "_links", fail)
    monkeypatch.setattr(c.gui, "EnumWindows", fail)
    for name in ("_launch", "_restore", "_image", "_vendor", "resolve_application"):
        monkeypatch.setattr(c.launcher, name, fail)
    clear = c._trusted.cache_clear
    clear()
    yield
    clear()


def catalog(monkeypatch, *rows):
    entries = {Path(f"folder{i}") / (row.name + ".lnk"): row for i, row in enumerate(rows)}
    monkeypatch.setattr(c, "_links", lambda: [(link, row.desktop) for link, row in entries.items()])
    monkeypatch.setattr(c, "_read", lambda link, desktop: entries[link])
    return c.Catalog()


def test_lazy_thread_safe_search_and_refresh(monkeypatch):
    scan = Mock(return_value={"studio office": ROW})
    monkeypatch.setattr(c, "_scan", scan)
    db = c.Catalog()
    scan.assert_not_called()
    with ThreadPoolExecutor(max_workers=5) as pool:
        matches = list(pool.map(db.search, ["Studio", "帮我打开Studio Office", "studo office"] * 4))
    assert matches == [[ROW.name]] * 12
    scan.assert_called_once()
    assert db.desktop_names() == [ROW.name]
    scan.return_value = {}
    db.refresh()
    assert db.search("Studio") == []


def test_search_limits_deduplication_and_conflicts(monkeypatch):
    menu = c.replace(ROW, desktop=False)
    second = c.replace(menu, name="Studio Pro", target=ROOT / "Pro.exe")
    db = catalog(monkeypatch, ROW, menu, second)
    assert db.search("Studio") == ["Studio Office", "Studio Pro"]
    assert db.search("Studio", 1) == [ROW.name]
    assert db.desktop_names() == [ROW.name]
    assert db.search("") == db.search("Studio", 0) == []
    conflict = catalog(monkeypatch, ROW, c.replace(menu, target=second.target))
    assert conflict.desktop_names() == conflict.search("Studio") == []


@pytest.mark.parametrize(
    "label",
    [
        "cmd",
        "Terminal",
        "PowerShell",
        "密码管理器",
        "安装向导",
        "Wallet",
        "Studio.exe",
        "Studio --arg",
        "Studio\n",
        "Studio & X",
        r"R:\Studio",
        "Windows Terminal",
        "Uninstall",
    ],
)
def test_unsafe_shortcut_labels(label):
    assert not c._name(label)


def test_manifest_and_header_deny_elevation_and_console():
    data = bytearray(160)
    data[:2] = b"MZ"
    data[60], data[64:68], data[84], data[86] = 64, b"PE\0\0", 70, 2
    data[88:90], data[156] = b"\x0b\x02", 2
    assert c._gui_header(BytesIO(data))
    data[156] = 3
    assert not c._gui_header(BytesIO(data))
    data[156], data[87] = 2, 0x20
    assert not c._gui_header(BytesIO(data))
    xml = b'<requestedExecutionLevel level="asInvoker" uiAccess="false"/>'
    assert c._ordinary_manifest(xml)
    for forbidden in (b"requireAdministrator", b"highestAvailable"):
        assert not c._ordinary_manifest(xml.replace(b"asInvoker", forbidden))
    assert not c._ordinary_manifest(xml.replace(b"false", b"true"))
    assert not c._ordinary_manifest(b"<app>" + xml + b"<autoElevate>true</autoElevate></app>")
    assert not c._ordinary_manifest(b"no manifest")


def test_unsigned_rejected_before_header_read(monkeypatch):
    monkeypatch.setattr(c.launcher, "_vendor", lambda *_: "")
    assert not c._trusted(TARGET, ROW.fingerprint)


def test_shortcut_flags_never_resolve_or_execute(monkeypatch):
    obj = Mock()
    flags = obj.QueryInterface.return_value.GetFlags
    flags.return_value = 0
    obj.GetPath.return_value = (str(TARGET), None)
    obj.GetArguments.return_value = ""
    monkeypatch.setattr(c.pythoncom, "CoInitializeEx", Mock())
    monkeypatch.setattr(c.pythoncom, "CoUninitialize", Mock())
    monkeypatch.setattr(c.pythoncom, "CoCreateInstance", Mock(return_value=obj))
    monkeypatch.setattr(c.api, "ExpandEnvironmentStrings", lambda value: value)
    link = ROOT / "Studio.lnk"
    assert c._shortcut(link) == (TARGET, "")
    for mask in (
        c.shellcon.SLDF_RUNAS_USER,
        c.shellcon.SLDF_RUN_WITH_SHIMLAYER,
        c.shellcon.SLDF_HAS_DARWINID,
        c.shellcon.SLDF_HAS_ARGS,
    ):
        flags.return_value = mask
        assert c._shortcut(link) is None
    obj.Resolve.assert_not_called()


@pytest.mark.parametrize(
    "exe,args",
    [
        ("ksolaunch.exe", WPS_ARGS),
        ("chrome.exe", BROWSER_ARGS),
        ("msedge.exe", BROWSER_ARGS),
    ],
)
def test_official_markers_are_exact_desktop_only_and_require_correct_vendor(monkeypatch, exe, args):
    launcher = ROOT / exe
    wps = ROOT / "version" / "office6" / "wps.exe"
    expected = wps if exe == "ksolaunch.exe" else launcher
    monkeypatch.setattr(c, "_regular", lambda _: True)
    monkeypatch.setattr(c, "_fingerprint", lambda _: ROW.fingerprint)
    monkeypatch.setattr(c, "_trusted", lambda *_: True)
    monkeypatch.setattr(c.launcher, "resolve_application", lambda _: wps)
    monkeypatch.setattr(c.launcher, "_vendor", lambda *_: "zhuhai kingsoft office software co.,ltd")
    monkeypatch.setattr(system_browser, "_verified", lambda path, _: path)
    link = ROOT / "Official.lnk"
    with monkeypatch.context() as patch:
        patch.setattr(Path, "is_file", lambda _: True)
        patch.setattr(c, "_shortcut", lambda _: (launcher, args))
        row = c._read(link, True)
        assert row.target == expected and not row.direct
        assert c._read(link, False) is None
        for bad in (args + " ", args + " --extra", "-arg"):
            patch.setattr(c, "_shortcut", Mock(return_value=(launcher, bad)))
            assert c._read(link, True) is None
        patch.setattr(c, "_shortcut", lambda _: (launcher, args))
        patch.setattr(c.launcher, "_vendor", lambda *_: "other")
        patch.setattr(system_browser, "_verified", lambda *_: None)
        assert c._read(link, True) is None


@pytest.mark.asyncio
async def test_exact_dispatch_only_no_duplicate_launch_and_no_arguments(monkeypatch):
    db = catalog(monkeypatch, ROW)
    launch = Mock()
    monkeypatch.setattr(c.launcher, "_launch", launch)
    monkeypatch.setattr(c, "_find", lambda *_: (WIN if launch.called else None, False))
    with pytest.raises(ValueError):
        await db.open("Studio", Mock())
    results = await asyncio.gather(*(db.open(ROW.name, Mock()) for _ in range(2)))
    assert results == [WIN, WIN]
    launch.assert_called_once_with(TARGET)


@pytest.mark.asyncio
async def test_icon_only_no_direct_fallback_and_existing_window_reused(monkeypatch):
    db = catalog(monkeypatch, c.replace(ROW, direct=False))
    click = AsyncMock()
    monkeypatch.setattr(c, "_find", lambda *_: (WIN if click.await_count else None, False))
    assert db.search("Studio") == [] and db.desktop_names() == [ROW.name]
    with pytest.raises(ValueError):
        await db.open(ROW.name, Mock())
    assert await db.open(ROW.name, Mock(), click=click) == WIN
    assert await db.open(ROW.name, Mock(), click=click) == WIN
    click.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_missing_desktop_or_changed_target_never_clicked(monkeypatch):
    click = AsyncMock()
    db = catalog(monkeypatch, c.replace(ROW, desktop=False))
    with pytest.raises(ValueError):
        await db.open(ROW.name, Mock(), click=click)
    db = catalog(monkeypatch, ROW)
    db.refresh()
    monkeypatch.setattr(c, "_read", lambda *_: c.replace(ROW, fingerprint=(9, 1, 8)))
    with pytest.raises(ValueError, match="变化"):
        await db.open(ROW.name, Mock(), click=click)
    click.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_and_failed_click_do_not_retry(monkeypatch):
    db = catalog(monkeypatch, ROW)
    click = AsyncMock(side_effect=ValueError("图标已消失"))
    monkeypatch.setattr(c, "_find", lambda *_: (None, False))
    with pytest.raises(InterruptedError):
        await db.open(ROW.name, Mock(), lambda: True, click=click)
    click.assert_not_awaited()
    with pytest.raises(ValueError, match="图标已消失"):
        await db.open(ROW.name, Mock(), click=click)
    click.assert_awaited_once_with()
    assert TARGET not in db._recent
    click.side_effect = InterruptedError("投递结果未知")
    with pytest.raises(InterruptedError):
        await db.open(ROW.name, Mock(), click=click)
    assert TARGET in db._recent


@pytest.mark.asyncio
async def test_failed_create_process_releases_dispatch_guard(monkeypatch):
    db = catalog(monkeypatch, ROW)
    launch = Mock(side_effect=ValueError("未创建进程"))
    monkeypatch.setattr(c.launcher, "_launch", launch)
    monkeypatch.setattr(c, "_find", lambda *_: (None, False))
    for _ in range(2):
        with pytest.raises(ValueError, match="未创建进程"):
            await db.open(ROW.name, Mock())
    assert launch.call_count == 2


def test_window_verification_uses_full_process_path_and_pid(monkeypatch):
    gui = Mock()
    gui.EnumWindows.side_effect = lambda fn, data: [fn(h, data) for h in (13, 14)]
    gui.GetAncestor.side_effect = lambda h, _: h
    gui.GetClassName.return_value = "Window"
    gui.IsIconic.return_value = gui.GetWindow.return_value = False
    gui.GetWindowLong.return_value = 0
    monkeypatch.setattr(c, "gui", gui)
    monkeypatch.setattr(c.win32process, "GetWindowThreadProcessId", lambda h: (0, h * 5))
    monkeypatch.setattr(c, "_fingerprint", lambda _: ROW.fingerprint)
    monkeypatch.setattr(c, "_dwm", lambda *_: 0)
    monkeypatch.setattr(c, "_birth", lambda _: 17)
    monkeypatch.setattr(
        c.launcher, "_image", lambda pid: TARGET if pid == 70 else ROOT / "other" / "Studio.exe"
    )
    io = Mock()
    io.window_info.return_value = WIN
    io.window_rect.return_value = (0, 0, 800, 600)
    assert c._find(ROW, io) == (WIN, False)
    assert all(call.args == (14,) for call in io.window_info.call_args_list)
    io.window_info.return_value = {**WIN, "pid": 50}
    assert c._find(ROW, io) == (None, False)
