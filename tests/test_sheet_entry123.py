"""A spreadsheet entry whose one-row path is not usable goes on with the general tools."""

from types import SimpleNamespace as NS

import pytest

from galfdesk import sheet_scope as s

EXCEL = {"exe": "EXCEL.EXE", "title": "工作簿1 - Excel", "hwnd": 1, "pid": 2}
CHAT = {"exe": "Feishu.exe", "title": "飞书", "hwnd": 3, "pid": 4}
GENERAL = ("click_control", "write_text", "press")


def turn(text, target=EXCEL, bound=False, general=False):
    return NS(
        original_request=text,
        target=target,
        row_binding=NS(sheet=1, window=1) if bound else None,
        row_general=general,
        workbook_sent=False,
    )


def test_bookkeeping_in_an_open_sheet_without_a_row_uses_the_general_tools():
    # Locked to write_row, which needs a named row, this could only ask back.
    t = turn("帮我在表格里记一下，张三，300 元")
    assert all(s.allowed(t, n) for n in GENERAL)
    assert not s.allowed(t, "draw_path") and not s.allowed(t, "write_row")


def test_bookkeeping_words_outside_a_spreadsheet_stay_locked():
    t = turn("帮我记账，午饭 35 元", target=CHAT)
    assert not any(s.allowed(t, n) for n in GENERAL)
    assert s.allowed(t, "clarify")


def test_a_named_row_with_a_bound_workbook_keeps_the_one_row_path():
    t = turn("在第 3 行登记张三 300 元", bound=True)
    assert s.fast_path(t) and s.allowed(t, "write_row")
    assert not any(s.allowed(t, n) for n in GENERAL)


def test_a_named_row_whose_workbook_could_not_be_bound_goes_on_with_the_general_tools():
    t = turn("在第 3 行登记张三 300 元", general=True)
    assert not s.fast_path(t)
    assert all(s.allowed(t, n) for n in GENERAL)


@pytest.mark.parametrize("text", ["开一个新的 Excel", "做个表格记账", "弄个新表格", "新建一个 Excel 表格", "来个新的工作簿"])
def test_plain_ways_to_ask_for_a_new_workbook(text):
    assert s.allowed(turn(text, target=CHAT), "new_workbook")


@pytest.mark.parametrize("text", ["打开一个表格", "不要新建表格", "把表格保存一下"])
def test_opening_or_refusing_is_not_a_new_workbook(text):
    assert not s.allowed(turn(text, target=CHAT), "new_workbook")
