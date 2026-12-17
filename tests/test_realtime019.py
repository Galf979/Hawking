"""Replay Seed tool / frame boundaries in memory. No services, credentials or real windows."""

import asyncio
import json
import time
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import planner, session_reasoning
from galfdesk.control import Controller, SeedFrame, realtime_mode
from galfdesk.live import Duplex, SpokenPlan
from galfdesk.pipeline import Pipeline
from galfdesk.runtime import Call
from galfdesk.virtual import VirtualTurn

pytestmark = pytest.mark.asyncio
WIN = {"hwnd": 104, "pid": 22, "exe": "fixture.exe", "title": "本地测试"}
VIEW = {"active": "本地测试", "user_view": "visible", "window_id": 8, "controls": []}
TOOL = "response.function_call_arguments.done"


def forbidden(*a, **kw):
    pytest.fail("unexpected HTTP request or additional planner decision")


@pytest.fixture
def pair(monkeypatch):
    for attr in ("request_json", "load_ark", "_post"):
        monkeypatch.setattr(planner, attr, forbidden)
    monkeypatch.setattr(planner.Planner, "continue_task", forbidden)
    image = NS(jpeg=b"fixture", serial=1)
    window = NS(
        hwnd=104, pid=22, rect=(0, 0, 1000, 700), _epoch=2, taken=time.perf_counter(), latest=image
    )
    screen = NS(allowed=None, excluded=set(), window=window)
    r = NS(
        armed=True,
        model_led=True,
        enhance=True,
        qwen_only=False,
        planner_profile="realtime",
        screen=screen,
        io=NS(target=104),
        generation=5,
        busy=True,
    )
    t = NS(
        runtime=r,
        speech_turn=True,
        generation=r.generation,
        speech_revision=0,
        speech_additions=(),
        target=dict(WIN),
        windows={8: dict(WIN)},
        snapshot=dict(VIEW),
        elements={},
        check=Mock(),
        event=Mock(),
        pending_change=None,
        presentation_pending=False,
        uncertain=set(),
        result=None,
        trail=[],
        text="",
        schema=VirtualTurn.schema,
        window_ids_required=False,
        workspace_attempted=False,
        refreshes=0,
        timing={},
        remaining="",
        transcript="点击目录并读出第二项的状态",
        allowed=lambda h: dict(WIN),
    )
    t.control = Controller(t)
    t.pipeline = Pipeline(t)
    r.turn = t
    live = Duplex(r, "", Mock())
    live.running = True
    live.first_frame_at = time.perf_counter()
    live.output = AsyncMock()
    q = live.question("user")
    q.transcript = t.transcript
    q.dispatched = True
    q.ready.set()
    live.current = q
    live._last_dispatch = q
    live.schedule = Mock()
    p = SpokenPlan(live, q)

    def publish():
        window.taken = time.perf_counter()
        live._seed_frame = SeedFrame.capture(r, image, window.taken)
        live._frame_sent.set()

    live.publish = publish
    publish()

    async def apply(calls):
        (call,) = calls
        answer = await t.control.before(call)
        if answer:
            if call.name == "answer":
                t.trail.append((call.name, False))
            return answer
        if call.name == "finish":
            VirtualTurn.validate_finish(t)
            t.result = {"mode": "desktop", "summary": "已读出结果"}
        t.trail.append((call.name, True))
        if call.name == "window_state":
            t.state_window = dict(WIN)
            t.window_receipt = "maximize"
        answer = await t.control.after(
            call, VIEW, {"ok": True, "feedback": "已读取新画面"}, time.perf_counter()
        )
        publish()
        return answer

    t.apply = AsyncMock(side_effect=apply)
    return p, t


async def issue(p, name, number, **kwargs):
    batch = [
        {"name": name, "call_id": str(number), "arguments": json.dumps(kwargs, ensure_ascii=False)}
    ]
    await p.live.event({"type": TOOL, "question_id": p.q.key, "items": batch})


