"""Deterministic timing and delivery checks, using no desktop or API."""

import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from galfdesk import planner, presentation, turn_view, window_ops
from galfdesk.background import UnsupportedAction
from galfdesk.runtime import Call
from galfdesk.virtual import VirtualRuntime, VirtualTurn

WIN = dict(hwnd=45, pid=72, exe="fixture.exe", title="Sample")
Q = "把这个窗口展示出来，然后靠右摆放"


@pytest_asyncio.fixture
async def state(monkeypatch):
    io = NS(target=45, window_info=Mock(return_value=WIN.copy()), close=Mock())
    r = VirtualRuntime(Mock(), None, Mock(), model_led=True, native=io, allowed={45: 72})
    r.armed = True
    t = VirtualTurn(r, r.generation, text=Q)
    t.target = WIN.copy()
    t.windows = {6: t.target}
    t.snapshot = {"active": "Sample", "user_view": "visible", "window_id": 6}
    t.observe = AsyncMock(return_value={**t.snapshot, "user_view": "active"})
    t.presentation_receipt = None

    async def present(app, window):
        t.presentation_receipt = (45, 72, "active")
        t.presentation_pending = False
        return "窗口已展示"

    async def change(action, app, window):
        assert window == 6 and action == "right"
        t.state_window = t.target.copy()
        t.window_receipt = action
        return "窗口位于右侧"

    t.present_target = AsyncMock(side_effect=present)
    t.change_window = AsyncMock(side_effect=change)
    r.leave_panel = AsyncMock()
    monkeypatch.setattr(turn_view, "evidence_frame", AsyncMock(return_value=(b"image", "window")))
    monkeypatch.setattr(window_ops, "_read", Mock(return_value=object()))
    monkeypatch.setattr(window_ops, "_arrived", Mock(return_value=True))
    monkeypatch.setattr(presentation, "visibility", Mock(return_value="active"))
    try:
        yield t
    finally:
        await r.shutdown()


def plan():
    return dict(
        name="present_window",
        arguments={"window": 6, "after": "finish"},
        relation="new",
        objective=Q,
        criteria=["前置", "靠右"],
        remaining="靠右",
        receipt_plan=["present_window", "window_state"],
        followup={"name": "window_state", "arguments": {"action": "right"}},
    )


@pytest.mark.asyncio
async def test_typed_conditional_step_uses_one_inference_and_real_checks(state, monkeypatch):
    t = state
    model = AsyncMock(return_value=plan())
    monkeypatch.setattr(planner, "request_json", model)
    await planner.Planner(Q).run(t, None)
    assert t.result and t.verification_method == "native"
    assert t.trail == [("present_window", True), ("window_state", True)]
    assert t.change_window.await_count == model.await_count == 1
    assert presentation.visibility.called and window_ops._arrived.called
    assert turn_view.evidence_frame.await_count == 1


@pytest.mark.asyncio
async def test_speech_computes_while_effect_is_pending(state, monkeypatch):
    t = state
    t.speech_turn = True
    t.transcript = Q
    entered = asyncio.Event()

    async def predict(*a, **k):
        assert not t.effects_if_any
        entered.set()
        return {**plan(), "kind": "pair"}

    t.effects_if_any = False
    orig = t.present_target

    async def present(*args):
        await asyncio.wait_for(entered.wait(), 0.5)
        t.effects_if_any = True
        return await orig(*args)

    t.present_target = present
    model = AsyncMock(side_effect=predict)
    monkeypatch.setattr(planner, "request_json", model)
    reply = await t.apply([Call("voice", "present_window", json.dumps(plan()["arguments"]))])
    assert reply["replan"] and t.result is None and not t.change_window.called
    await planner.Planner(Q).continue_task(t)
    assert t.verification_method == "native"
    assert model.await_count == t.change_window.await_count == 1


@pytest.mark.asyncio
async def test_unsupported_method_only_blocks_current_unmodified_view(state):
    t = state
    t.snapshot = {"active": "Sample"}
    t.observe = AsyncMock(return_value=t.snapshot)
    t.dispatch_control = AsyncMock(side_effect=UnsupportedAction("click"))
    for i in range(3):
        result = await t.apply([Call(str(i), "click_point", json.dumps(dict(x=100 + i, y=200)))])
        assert not result["ok"]
    assert t.dispatch_control.await_count == 2
    assert "click_point" in t.control.unsupported_here()
    t.snapshot = {"active": "New view"}
    assert "click_point" not in t.control.unsupported_here()


@pytest.mark.asyncio
async def test_read_only_answer_with_current_window_evidence(state):
    t = state
    t.text = "现在能看到画面上是谁吗？"
    t.control.begin_plan({"relation": "question"}, "window")
    result = await t.apply([Call("reply", "answer", json.dumps({"text": "我看到的是演示账号。"}))])
    assert result["ok"] and t.result["mode"] == "answer"


@pytest.mark.asyncio
async def test_question_does_not_authorize_unsupported_action_claim(state):
    t = state
    t.text = "现在能看到画面上是谁吗？"
    t.control.begin_plan({"relation": "question"}, "window")
    result = await t.apply([Call("reply", "answer", json.dumps({"text": "我已把消息发送给他了。"}))])
    assert not result["ok"] and not t.result


@pytest.mark.asyncio
async def test_revision_never_waits_for_a_slow_cancelled_provider(state, monkeypatch):
    t = state
    started = asyncio.Event()
    release = asyncio.Event()

    async def old(*a, **k):
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()
        return plan()

    monkeypatch.setattr(planner, "request_json", old)
    task = asyncio.create_task(planner._current_decision(t, 0, "", {}, None))
    await started.wait()
    t.speech_revision += 1
    t.speech_changed.set()
    try:
        assert await asyncio.wait_for(task, 0.2) is None
    finally:
        release.set()
    await asyncio.sleep(0)
    assert not t.trail
