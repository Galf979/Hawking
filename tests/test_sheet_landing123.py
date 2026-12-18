"""Blocks typed into a spreadsheet: where formulas land, and the replies that drive them."""

import pytest

from galfdesk import planner
from galfdesk import screen_input as si


def column(*values):
    return [[v] for v in values]


ROWS = [f"=B{i}*C{i}" for i in range(2, 12)]


def test_a_forgotten_header_shifts_the_column_and_is_refused():
    # Seen live: the name box moved to D1, the header was forgotten, every amount landed one row
    # up and the total became a circular reference in D11.
    message = si._formula_landing("D1", column(*ROWS, "=SUM(D2:D11)"))
    assert "错开了 1 行" in message and "=B2*C2 会落在 D1" in message and "从 D2 开始" in message
    assert "循环引用" in message


@pytest.mark.parametrize(
    ("start", "block"),
    [
        ("D1", column("金额", *ROWS, "=SUM(D2:D11)")),
        ("D2", column(*ROWS, "=SUM(D2:D11)")),
        ("B5", column("=AVERAGE(B1:B4)")),
        ("D2", column("=B2*$F$1", "=B3*$F$1")),
        ("D2", column("=LOG10(B2)", "=LOG10(B3)")),
        ("D1", column("=Sheet2!B2", "=Sheet2!B3")),
        ("F1", column("=A11*2", "=A12*2")),  # data elsewhere: a large distance is deliberate
        ("A1", [["星辰科技", "1690"], ["蓝海物流", "1012"]]),
        ("D2", column('="B3"&C2', '="B4"&C3')),
    ],
)
def test_formulas_that_land_where_they_refer_pass(start, block):
    assert si._formula_landing(start, block) == ""


@pytest.mark.parametrize(
    ("start", "block"),
    [("D12", column("=SUM(D2:D12)")), ("D12", column("=SUM(D:D)")), ("C3", column("=C3+1"))],
)
def test_a_formula_that_refers_to_its_own_cell_is_refused(start, block):
    assert "循环引用" in si._formula_landing(start, block)


def test_starting_one_row_low_is_refused_too():
    message = si._formula_landing("D3", column("=B2*C2", "=B3*C3"))
    assert "错开了 1 行" in message and "从 D2 开始" in message


def test_an_unknown_start_is_not_judged():
    assert si._formula_landing(None, column("=SUM(D2:D11)")) == ""


def test_the_landing_range_of_a_block():
    assert si._landing("D1", column(*ROWS)) == "D1:D10"
    assert si._landing("A1", [["a", "1"], ["b", "2"]]) == "A1:B2"
    assert si._landing("B5", [["x"]]) == "B5"


class Turn:
    schema = {"key_sequence": {}, "press": {}, "click_control": {}, "write_text": {}}
    elements = {73: {"role": "button", "name": "确定"}}


def test_repeated_arrow_keys_in_one_batch_become_one_sequence():
    steps = [{"name": "press", "arguments": {"keys": "down"}} for _ in range(3)]
    assert planner._merge_keys(Turn(), steps) == [{"name": "key_sequence", "arguments": {"keys": "down down down"}}]


@pytest.mark.parametrize("first", ["delete", "enter", "ctrl+c", "f2"])
def test_keys_with_an_effect_are_never_merged(first):
    steps = [{"name": "press", "arguments": {"keys": first}}, {"name": "press", "arguments": {"keys": "down"}}]
    assert planner._merge_keys(Turn(), steps) == steps


def test_a_reply_without_a_tool_name_uses_the_one_its_arguments_fit():
    tools = {"click_control": 1, "write_text": 1, "key_sequence": 1, "observe": 1}
    click = {"arguments": {"id": 73}, "remaining": "关闭循环引用提示"}
    assert planner._infer_name(click, tools, Turn())["name"] == "click_control"
    assert planner._infer_name({"arguments": {"id": 74}}, tools, Turn()) == {"arguments": {"id": 74}}
    assert planner._infer_name({"arguments": {"text": "金额"}}, tools, Turn())["name"] == "write_text"
    assert planner._infer_name({"arguments": {"keys": "esc"}}, tools, Turn())["name"] == "key_sequence"
    assert "name" not in planner._infer_name({"arguments": {"id": 73, "x": 5}}, tools, Turn())


def test_a_fenced_reply_is_read_and_a_bare_list_is_a_batch():
    fenced = {"choices": [{"message": {"content": '```json\n{"name": "observe"}\n```'}}]}
    assert planner._decode_response(fenced) == {"name": "observe"}
    listed = {"choices": [{"message": {"content": '[{"name": "press", "arguments": {"keys": "down"}}]'}}]}
    assert planner._decode_response(listed) == {"actions": [{"name": "press", "arguments": {"keys": "down"}}]}
