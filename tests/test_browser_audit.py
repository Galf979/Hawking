"""Synthetic window and UIA objects only. No process, browser, disk or network operations."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, mock_open

import pytest

from tools import native_web_check as audit


@pytest.fixture(autouse=True)
def synthetic(monkeypatch):
    def forbid(*args, **kwargs):
        pytest.fail("unexpected external operation")

    monkeypatch.setattr(audit.system_browser, "open_browser", forbid)
    monkeypatch.setattr(audit.system_browser, "_launch", forbid)
    monkeypatch.setattr(audit.system_browser, "_public", forbid)
    monkeypatch.setattr(audit.accessibility, "dispatch_at", forbid)
    monkeypatch.setattr(audit.accessibility, "controls", forbid)
    monkeypatch.setattr(audit.accessibility, "_query", forbid)
    monkeypatch.setattr(audit.accessibility, "_snapshot", forbid)
    monkeypatch.setattr(audit.accessibility, "_walk", forbid)
    monkeypatch.setattr(audit.win32file, "GetDriveType", lambda _: audit.C.DRIVE_FIXED)
    gui = Mock()
    gui.EnumWindows.side_effect = lambda collect, ctx: [collect(h, ctx) for h in (2, 4, 7, 9)]
    gui.GetClassName.side_effect = lambda h: "Other" if h == 2 else "Chrome_WidgetWin_1"
    gui.IsWindowVisible.return_value = True
    gui.GetWindowPlacement.return_value = (0, audit.C.SW_SHOWMAXIMIZED)
    monkeypatch.setattr(audit, "gui", gui)
    native = Mock()
    native.window_info.side_effect = lambda h: {
        "hwnd": h,
        "pid": h + 10,
        "title": "private title",
        "exe": "chrome.exe" if h != 9 else "msedge.exe",
    }
    native.window_rect.return_value = (0, 0, 1024, 720)
    monkeypatch.setattr(audit, "NativeDesktop", native)
    monkeypatch.setattr(
        audit.system_browser,
        "_identity",
        lambda win: None if win["hwnd"] == 4 else ("private path", 123),
    )


def test_counts_one_verified_frame_only(monkeypatch):
    counts = dict(controls=6, in_document=3, hyperlink=2, button=1, edit=1)
    query = Mock(return_value=counts)
    monkeypatch.setattr(audit.accessibility, "_query", query)
    result = audit.audit()
    query.assert_called_once_with(audit._counts, 7, 17, (0, 0, 1024, 720))
    assert result == dict(ok=True, window_found=True, is_zoomed=True, **counts)
    assert all(type(value) in (int, bool) for value in result.values())
    assert [c.args[0] for c in audit.NativeDesktop.window_info.call_args_list] == [4, 7, 7]
    audit.NativeDesktop.activate.assert_not_called()


def test_no_window_no_inspection(monkeypatch):
    monkeypatch.setattr(audit.system_browser, "_identity", lambda _: None)
    assert not audit.audit()["window_found"]
    audit.NativeDesktop.window_rect.assert_not_called()


def test_no_private_window_inspection():
    audit.NativeDesktop.window_info.side_effect = lambda h: {"title": "无痕窗口"}
    assert not audit.audit()["window_found"]


def test_edge_existing_window(monkeypatch):
    monkeypatch.setattr(
        audit.system_browser, "_identity", lambda w: ("path", 123) if w["exe"] == "msedge.exe" else None
    )
    assert audit._first_browser()[0]["hwnd"] == 9


def test_no_text_or_value_access(monkeypatch):
    node = SimpleNamespace(
        CachedProcessId=17,
        CachedBoundingRectangle=SimpleNamespace(left=0, top=0, right=200, bottom=100),
    )
    monkeypatch.setattr(audit.accessibility, "_snapshot", lambda *_: (node, {}))
    doc = [(node, "Window"), (node, "Document")]
    paths = [
        doc,
        doc + [(node, "Hyperlink")],
        doc + [(node, "Edit")],
        doc + [(node, "Button")],
        [(node, "Window"), (node, "Button")],
        doc + [(node, "Text")],
    ]
    monkeypatch.setattr(audit.accessibility, "_walk", lambda *_: paths)
    assert audit._counts(None, None, 7, 17, (0, 0, 1024, 720)) == dict(
        controls=5, in_document=3, hyperlink=1, button=2, edit=1
    )


def test_window_change_discards_counts(monkeypatch):
    audit.NativeDesktop.window_rect.side_effect = [(0, 0, 1024, 720), (0, 0, 800, 600)]
    query = Mock(return_value={"controls": 100})
    monkeypatch.setattr(audit.accessibility, "_query", query)
    result = audit.audit()
    assert query.call_count == 1 and not result["ok"] and result["controls"] == 0


def test_provider_error_is_redacted(monkeypatch):
    monkeypatch.setattr(audit.accessibility, "_query", Mock(side_effect=OSError("private URL")))
    result = audit.audit()
    assert not result["ok"] and "private" not in json.dumps(result)


def test_click_explicitly_retired(capsys):
    with pytest.raises(SystemExit) as ex:
        audit._options(["--click"])
    assert ex.value.code == 2 and "已退役" in capsys.readouterr().err
    audit.gui.EnumWindows.assert_not_called()


def test_report_and_no_window_notice_are_aggregate_only(monkeypatch, capsys):
    report = mock_open()
    monkeypatch.setattr(audit.system_browser, "_identity", lambda _: None)
    monkeypatch.setattr(Path, "exists", lambda _: False)
    monkeypatch.setattr(Path, "open", report)
    assert audit.main(["--report", "mock.json"]) == 1
    output = capsys.readouterr()
    assert "未启动浏览器" in output.err and "private" not in output.out
    report.assert_called_once_with("x", encoding="utf8")
    report().write.assert_called_once_with(output.out)
    assert all(type(v) in (int, bool) for v in json.loads(output.out).values())


def test_refuse_existing_file(monkeypatch):
    monkeypatch.setattr(Path, "exists", lambda _: True)
    with pytest.raises(SystemExit) as ex:
        audit._options(["--report", "previous.json"])
    assert ex.value.code == 2
    audit.gui.EnumWindows.assert_not_called()


def test_remote_report_rejected_before_io(monkeypatch):
    monkeypatch.setattr(
        Path, "exists", Mock(side_effect=AssertionError("must not inspect remote path"))
    )
    with pytest.raises(SystemExit) as ex:
        audit._options(["--report", r"\\example.invalid\files\report.json"])
    assert ex.value.code == 2
