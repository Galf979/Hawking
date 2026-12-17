"""File-manager style work: rows by name, ctrl/shift selection, focus-aware writes."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import accessibility, control, planner
from galfdesk import screen_input as si
from galfdesk.virtual import VirtualRuntime, VirtualTurn


def test_list_row_cells_give_way_to_the_row():
    cell = NS(CachedHasKeyboardFocus=False)
    rename = NS(CachedHasKeyboardFocus=True)
    assert accessibility._row_cell("Edit", ["Window", "List", "ListItem"], cell)
    assert not accessibility._row_cell("Edit", ["Window", "List", "ListItem"], rename)
    assert not accessibility._row_cell("Edit", ["Window", "Document", "ListItem"], cell)
    assert not accessibility._row_cell("Button", ["Window", "List", "ListItem"], cell)


def make_turn(system_pointer=True):
    r = VirtualRuntime(Mock(), None, Mock(), model_led=True, allowed={}, system_pointer=system_pointer)
    r.armed = True
    t = VirtualTurn(r, r.generation)
    t.target = dict(hwnd=15, pid=22)
    t.rectangle = (0, 0, 1000, 500)
    t.hit = lambda xy: xy
    t.elements = {1: dict(role="listitem", name="待办清单.txt", x=300, y=70, runtime_id=[1, 2])}
    t.confirm = AsyncMock()
    return r, t


@pytest.mark.asyncio
async def test_ctrl_click_by_id_holds_the_modifier(monkeypatch):
    r, t = make_turn()
    call = AsyncMock()
    monkeypatch.setattr(si, "perform", call)
    try:
        message = await t.dispatch_control("click_control", {"id": 1, "modifiers": "ctrl"})
        assert call.await_args.kwargs["modifiers"] == "ctrl"
        assert "ctrl" in message
    finally:
        await r.shutdown()


@pytest.mark.asyncio
async def test_modifiers_only_with_a_left_click(monkeypatch):
    r, t = make_turn()
    monkeypatch.setattr(si, "perform", AsyncMock())
    try:
        with pytest.raises(ValueError):
            await t.dispatch_control("click_control", {"id": 1, "button": "right", "modifiers": "ctrl"})
    finally:
        await r.shutdown()


@pytest.mark.asyncio
async def test_background_mode_refuses_modifier_clicks():
    r, t = make_turn(system_pointer=False)
    try:
        with pytest.raises(ValueError):
            await t.dispatch_control("click_control", {"id": 1, "modifiers": "shift"})
    finally:
        await r.shutdown()


@pytest.mark.asyncio
async def test_a_focused_field_is_not_clicked_again(monkeypatch):
    monkeypatch.setattr(si, "_check_key_focus", lambda win: (1, 2))
    assert await si._has_focus({"hwnd": 1}, {"runtime_id": [1, 2]})
    assert not await si._has_focus({"hwnd": 1}, {"runtime_id": [1, 3]})
    assert not await si._has_focus({"hwnd": 1}, {})

    def broken(win):
        raise ValueError("no focus")

    monkeypatch.setattr(si, "_check_key_focus", broken)
    assert not await si._has_focus({"hwnd": 1}, {"runtime_id": [1, 2]})


def test_partial_input_is_a_step_failure_not_a_stop():
    assert issubclass(si.PartialInput, ValueError)
    assert not issubclass(si.PartialInput, InterruptedError)


def test_id_less_writes_are_told_apart_by_the_focused_field():
    turn = NS(elements={}, runtime=NS(system_pointer=True), focus_rid=(42, 7))
    assert planner._control(turn, {"text": "归档"}) == "[42, 7]"
    assert planner._control(turn, {"keys": "f2"}) is None
    turn.focus_rid = None
    assert planner._control(turn, {"text": "归档"}) is None


def test_controller_keys_an_id_less_write_by_focus(monkeypatch):
    monkeypatch.setattr(control, "identity", lambda t: ("win", 15))
    turn = NS(elements={}, target={"hwnd": 15}, runtime=NS(system_pointer=True), focus_rid=(42, 7))
    c = control.Controller.__new__(control.Controller)
    c.t = turn
    assert c._field(None, {"text": "年度报告.docx"}) == (("win", 15), (42, 7))
    turn.focus_rid = None
    assert c._field(None, {"text": "年度报告.docx"}) is None


def test_cut_and_copy_buttons_are_recognised():
    for name in ("剪切", "复制", "复制(C)", "Copy", "cut (Ctrl+X)"):
        assert si._CLIP_BUTTON.match(name), name
    for name in ("复制路径", "粘贴", "Copy path", "剪切板"):
        assert not si._CLIP_BUTTON.match(name), name


@pytest.mark.asyncio
async def test_a_cut_button_marks_the_clipboard_as_the_turns_own(monkeypatch):
    serial = iter([7, 8])
    monkeypatch.setattr(si.keyboard_events, "clipboard_sequence", lambda: next(serial))
    turn = NS()
    assert await si._own_clipboard(turn, 6)
    assert turn._copied_stamp == 7 and turn._copy_attempted


def test_clipboard_receipts_count_as_progress():
    assert planner._RECEIPT.search("剪贴板已更新，未读取或记录其内容。")
    assert planner._RECEIPT.search("已粘贴本轮剪切或复制的内容，请从画面核对结果后继续。")


def test_opening_or_navigating_ends_a_batch():
    assert planner._final_step({"name": "click_control", "arguments": {"id": 3, "button": "double"}})
    assert planner._final_step({"name": "press", "arguments": {"keys": "alt+up"}})
    assert not planner._final_step({"name": "click_control", "arguments": {"id": 3, "modifiers": "ctrl"}})
    assert not planner._final_step({"name": "press", "arguments": {"keys": "ctrl+x"}})


def test_a_failure_that_sent_nothing_is_not_uncertain():
    assert not planner._ambiguous("未确认普通可编辑输入框，未向其他区域发送按键")
    assert not planner._ambiguous("焦点不在表格单元格，未输入")
    assert planner._ambiguous("已派发点击，结果未确认")
    assert planner._ambiguous("目标应用未及时响应，可能已生效")


def test_the_active_spreadsheet_cell_reports_only_its_address(monkeypatch):
    cell = NS(
        CurrentIsPassword=False,
        CurrentIsEnabled=True,
        CurrentProcessId=7,
        CurrentControlType=50029,
        CurrentClassName="XLSpreadsheetCell",
        CurrentName="D12",
        GetRuntimeId=lambda: (42, 12),
    )
    api = NS(GetFocusedElement=lambda: cell, ElementFromHandle=lambda h: NS(CurrentProcessId=7))
    lib = NS(**{f"UIA_{n}ControlTypeId": i for i, n in enumerate(accessibility._TYPES, 50000)})
    monkeypatch.setattr(accessibility, "_app_pids", lambda hwnd, pid: {7})
    assert accessibility._focused_field(api, lib, 1) == {"role": "cell", "address": "D12", "runtime_id": [42, 12]}
    cell.CurrentName = "合计 1385"  # never a value, only an address
    assert accessibility._focused_field(api, lib, 1) is None


def test_name_box_and_search_box_get_standard_labels():
    for name in ("名称框", "Name Box", "Microsoft 搜索", "编辑栏"):
        assert accessibility._UI_FIELD.match(name), name
    for name in ("字体", "张三", "发送给 李四"):
        assert not accessibility._UI_FIELD.match(name), name


def test_a_block_that_loses_the_grid_midway_reports_what_landed(monkeypatch):
    checks = iter([True, False] + [False] * 40)
    monkeypatch.setattr(si.accessibility, "_query", lambda fn, *a: next(checks))
    monkeypatch.setattr(si, "time", NS(sleep=lambda _: None))
    keys = []
    device = NS(press=lambda k: keys.append(k), type_text=lambda t: keys.append(t))
    with pytest.raises(si.PartialInput, match="前 1 行"):
        si._grid_text({"hwnd": 1}, "甲\t1\n乙\t2\n", device, lambda: None)
    assert keys == ["甲", "tab", "1", "enter"]
