"""Synthetic planner and fast-path recovery. No real screenshot, app or outbound request."""

import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import planner
from galfdesk.fast import Direct, Intent
from galfdesk.runtime import ProtocolFailure


def step(tool, **kwargs):
    return {"name": tool, "arguments": kwargs}


@pytest.fixture
def session(monkeypatch):
    # The UI may assign several temporary numbers to the same stable element.
    turn = NS(
        target={"hwnd": 1234, "pid": 9},
        elements={1: {"runtime_id": [42, 1]}, 2: {"runtime_id": [42, 2]}, 7: {"runtime_id": (42, 1)}},
        runtime=NS(
            enhance=True,
            question=None,
            screen=NS(
                window=NS(hwnd=1234, get=AsyncMock(return_value=NS(jpeg=b"synthetic"))), in_web=False
            ),
        ),
        snapshot={"active": "模拟窗口"},
        schema={
            name: {"properties": {}}
            for name in ("click_control", "click_point", "write_text", "finish", "clarify")
        },
        trail=[],
        uncertain=set(),
        result=None,
        pending_change=None,
        check=Mock(),
        event=Mock(),
        recover_view=AsyncMock(return_value=True),
        observe=AsyncMock(return_value={"active": "模拟窗口"}),
        sent=[],
        last_failure="",
        last_failure_name="",
        answers=[],
    )

    async def execute(batch):
        (command,) = batch
        args = json.loads(command.arguments)
        turn.sent.append((command.name, args))
        if command.name in ("finish", "clarify"):
            turn.result = {"mode": command.name}
        response = turn.answers.pop(0) if turn.answers else {"ok": True}
        turn.trail.append((command.name, response["ok"]))
        if not response["ok"]:
            turn.last_failure = response["feedback"]
            turn.last_failure_name = command.name
        return response

    turn.apply = AsyncMock(side_effect=execute)
    response = AsyncMock()
    monkeypatch.setattr(planner, "request_json", response)
    monkeypatch.setattr(planner, "load_ark", lambda: pytest.fail("unexpected credentials read"))
    monkeypatch.setattr(planner, "_post", lambda *a: pytest.fail("unexpected outbound request"))
    return turn, response


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["app", "window", "search"])
async def test_interrupted_is_terminal_and_never_described_as_launch_failure(tool):
    turn = NS(
        check=Mock(),
        trail=[],
        result=None,
        run_action=AsyncMock(side_effect=InterruptedError("unsafe raw text")),
    )
    direct = Direct(Intent(tool, "测试"), "测试")
    with pytest.raises(ProtocolFailure, match="中断") as caught:
        await direct.run(turn, None)
    assert "启动" not in str(caught.value) and "unsafe" not in str(caught.value)
    turn.run_action.assert_awaited_once()
    assert turn.trail == [(tool, False)] and turn.result is None


@pytest.mark.asyncio
async def test_interrupted_planner_never_requests_a_second_action(session):
    turn, response = session
    response.return_value = step("click_control", id=1)
    turn.apply.side_effect = InterruptedError
    with pytest.raises(ProtocolFailure, match="中断"):
        await planner.Planner("点击测试").continue_task(turn)
    turn.apply.assert_awaited_once()
    response.assert_awaited_once()
    turn.recover_view.assert_not_awaited()


@pytest.mark.asyncio
async def test_two_distinct_fields_and_no_second_write_after_reindex(session):
    turn, response = session
    response.side_effect = [
        step("write_text", id=1, text="甲", mode="replace"),
        step("write_text", id=7, text="另一份", mode="insert"),
        step("write_text", text="绕过编号的重复"),
        step("write_text", id=2, text="乙", mode="replace"),
        step("finish", summary="填写完成"),
    ]
    await planner.Planner("将甲、乙分别写入两格").continue_task(turn)
    assert [args["text"] for name, args in turn.sent if name == "write_text"] == ["甲", "乙"]
    assert turn.result["mode"] == "finish"


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["handoff", "unverified", "implicit", "uncertain", "pending"])
async def test_unknown_or_ambiguous_write_disables_further_writes(session, source):
    turn, response = session
    commands = []
    if source == "handoff":
        turn.trail = [("write_text", True)]
    elif source == "unverified":
        commands = [step("write_text", id=1, text="甲")]
        turn.answers = [{"ok": True, "verified": False}]
    elif source == "implicit":
        commands = [step("write_text", text="甲")]
    elif source == "uncertain":
        turn.uncertain.add("write_text")
    else:
        turn.pending_change = NS(name="write_text")
    response.side_effect = [
        *commands,
        step("write_text", id=2, text="乙"),
        step("clarify", question="需要核实？"),
    ]
    await planner.Planner("填写").continue_task(turn)
    assert "write_text" not in response.await_args_list[-2].args[1]["tools"]
    assert all(args.get("text") != "乙" for _, args in turn.sent)


@pytest.mark.asyncio
async def test_repeated_api_call_not_confused_with_different_button_or_target(session):
    turn, response = session
    response.side_effect = [
        step("click_control", id=1),
        step("click_control", id=7, button="left"),
        step("click_control", id=7, button="right"),
        step("click_control", id=2, button="right"),
        step("finish", summary="完成"),
    ]
    await planner.Planner("先左键，再分别右键").continue_task(turn)
    assert [(a["id"], a.get("button", "left")) for n, a in turn.sent if n == "click_control"] == [
        (1, "left"),
        (7, "right"),
        (2, "right"),
    ]
    turn.recover_view.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("web", "frame", "reason", "hint"),
    [
        (False, True, "找不到该控件，请重新观察", True),
        (False, True, "此控件不支持无焦点后台操作，请选择其他控件", True),
        (True, True, "未能复查控件", False),
        (False, False, "未能复查控件", False),
        (False, True, "敏感区域未定位", False),
        (False, True, "已发送点击但未定位到新页面", False),
    ],
)
async def test_desktop_only_coordinate_guidance_never_dispatches_by_itself(
    session, web, frame, reason, hint
):
    turn, response = session
    turn.runtime.screen.in_web = web
    if not frame:
        turn.runtime.screen.window.hwnd = 0
    turn.answers = [{"ok": False, "feedback": reason}]
    response.side_effect = [step("click_control", id=1), step("clarify", question="请确认目标")]
    await planner.Planner("普通桌面按钮").continue_task(turn)
    feedback = " ".join(response.await_args_list[-1].args[1]["feedback"])
    assert ("click_point" in feedback) == hint
    if hint:
        assert "同一窗口" in feedback and "唯一核验" in feedback
    assert [name for name, _ in turn.sent] == ["click_control", "clarify"]
