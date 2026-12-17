"""No application activation or COM calls. Test cancellation, identity and outcome separately."""

from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import live_sheet as ls
from galfdesk.cell_art import CellGrid
from galfdesk.virtual import VirtualRuntime, VirtualTurn


@pytest.fixture
def sheet_session(monkeypatch):
    win = {"pid": 3, "hwnd": 4}
    sheet = NS(Name="Page1", Index=1)
    app = NS(ActiveSheet=sheet, ActiveWorkbook=NS(FullName="File"), ActiveWindow=NS(Hwnd=10))
    identity = ls.SheetIdentity(4, 3, "WPS表格", 10, "File", "Page1", 1)
    paints = {}

    def area(address):
        return NS(Interior=paints.setdefault(address, NS(Pattern=1, Color=None)))

    sheet.Range = area
    io = NS(window_info=lambda h: win)
    monkeypatch.setattr(ls, "_session", lambda w: nullcontext((app, identity)))
    monkeypatch.setattr(ls, "_belongs", lambda *a: True)
    monkeypatch.setattr(ls, "_layout", lambda *a: (1, 1))
    monkeypatch.setattr(ls, "_blank", lambda *a: None)
    monkeypatch.setattr(ls.presentation, "visibility", lambda *a: "active")
    grid = CellGrid((("#126C33", "#126C33"), ("#114578", "#33AA11")))
    return NS(args=(io, win, identity, grid), app=app, paints=paints)


def test_fill_verification_in_original_sheet(sheet_session):
    s = sheet_session
    progress = Mock()
    receipt = ls._paint(*s.args, lambda: False, progress)
    assert receipt["verified_cells"] == 4 and receipt["in_place"] and not receipt["saved"]
    assert progress.call_count == 2 and s.paints["A1:B1"].Color == 0x336C12
    assert s.paints["A2:A2"].Color == 0x784511


@pytest.mark.parametrize("change", ["book", "sheet", "window", "cover", "cancel"])
def test_interrupt_does_not_transfer_fill_to_a_different_document(sheet_session, change, monkeypatch):
    s = sheet_session
    abort = False

    def report(*a):
        nonlocal abort
        if change == "book":
            s.app.ActiveWorkbook.FullName = "Other"
        if change == "sheet":
            s.app.ActiveSheet.Name = "Other"
        if change == "window":
            s.app.ActiveWindow.Hwnd = 21
        if change == "cover":
            monkeypatch.setattr(ls.presentation, "visibility", lambda *a: None)
        if change == "cancel":
            abort = True

    with pytest.raises(InterruptedError if change == "cancel" else ValueError):
        ls._paint(*s.args, lambda: abort, report)
    assert s.paints["A1:B1"].Color == 0x336C12
    assert "A2:A2" not in s.paints


def test_nonempty_or_merged_sheet_not_overwritten():
    area = NS(MergeCells=False, Interior=NS(ColorIndex=-4142, Pattern=-4142))
    app = NS(WorksheetFunction=NS(CountA=Mock(return_value=1)))
    with pytest.raises(ValueError):
        ls._blank(app, area)
    app.WorksheetFunction.CountA.return_value = 0
    ls._blank(app, area)
    area.MergeCells = True
    with pytest.raises(ValueError):
        ls._blank(app, area)
    area.MergeCells = False
    area.Interior.ColorIndex = 5
    with pytest.raises(ValueError):
        ls._blank(app, area)


@pytest.mark.asyncio
async def test_no_lexical_gate_and_background_binding_never_replaces_presentation():
    r = VirtualRuntime(Mock(), None, Mock(), model_led=True, allowed={})
    r.armed = True
    t = VirtualTurn(r, r.generation, text="把它提到最上层，不然我看不见。")
    t.present_target = AsyncMock(side_effect=ValueError("被遮挡"))
    try:
        with pytest.raises(ValueError, match="被遮挡"):
            await t.operate("present_window", {"window": 7})
        t.present_target.assert_awaited_once_with("", 7)
        t.trail = [("present_window", False), ("focus_window", True)]
        with pytest.raises(ValueError):
            t.validate_finish()
        with pytest.raises(ValueError, match="前面"):
            await t.operate("excel_art", {"subject": "另做文件", "destination": "new_excel_file"})
        assert not t.result
    finally:
        await r.shutdown()


@pytest.mark.asyncio
async def test_promise_cannot_count_as_task_outcome():
    r = VirtualRuntime(Mock(), None, Mock(), model_led=True, allowed={})
    r.armed = True
    t = VirtualTurn(r, r.generation, text="我要求你在原来打开的窗口里去画，不要另外建一个。")
    try:
        with pytest.raises(ValueError):
            await t.operate("answer", {"text": "明白，我就在当前窗口里一步一步给你画。"})
        assert not t.result
    finally:
        await r.shutdown()