@pytest.mark.parametrize("renew", [False, True])
async def test_native_sequence_may_continue_with_or_without_response_id_change(pair, renew):
    p, t = pair
    assert t.control.realtime_speech() and not t.control.assisted_speech()
    await p.live.event({"type": "response.created", "response_id": "r1", "question_id": "user"})
    await issue(p, "click_control", 1, id=1)

    async def ack(batch, reply):
        n = int(batch[0]["call_id"])
        if n == 3:
            return
        assert not reply["replan"] and not t.result and not p.q.replanning
        if renew:
            await p.live.event({"type": "response.done", "response_id": f"r{n}"})
            await p.live.event({"type": "response.created", "response_id": f"r{n + 1}"})
        if n == 1:
            await issue(p, "click_control", 2, id=2)
        else:
            await issue(p, "finish", 3, summary="状态已显示", evidence="状态栏显示已完成")

    p.live.output = AsyncMock(side_effect=ack)
    await asyncio.wait_for(p.run(t, None), 0.2)
    assert t.result and t.result["mode"] == "desktop"
    assert t.trail == [("click_control", True), ("click_control", True), ("finish", True)]
    assert p.live.output.await_count == 3
    assert t.timing == {"seed_steps": 2}


async def test_atomic_window_keeps_native_receipt(pair):
    p, t = pair
    p.transcript = t.transcript = p.q.transcript = "把当前窗口最大化"
    await issue(p, "window_state", 1, action="maximize", window=8)
    await asyncio.wait_for(p.run(t, None), 0.2)
    assert t.result and t.verification_method == "native"
    assert t.timing == {"seed_steps": 1}
    p.live.output.assert_awaited_once()


@pytest.mark.parametrize(
    "change",
    ["earlier", "missing", "revision", "binding", "pid", "generation", "title", "pending", "evidence"],
)
async def test_finish_requires_actual_post_action_original_binding(pair, change):
    p, t = pair
    initial = p.live._seed_frame
    await t.apply([Call("a", "click_control", '{"id":1}')])
    sample = p.live._seed_frame
    args = {"summary": "完成", "evidence": "内容已更改"}
    if change == "earlier":
        sample = initial
    if change == "missing":
        sample = None
    if change == "revision":
        t.speech_revision += 1
    if change == "binding":
        t.runtime.screen.window._epoch += 1
    if change == "pid":
        t.runtime.screen.window.pid += 1
    if change == "generation":
        sample = replace(sample, generation=9)
    if change == "title":
        t.target["title"] = "别的网页"
    if change == "pending":
        t.pending_change = object()
    if change == "evidence":
        args.pop("evidence")
    t.control.seed_frame(sample)
    assert not (await t.apply([Call("f", "finish", json.dumps(args))]))["ok"]
    assert not t.result


@pytest.mark.parametrize(
    "reason",
    [
        "precision",
        "tool_timeout",
        "receipt_timeout",
        "no_frame",
        "response_ended",
        "no_progress",
        "write_review",
    ],
)
async def test_escalation_is_single_fenced_handoff(pair, reason, monkeypatch):
    p, t = pair
    waiting = AsyncMock()
    monkeypatch.setattr(planner.Planner, "continue_task", waiting)
    p.CALL_TIMEOUT = 0.01
    if reason == "precision":
        await issue(p, "draw_path", 1, points="100,100 200,200")
    if reason == "tool_timeout":
        await issue(p, "click_control", 1, id=9)
    if reason == "receipt_timeout":
        p.live.output = AsyncMock(side_effect=TimeoutError())
        await issue(p, "observe", 1)
    if reason == "response_ended":
        p.q.ended = True
    if reason == "no_frame":
        p.live.first_frame_at = None
        await issue(p, "click_control", 1, id=9)
    if reason == "no_progress":
        await issue(p, "observe", 1)
        await issue(p, "observe", 2)
    if reason == "write_review":
        monkeypatch.setattr(session_reasoning, "context", lambda _: [{"unverified": True}])
        await issue(p, "write_text", 1, text="安全演示")
    await asyncio.wait_for(p.run(t, None), 0.3)
    assert t.timing["handoff_reason"] == reason
    assert "seed_steps" in t.timing and p.q.replanning and p.q.calls.empty()
    assert not t.trail or reason in ("tool_timeout", "receipt_timeout", "no_progress")
    waiting.assert_awaited_once_with(t)
    await issue(p, "click_control", 8, id=2)
    assert p.q.calls.empty()


