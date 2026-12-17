"""Deterministic planner receipts. No real models, windows or files."""

import asyncio
import json
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import planner
from galfdesk.runtime import ProtocolFailure


def cmd(name, **args):
    return {"name": name, "arguments": args}


@pytest.fixture
def simulation(monkeypatch):
    def denied(*args, **kwargs):
        pytest.fail("external requests or credentials are forbidden")

    monkeypatch.setattr(planner, "load_ark", denied)
    monkeypatch.setattr(planner, "_post", denied)
    model = AsyncMock()
    monkeypatch.setattr(planner, "request_json", model)
    window = NS(hwnd=10, pid=100, taken=0, get=AsyncMock(return_value=NS(jpeg=b"fixture")))
    turn = NS(
        started=time.perf_counter(),
        check=Mock(),
        event=Mock(),
        trail=[],
        calls=[],
        result=None,
        target={"hwnd": 10, "pid": 100},
        snapshot={"active": "start"},
        uncertain=set(),
        pending_change=None,
        last_failure="",
        last_failure_name="",
        refreshes=0,
        schema={
            name: {"properties": {}}
            for name in (
                "click_control",
                "click_point",
                "write_text",
                "window_state",
                "observe",
                "stop",
                "finish",
                "clarify",
            )
        },
        elements={i: {"x": 50 * i, "y": 50, "runtime_id": (42, i)} for i in range(1, 17)},
        runtime=NS(
            enhance=True, question=None, screen=NS(window=window, in_web=False, rect=(0, 0, 1001, 1001))
        ),
        recover_view=AsyncMock(return_value=True),
        observe=AsyncMock(return_value={"active": "rechecked"}),
        replies=[],
    )

    async def apply(batch):
        (call,) = batch
        turn.calls.append((call.name, json.loads(call.arguments)))
        response = turn.replies.pop(0) if turn.replies else {"ok": True}
        turn.trail.append((call.name, response["ok"]))
        if not response["ok"]:
            turn.last_failure = response.get("feedback", "")
            turn.last_failure_name = call.name
        if "view" in response:
            turn.snapshot = response["view"]
        if call.name in ("finish", "stop", "clarify"):
            turn.result = {"mode": call.name}
        return response

    turn.apply = apply
    return turn, model


@pytest.mark.asyncio
async def test_verified_progress_extends_beyond_eight_steps(simulation):
    turn, model = simulation
    model.side_effect = [
        *[cmd("click_control", id=i) for i in range(1, 13)],
        cmd("finish", summary="完成"),
    ]
    turn.replies = [{"ok": True, "view": {"active": f"step {i}"}} for i in range(1, 13)]
    await planner.Planner("在多个视图逐项展开").continue_task(turn)
    assert turn.result == {"mode": "finish"} and len(turn.calls) == 13
    assert len(model.await_args.args[1]["attempts"]) == 6


@pytest.mark.asyncio
async def test_missed_target_refreshes_before_next_choice_and_redirects_stop(simulation):
    turn, model = simulation
    model.side_effect = [
        cmd("click_control", id=1),
        cmd("stop", summary="没找到"),
        cmd("window_state", action="maximize"),
        cmd("finish", summary="已最大化"),
    ]
    turn.replies = [
        {"ok": False, "feedback": "找不到该控件，请重新观察"},
        {"ok": True, "feedback": "窗口已最大化"},
    ]
    await planner.Planner("把应用窗口最大化").continue_task(turn)
    turn.recover_view.assert_awaited_once()
    assert [n for n, _ in turn.calls] == ["click_control", "window_state", "finish"]
    first = model.await_args_list[1].args[1]["attempts"]
    assert first == [
        {"tool": "click_control", "previous_id": 1, "ok": False, "feedback": "找不到该控件，请重新观察"}
    ]
    assert "click_control" not in model.await_args_list[2].args[1]["tools"]


@pytest.mark.asyncio
async def test_identical_observations_dont_loop(simulation):
    turn, model = simulation
    model.return_value = cmd("observe")
    with pytest.raises(ProtocolFailure, match="进展"):
        await planner.Planner("寻找按钮").continue_task(turn)
    assert len(turn.calls) == planner._STALL


@pytest.mark.asyncio
async def test_late_receipt_auto_observed_before_more_mutations(simulation):
    turn, model = simulation
    model.side_effect = [cmd("click_control", id=1), cmd("finish", summary="页面已更新")]
    orig = turn.apply

    async def apply(batch):
        result = await orig(batch)
        if batch[0].name == "click_control":
            turn.pending_change = NS(name="click_control")
            return {**result, "verified": False}
        return result

    async def updated():
        turn.pending_change = None
        return {"active": "new"}

    turn.apply = apply
    turn.observe.side_effect = updated
    await planner.Planner("打开结果").continue_task(turn)
    assert turn.result["mode"] == "finish"
    turn.observe.assert_awaited_once()
    assert model.await_count == 2 and model.await_args.args[1]["view"] == {"active": "new"}


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["受保护窗口，未执行", "用户拒绝授权", "已发送点击但未定位到新页面"])
async def test_refused_or_uncertain_action_cannot_detour(simulation, reason):
    turn, model = simulation
    model.side_effect = [
        cmd("click_control", id=1),
        cmd("click_point", x=50, y=50),
        cmd("stop", summary="停止"),
    ]
    turn.replies = [{"ok": False, "feedback": reason}]
    await planner.Planner("打开目标").continue_task(turn)
    assert [n for n, _ in turn.calls] == ["click_control", "stop"]
    turn.recover_view.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_stop_and_budget_expiry_never_send(simulation):
    turn, model = simulation
    await planner.Planner("停止").continue_task(turn)
    assert turn.result["mode"] == "stop"
    turn.result = None
    turn.started -= planner._SECONDS + 1
    with pytest.raises(ProtocolFailure, match="时间上限"):
        await planner.Planner("继续").continue_task(turn)
    model.assert_not_awaited()
    assert not turn.calls


@pytest.mark.asyncio
async def test_cancel_during_refresh_halts_replanning(simulation):
    turn, model = simulation
    model.return_value = cmd("click_control", id=1)
    turn.replies = [{"ok": False, "feedback": "未能复查控件"}]
    turn.recover_view.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await planner.Planner("查找按钮").continue_task(turn)
    assert model.await_count == 1 and len(turn.calls) == 1


@pytest.mark.asyncio
async def test_no_replay_across_coordinate_and_control_id(simulation):
    turn, model = simulation
    model.side_effect = [
        cmd("click_control", id=1),
        cmd("click_point", x=50, y=50),
        cmd("finish", summary="完成"),
    ]
    await planner.Planner("点击一次").continue_task(turn)
    assert [n for n, _ in turn.calls] == ["click_control", "finish"]


@pytest.mark.asyncio
async def test_dispatch_timestamp_overrides_lookup_failure_wording(simulation):
    turn, model = simulation
    orig = turn.apply

    async def dispatched(batch):
        turn.dispatched_at = time.perf_counter()
        return await orig(batch)

    turn.apply = dispatched
    turn.replies = [{"ok": False, "feedback": "未找到目标页面"}]
    model.side_effect = [
        cmd("click_control", id=1),
        cmd("click_point", x=55, y=50),
        cmd("stop", summary="没有找到页面"),
    ]
    await planner.Planner("打开目标").continue_task(turn)
    turn.recover_view.assert_not_awaited()
    assert [n for n, _ in turn.calls] == ["click_control", "stop"]
    assert set(model.await_args_list[1].args[1]["tools"]) == {"observe", "clarify", "stop"}
