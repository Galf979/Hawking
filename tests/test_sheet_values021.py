"""Literal row writes on in-memory fake ranges only. No processes or user data."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import sheet_values as rows
from galfdesk.runtime import ProtocolFailure

TASK = {"row": 1, "column": 1, "values": ["姓名甲", 50]}


class Cell:
    def __init__(self):
        self.MergeCells = self.HasArray = self.HasFormula = False
        self.Interior = NS(Pattern=-4142, ColorIndex=-4142)
        self.EntireRow = NS(Hidden=False)
        self.EntireColumn = NS(Hidden=False)
        self.NumberFormat = "General"
        self.raw = None
        self.writes = []
        self.after = lambda: None

    @property
    def Value2(self):
        return self.raw

    @Value2.setter
    def Value2(self, value):
        self.writes.append(value)
        if isinstance(value, str) and self.NumberFormat != "@":
            value = value.removeprefix("'")
        self.raw = value
        self.after()


@pytest.fixture
def table(monkeypatch):
    win = {"pid": 33, "hwnd": 8, "exe": "wps.exe", "title": "单测.xlsx - WPS 表格"}
    cells = {}
    sheet = NS(
        Rows=NS(Count=100),
        Columns=NS(Count=1024),
        Range=lambda address: cells.setdefault(address, Cell()),
    )
    app = NS(ActiveSheet=sheet, WorksheetFunction=NS(CountA=lambda c: int(c.Value2 is not None)))
    identity = rows.sheets.SheetIdentity(8, 33, "WPS表格", 29, "单测.xlsx", "Sheet", 1)
    io = NS(target=8, window_info=Mock(return_value=win))
    state = NS(
        cells=cells,
        sheet=sheet,
        app=app,
        io=io,
        win=win,
        identity=identity,
        token=101,
        visible=True,
        stopped=False,
    )
    monkeypatch.setattr(rows.window_ops, "_identify", lambda w: state.token)
    monkeypatch.setattr(rows.presentation, "visibility", lambda *a: state.visible)
    monkeypatch.setattr(rows.sheets, "_session", lambda w: nullcontext((app, state.identity)))
    monkeypatch.setattr(rows.sheets, "_identity", lambda *a: state.identity)
    with ThreadPoolExecutor(max_workers=1) as executor:
        runtime = NS(
            io=io,
            screen=NS(allowed=None),
            armed=True,
            operator=executor,
            worker_stopped=lambda t, abort: abort.is_set() or state.stopped,
            before_action=AsyncMock(),
        )
        state.turn = NS(
            runtime=runtime,
            check=Mock(),
            identity=Mock(),
            target=win,
            first_action=None,
            speech_revision=0,
            dispatch_check=Mock(),
            confirm=AsyncMock(),
            pending_change=None,
            uncertain=set(),
        )
        yield state


@pytest.mark.parametrize(
    "value",
    [
        "=A1",
        "＝SUM(1)",
        " @formula",
        " ＋12",
        "−1",
        "'=cmd",
        "\tname",
        "\n=1",
        "\ufeff=1",
        "",
        "   ",
        "sk-abcdefghi123",
        "a" * 501,
        None,
        False,
        {"value": 1},
        [1],
        10**15,
        float("nan"),
        float("-inf"),
        1.0000000000000002,
    ],
)
def test_plain_values_only(value):
    with pytest.raises(ValueError):
        rows.validate({**TASK, "values": [value]})


@pytest.mark.parametrize(
    "invalid",
    [
        {"row": 0},
        {"row": True},
        {"row": 1048577},
        {"column": 0},
        {"column": 16384},
        {"column": 1.5},
        {"values": []},
        {"values": [0] * 33},
        {"values": "abc"},
        {"formula": "A1"},
    ],
)
def test_numeric_bounds(invalid):
    with pytest.raises(ValueError):
        rows.validate({**TASK, **invalid})


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["none", "foreground", "tab", "after_raise", "speech", "covered"])
async def test_bound_sheet_foreground_recovery(table, change):
    t = table.turn
    t.runtime.system_pointer = True
    t.runtime.io.foreground = Mock(return_value=91)
    table.visible = False
    assert await rows.observe(t)

    async def present(win):
        assert win == table.win
        table.visible = change != "covered"
        if change == "speech":
            t.speech_revision += 1
        if change == "after_raise":
            table.identity = replace(table.identity, sheet="Other")

    t.present_selected = AsyncMock(side_effect=present)
    if change == "tab":
        table.identity = replace(table.identity, sheet="Other")
    if change == "foreground":
        t.runtime.io.foreground.return_value = 99
    if change == "none":
        await rows.write_row(t, TASK)
        assert t.row_receipt["count"] == 2
    else:
        with pytest.raises(ValueError):
            await rows.write_row(t, TASK)
        assert not any(c.writes for c in table.cells.values())
    assert t.present_selected.await_count == (0 if change in ("tab", "foreground") else 1)


@pytest.mark.asyncio
async def test_exact_range_types_and_scoped_receipt(table):
    t = table.turn
    assert await rows.observe(t)
    result = await rows.write_row(t, TASK)
    assert t.row_revision == t.speech_revision
    assert t.row_receipt == {"hwnd": 8, "pid": 33, "row": 1, "column": 1, "count": 2, "range": "A1:B1"}
    assert "姓名甲" not in result and "50" not in result and "尚未保存" in result
    assert set(table.cells) == {"A1", "B1"}
    assert table.cells["A1"].Value2 == "姓名甲"
    assert table.cells["B1"].Value2 == 50 and type(table.cells["B1"].Value2) is int
    assert all(len(c.writes) == 1 for c in table.cells.values())
    with pytest.raises(ProtocolFailure):
        await rows.write_row(t, TASK)
    assert all(len(c.writes) == 1 for c in table.cells.values())


@pytest.mark.asyncio
async def test_text_id_and_signed_amount(table):
    assert await rows.observe(table.turn)
    table.sheet.Range("AA6").NumberFormat = "0.00"
    await rows.write_row(table.turn, {"row": 6, "column": 26, "values": ["0018", -3.25]})
    assert table.cells["Z6"].Value2 == "0018"
    assert table.cells["AA6"].Value2 == -3.25
    assert table.cells["AA6"].NumberFormat == "0.00"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "issue", ["content", "formula", "array", "merge", "text", "date", "color", "hidden", "count"]
)
async def test_refuses_unsafe_second_cell_before_first_write(table, issue):
    cell = table.sheet.Range("B1")
    if issue == "content":
        cell.raw = "已有数据"
    if issue == "formula":
        cell.HasFormula = True
    if issue == "array":
        cell.HasArray = True
    if issue == "merge":
        cell.MergeCells = True
    if issue == "text":
        cell.NumberFormat = "@"
    if issue == "date":
        cell.NumberFormat = "yyyy-mm-dd"
    if issue == "color":
        cell.Interior.ColorIndex = 7
    if issue == "hidden":
        cell.EntireRow.Hidden = True
    if issue == "count":
        table.app.WorksheetFunction.CountA = lambda c: int(c is cell)
    t = table.turn
    assert await rows.observe(t)
    with pytest.raises(ValueError):
        await rows.write_row(t, TASK)
    assert not any(c.writes for c in table.cells.values())
    assert not t.uncertain


@pytest.mark.asyncio
async def test_unsupported_and_isolated_views_never_attach(table, monkeypatch):
    blocked = Mock(side_effect=AssertionError("must not inspect"))
    monkeypatch.setattr(rows.sheets, "_session", blocked)
    t = table.turn
    t.runtime.screen.allowed = {8: 33}
    assert not await rows.observe(t)
    with pytest.raises(ProtocolFailure):
        await rows.write_row(t, TASK)
    t.runtime.screen.allowed = None
    t.target = {**table.win, "exe": "other.exe"}
    assert not await rows.observe(t)
    with pytest.raises(ValueError):
        await rows.write_row(t, TASK)
    blocked.assert_not_called()


@pytest.mark.asyncio
async def test_unverified_wps_tab_is_not_a_sheet(table, monkeypatch):
    t = table.turn
    assert await rows.observe(t)
    monkeypatch.setattr(rows.sheets, "_session", Mock(side_effect=ValueError("not a worksheet")))
    assert not await rows.observe(t)
    with pytest.raises(ValueError):
        await rows.write_row(t, TASK)
    assert not table.cells


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["sheet", "file", "pid", "process", "revision", "cover", "rows", "bound", "cancel"]
)
async def test_binding_cannot_drift(table, change):
    t = table.turn
    assert await rows.observe(t)
    if change == "sheet":
        table.identity = replace(table.identity, sheet="Other")
    if change == "file":
        table.identity = replace(table.identity, file="Other")
    if change == "pid":
        table.identity = replace(table.identity, pid=77)
    if change == "process":
        table.token += 1
    if change == "revision":
        t.speech_revision += 1
    if change == "cover":
        table.visible = False
    if change == "rows":
        table.sheet.Rows.Count = 0
    if change == "bound":
        table.io.target = 90
    if change == "cancel":
        table.stopped = True
    with pytest.raises((ValueError, InterruptedError)):
        await rows.write_row(t, TASK)
    assert not any(c.writes for c in table.cells.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["user", "cancel", "change", "revision", "conversion", "dispatch"])
async def test_incomplete_row_never_replayed(table, event):
    t = table.turn
    first, second = table.sheet.Range("A1"), table.sheet.Range("B1")

    def after_first():
        if event == "user":
            second.raw = "新的用户输入"
        if event == "cancel":
            table.stopped = True
        if event == "change":
            table.identity = replace(table.identity, index=2)
        if event == "revision":
            t.speech_revision += 1

    def after_second():
        if event == "conversion":
            second.raw = "50"
        if event == "dispatch":
            raise RuntimeError("do not log")

    first.after, second.after = after_first, after_second
    assert await rows.observe(t)
    with pytest.raises(ProtocolFailure, match="1 格") as problem:
        await rows.write_row(t, TASK)
    assert "do not log" not in str(problem.value)
    assert first.writes == ["姓名甲"]
    assert len(second.writes) == int(event in ("conversion", "dispatch"))
    if event == "user":
        assert second.raw == "新的用户输入"
    assert "write_row" in t.uncertain and not hasattr(t, "row_receipt")
    with pytest.raises(ProtocolFailure):
        await rows.write_row(t, TASK)
    assert first.writes == ["姓名甲"]


@pytest.mark.asyncio
async def test_cancel_pending_worker_never_enters_second_cell(table):
    t = table.turn
    entered, release = threading.Event(), threading.Event()

    def block():
        entered.set()
        release.wait(2)

    table.sheet.Range("A1").after = block
    assert await rows.observe(t)
    task = asyncio.create_task(rows.write_row(t, TASK))
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    await asyncio.get_running_loop().run_in_executor(t.runtime.operator, lambda: None)
    assert table.cells["B1"].writes == []
    assert "write_row" in t.uncertain