async def test_keyboard_invalidation_during_receipt_never_dispatches_next_tool(pair):
    p, t = pair
    await issue(p, "click_control", 1, id=8)

    async def abort(*_):
        p.live.invalidate()
        await issue(p, "click_control", 2, id=2)

    p.live.output = abort
    with pytest.raises(asyncio.CancelledError):
        await p.run(t, None)
    assert t.trail == [("click_control", True)] and p.q.calls.empty()


@pytest.mark.parametrize("profile", ["turbo", "evolving", "deepseek", "legacy"])
async def test_realtime_not_enabled_for_old_profiles(pair, profile):
    _, t = pair
    t.runtime.planner_profile = profile
    assert not realtime_mode(t.runtime)
    assert not t.control.realtime_speech()


@pytest.mark.parametrize("retry", ["finish", "answer", "invalid"])
async def test_observation_then_answer_reprompts_once_for_actual_evidence(pair, retry, monkeypatch):
    p, t = pair
    await issue(p, "click_control", 1, id=1)
    waiting = AsyncMock()
    monkeypatch.setattr(planner.Planner, "continue_task", waiting)

    async def send(batch, result):
        n = int(batch[0]["call_id"])
        if n == 1:
            await issue(p, "observe", 2)
        elif n == 2:
            await issue(p, "answer", 3, text="已审核")
        elif n == 3:
            assert not t.result and not result["ok"] and result["seed_finish_prompt"]
            assert "finish" in result["feedback"] and not p.q.replanning
            if retry == "finish":
                await issue(p, "finish", 4, summary="已审核", evidence="报告状态显示已审核")
            elif retry == "invalid":
                await issue(p, "finish", 4, summary="已完成")
            else:
                await issue(p, "answer", 4, text="已经完成")

    p.live.output = AsyncMock(side_effect=send)
    await asyncio.wait_for(p.run(t, None), 0.3)
    assert t.timing["seed_steps"] == 1 and p.live.output.await_count == 4
    if retry == "finish":
        assert t.result["mode"] == "desktop"
        assert "handoff_reason" not in t.timing
        waiting.assert_not_awaited()
    else:
        assert t.result is None and t.timing["handoff_reason"] == "no_progress"
        waiting.assert_awaited_once_with(t)


async def test_newer_frame_cannot_endorse_previous_finish_stream(pair):
    p, t = pair
    initial = p.live._seed_frame
    await t.apply([Call("a", "click_control", '{"id":1}')])
    p.live._seed_frame = initial
    await p.live.event(
        {"type": "response.function_call_arguments.delta", "question_id": "user", "delta": "{"}
    )
    p.live.publish()
    await issue(p, "finish", 2, summary="答复", evidence="已经完成")
    batch = p.q.calls.get_nowait()
    t.control.seed_frame(p.q.seed_batches[id(batch)])
    reply = await t.apply([Call("f", "finish", batch[0]["arguments"])])
    assert not reply["ok"] and t.result is None


async def test_speech_revision_during_readback_moves_once_to_new_intent(pair, monkeypatch):
    p, t = pair
    waiting = AsyncMock()
    monkeypatch.setattr(planner.Planner, "continue_task", waiting)
    await issue(p, "click_control", 1, id=1)

    async def addition(turn):
        p.q.additions = ("然后只看结果",)
        turn.speech_revision += 1
        turn.speech_additions = p.q.additions

    p.live._fresh_frame = addition
    await p.run(t, None)
    assert t.timing == {"seed_steps": 1, "handoff_reason": "speech_revision"}
    waiting.assert_awaited_once_with(t)


async def test_a_multi_step_request_is_handed_to_the_planner_before_any_tool_runs(pair, monkeypatch):
    p, t = pair
    waiting = AsyncMock()
    monkeypatch.setattr(planner.Planner, "continue_task", waiting)
    p.transcript = t.transcript = p.q.transcript = "在报名页填姓名王小明，城市选上海，勾选同意须知，然后提交"
    await issue(p, "click_control", 1, id=9)
    await asyncio.wait_for(p.run(t, None), 0.3)
    assert t.timing["handoff_reason"] == "multi_step"
    assert not t.trail  # the realtime model's own first step was not dispatched
    waiting.assert_awaited_once_with(t)
