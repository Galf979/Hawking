"""Offline WPS host and actual visibility checks. No Windows operations."""

from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from galfdesk import presentation as p
from galfdesk import window_ops as w


@pytest.fixture
def desktop(monkeypatch):
    windows = {
        10: dict(hwnd=10, pid=120, exe="wps.exe", title="WPS Office"),
        11: dict(hwnd=11, pid=120, exe="wps.exe", title="Example.xlsx - WPS Office"),
        12: dict(hwnd=12, pid=122, exe="et.exe", title="Example2.xlsx"),
        13: dict(hwnd=13, pid=123, exe="EXCEL.EXE", title="Example3.xlsx"),
        14: dict(hwnd=14, pid=124, exe="wps.exe", title="Writer.docx"),
    }
    state = NS(windows=windows, foreground=10, cover=10, clock=0.0, stamp=1)
    state.io = NS(
        target=11,
        _created=500,
        foreground=lambda: state.foreground,
        windows=Mock(side_effect=lambda: list(windows.values())),
        window_info=lambda h: dict(windows[h]),
        window_at=lambda x, y: state.cover,
    )

    def identify(win):
        cls = {10: "Home", 11: "XLMAIN", 12: "WPSpreadsheets", 13: "XLMAIN", 14: "Writer"}[win["hwnd"]]
        return w._Identity(win["hwnd"], win["pid"], 1, 500, cls, win["exe"].casefold())

    monkeypatch.setattr(w, "_identify", identify)
    monkeypatch.setattr(w.launcher, "_running_image", lambda app, pid: True)
    state.gui = NS(IsIconic=lambda h: False, GetWindowLong=lambda *_: 0, SetWindowPos=Mock())
    monkeypatch.setattr(w, "gui", state.gui)
    monkeypatch.setattr(p, "gui", state.gui)
    monkeypatch.setattr(
        w, "_read", lambda *_: NS(visible=(0, 0, 1200, 900), work=(0, 0, 1200, 900), minimized=False)
    )
    monkeypatch.setattr(p, "_foreground", Mock())
    monkeypatch.setattr(p, "_restore", Mock())
    monkeypatch.setattr(p, "_request_focus", Mock())
    monkeypatch.setattr(
        p,
        "time",
        NS(monotonic=lambda: state.clock, sleep=lambda s: setattr(state, "clock", state.clock + s)),
    )
    monkeypatch.setattr(p, "win32api", NS(GetLastInputInfo=lambda: state.stamp))
    return state


@pytest.mark.asyncio
async def test_bound_sheet_wins_over_launcher_and_other_documents(desktop):
    for hwnd in (11, 12):
        desktop.io.target = hwnd
        for name in (
            "WPS",
            "WPS Office",
            "WPS表格",
            "WPS Spreadsheets",
            "WPSpreadsheets",
            "wps.exe",
            "et.exe",
        ):
            assert await w.select_window(desktop.io, name, preferred=10) == desktop.windows[hwnd]
    desktop.io.windows.assert_not_called()
    assert await w.select_window(desktop.io, "Excel") == desktop.windows[13]
    assert p.parse_present("你先把 WPS 放到那个最上层") == "WPS"
    assert p.parse_present("把 WPS 永久放在最上层") is None


@pytest.mark.asyncio
async def test_sheet_matching_requires_evidence_and_verified_host(desktop, monkeypatch):
    for h in (10, 13, 14):
        assert await w.select_window(desktop.io, "WPS表格", current_only=True, preferred=h) is None
    monkeypatch.setattr(w.launcher, "_running_image", lambda *_: False)
    assert await w.select_window(desktop.io, "WPS") is None


@pytest.mark.asyncio
async def test_active_but_occluded_attempts_one_normal_raise_and_verifies(desktop):
    desktop.foreground = 11
    win = desktop.windows[11].copy()
    assert p.visibility(desktop.io, win) is None

    def lift(hwnd, after, x, y, width, height, flags):
        assert hwnd == 11 and after == p.C.HWND_TOP and flags & p.C.SWP_NOACTIVATE
        desktop.cover = hwnd

    desktop.gui.SetWindowPos.side_effect = lift
    assert await p.present_window(desktop.io, win) == "active"
    desktop.gui.SetWindowPos.assert_called_once()
    p._foreground.assert_not_called()
    assert p.visibility(desktop.io, win) == "active"
    desktop.foreground = 10
    assert p.visibility(desktop.io, win) == "visible"
    desktop.io.window_at = lambda x, y: 11 if x < 980 else 10
    assert p.visibility(desktop.io, win) is None


@pytest.mark.asyncio
async def test_same_hwnd_switched_workbook_cannot_count_as_success(desktop):
    win = desktop.windows[11].copy()
    desktop.windows[11]["title"] = "Different.xlsx - WPS Office"
    assert p.visibility(desktop.io, win) is None
    with pytest.raises(ValueError, match="变更"):
        await p.present_window(desktop.io, win)
    p._foreground.assert_not_called()
    desktop.gui.SetWindowPos.assert_not_called()


@pytest.mark.asyncio
async def test_takeover_prevents_z_order_retry(desktop):
    p._foreground.side_effect = lambda h: setattr(desktop, "stamp", 2)
    with pytest.raises(ValueError, match="停止"):
        await p.present_window(desktop.io, desktop.windows[11])
    desktop.gui.SetWindowPos.assert_not_called()
    p._request_focus.assert_not_called()
