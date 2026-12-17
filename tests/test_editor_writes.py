"""A document editor takes several distinct writes; form fields and exact repeats stay guarded.

Synthetic planner only. No real screenshot, application or outbound request.
"""

import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import planner


def step(tool, **kwargs):
    return {"name": tool, "arguments": kwargs}


@pytest.fixture
def session(monkeypatch):
    turn = NS(
        target={"hwnd": 1234, "pid": 9},
        elements={
            1: {"runtime_id": [42, 1], "role": "document", "name": "文档区"},
            2: {"runtime_id": [42, 2], "role": "edit", "name": "姓名"},
        },
        runtime=NS(
            enhance=True,
            question=None,
            screen=NS(
                window=NS(hwnd=1234, get=AsyncMock(return_value=NS(jpeg=b"synthetic"))), in_web=False
            ),
        ),
        snapshot={"active": "模拟编辑器"},
        schema={name: {"properties": {}} for name in ("click_control", "write_text", "finish")},
        trail=[],
        uncertain=set(),
        result=None,
        pending_change=None,
        check=Mock(),
        event=Mock(),
        recover_view=AsyncMock(return_value=True),
        observe=AsyncMock(return_value={"active": "模拟编辑器"}),
        sent=[],
        last_failure="",
        last_failure_name="",
    )

    async def execute(batch):
        (command,) = batch
        args = json.loads(command.arguments)
        turn.sent.append((command.name, args))
        if command.name == "finish":
            turn.result = {"mode": "finish"}
        turn.trail.append((command.name, True))
        return {"ok": True, "feedback": "已输入"}

    turn.apply = AsyncMock(side_effect=execute)
    response = AsyncMock()
    monkeypatch.setattr(planner, "request_json", response)
    monkeypatch.setattr(planner, "load_ark", lambda: pytest.fail("unexpected credentials read"))
    monkeypatch.setattr(planner, "_post", lambda *a: pytest.fail("unexpected outbound request"))
    return turn, response


def texts(turn):
    return [args["text"] for name, args in turn.sent if name == "write_text"]


@pytest.mark.asyncio
async def test_document_takes_distinct_edits_but_not_an_identical_repeat(session):
    turn, response = session
    response.side_effect = [
        step("write_text", id=1, text="苹果\n香蕉\n牛奶", mode="insert"),
        step("write_text", id=1, text="\n面包\n鸡蛋", mode="insert"),
        step("write_text", id=1, text="\n面包\n鸡蛋", mode="insert"),
        step("write_text", id=1, text="苹果\n香蕉\n酸奶\n面包\n鸡蛋", mode="replace"),
        step("finish", summary="已写好"),
    ]
    await planner.Planner("写一个购物清单").continue_task(turn)
    assert texts(turn) == ["苹果\n香蕉\n牛奶", "\n面包\n鸡蛋", "苹果\n香蕉\n酸奶\n面包\n鸡蛋"]
    assert turn.result["mode"] == "finish"


@pytest.mark.asyncio
async def test_notes_carry_facts_to_later_steps(session):
    turn, response = session
    response.side_effect = [
        {**step("click_control", id=2), "notes": ["第 2 页：运动 无线耳机 S1 ¥149", "Air 3 ¥699"]},
        {**step("click_control", id=1), "notes": "第 2 页：运动 无线耳机 S1 ¥149"},
        {**step("click_control", id=1), "notes": ["密码 sk-abcdefghijklmnop1234"]},
        step("finish", summary="已比较"),
    ]
    await planner.Planner("找到最便宜的无线耳机").continue_task(turn)
    payloads = [call.args[1] for call in response.call_args_list]
    assert "notes" not in payloads[0]
    assert payloads[1]["notes"] == ["第 2 页：运动 无线耳机 S1 ¥149", "Air 3 ¥699"]
    assert payloads[3]["notes"] == ["第 2 页：运动 无线耳机 S1 ¥149", "Air 3 ¥699"]


def test_notes_are_bounded():
    turn = NS()
    for i in range(30):
        planner._remember_notes(turn, [f"事实 {i}", "x" * 400, 5])
    assert len(turn._plan_notes) == planner._NOTES
    assert all(len(n) <= 140 for n in turn._plan_notes)
    assert turn._plan_notes[-1] == "事实 29"


@pytest.mark.asyncio
async def test_form_field_still_takes_one_write(session):
    turn, response = session
    response.side_effect = [
        step("write_text", id=2, text="王小明", mode="replace"),
        step("write_text", id=2, text="李四", mode="replace"),
        step("finish", summary="已填写"),
    ]
    await planner.Planner("姓名填王小明").continue_task(turn)
    assert texts(turn) == ["王小明"]
