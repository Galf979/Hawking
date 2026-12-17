"""Synthetic, already verified windows. No OS actions, capture, model or network."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
import pywintypes

from galfdesk import planner, presentation, session_reasoning, turn_view, window_ops
from galfdesk.runtime import Call
from galfdesk.virtual import VirtualTurn


def forbidden(*args, **kw):
    pytest.fail("unexpected native or network access")


@pytest.fixture
def turn(monkeypatch):
    win = dict(hwnd=301, pid=41032, exe="fixture.exe", title="Example")
    io = NS(target=301, window_info=Mock(return_value=win.copy()))
    screen = NS(
        allowed={301: 41032}, excluded=set(), rect=(0, 0, 800, 600), window=NS(hwnd=301, pid=41032)
    )
    runtime = NS(
        io=io,
        screen=screen,
        armed=True,
        model_led=True,
        autonomous=True,
        enhance=True,
        fence=asyncio.Event(),
        generation=7,
        notify=Mock(),
        before_action=AsyncMock(),
        focus=AsyncMock(),
        hold_until=0,
    )
    t = VirtualTurn(runtime, 7, text="打开应用并最大化")
    runtime.turn = t
    t.target = win.copy()
    t.windows = {3: win.copy()}
    t.criteria = ["应用已打开", "窗口最大化"]
    t.relation = "new"
    t.model_objective = t.text
    t.snapshot = {"active": "Example"}
    t.observe = AsyncMock(return_value=t.snapshot)
    t.trail = [("open_app", True)]
    t.control.effects = [{"tool": "open_app", "effect": "confirmed"}]
    t.control.checks = [("open_app", win.copy(), None, "已核对窗口")]
    t.control.need_result = True
    t.control.last_effect = "open_app"
    t.opened_identity = (301, 41032)
    monkeypatch.setattr(planner, "request_json", forbidden)
    monkeypatch.setattr(window_ops, "select_observed", forbidden)
    monkeypatch.setattr(window_ops, "set_window_state", forbidden)
    monkeypatch.setattr(window_ops, "_read", forbidden)
    monkeypatch.setattr(presentation, "present_window", forbidden)
    monkeypatch.setattr(presentation, "visibility", forbidden)
    return t


def proposal():
    return {
        "name": "open_app",
        "arguments": {"name": "fixture"},
        "relation": "new",
        "objective": "打开应用并最大化",
        "criteria": ["应用已打开", "窗口最大化"],
        "remaining": "最大化",
        "atomic": False,
        "followup": {"name": "window_state", "arguments": {"action": "maximize"}},
    }


def test_only_receipt_identity_can_supply_window_and_only_once(turn):
    cmd = proposal()
    assert turn.pipeline.stage(cmd, "open_app")
    cmd["followup"]["arguments"].update(action="minimize", window=8)
    next_step = turn.pipeline.take(turn.schema)
    assert next_step["arguments"] == {"action": "maximize", "window": 3}
    assert turn.pipeline.take(turn.schema) is None


@pytest.mark.parametrize(
    "follow",
    [
        {"name": "present_window", "arguments": {"window": 99}},
        {"name": "window_state", "arguments": {"action": "left", "app": "different"}},
        {"name": "window_state", "arguments": {"action": "minimize"}},
        {"name": "window_state", "arguments": {"action": ["left"]}},
        {"name": "click_point", "arguments": {"x": 10, "y": 10}},
        {"name": "write_text", "arguments": {"text": "unexpected"}},
        {"name": "present_window", "arguments": {}, "next": {}},
    ],
)
def test_model_cannot_supply_alternate_target_or_nested_side_effect(turn, follow):
    assert not turn.pipeline.stage({**proposal(), "followup": follow}, "open_app")
    assert turn.pipeline.take(turn.schema) is None


@pytest.mark.parametrize(
    "reason",
    ["missing", "reassigned", "target", "pid", "title", "unknown_tool", "speech", "pending", "expired"],
)
def test_expired_or_retargeted_receipt_cannot_be_consumed(turn, reason):
    assert turn.pipeline.stage(proposal(), "open_app")
    tools = turn.schema.copy()
    if reason == "missing":
        turn.windows.clear()
    elif reason == "reassigned":
        turn.windows[3]["hwnd"] = 302
    elif reason == "target":
        turn.runtime.io.target = 302
    elif reason == "pid":
        turn.runtime.io.window_info.return_value["pid"] += 1
    elif reason == "title":
        turn.runtime.io.window_info.return_value["title"] = "Another document"
    elif reason == "unknown_tool":
        tools.pop("window_state")
    elif reason == "speech":
        turn.speech_revision += 1
    elif reason == "pending":
        turn.pending_change = object()
    elif reason == "expired":
        ticket = turn.pipeline.ticket
        turn.pipeline.ticket = replace(ticket, stamp=ticket.stamp - 2)
    assert turn.pipeline.take(tools) is None
    assert turn.pipeline.ticket is None
    if reason not in ("pid", "title"):
        turn.runtime.io.window_info.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [
        OSError("window no longer exists"),
        pywintypes.error(1400, "GetWindowThreadProcessId", "invalid handle"),
    ],
)
def test_closed_window_during_final_lookup_drops_prediction_instead_of_failing_turn(turn, error):
    assert turn.pipeline.stage(proposal(), "open_app")
    turn.runtime.io.window_info.side_effect = error
    assert turn.pipeline.take(turn.schema) is None
    assert turn.pipeline.ticket is None


@pytest.mark.asyncio
async def test_speech_update_while_resolving_taken_ticket_cannot_dispatch(turn, monkeypatch):
    assert turn.pipeline.stage(proposal(), "open_app")
    decision = turn.pipeline.take(turn.schema)
    turn.control.begin_plan(decision, "none")

    async def resolve(*args, **kw):
        # Same turn, new user utterance after the planner took the ticket.
        turn.speech_revision += 1
        turn.speech_changed.set()
        turn.discard_predictions()
        return turn.windows[3]

    delivered = Mock()

    async def execute(io, win, action, *, cancelled):
        if cancelled():
            raise ValueError("cancelled")
        delivered(action)
        return win

    monkeypatch.setattr(window_ops, "select_observed", resolve)
    monkeypatch.setattr(window_ops, "set_window_state", execute)
    call = Call("prediction", decision["name"], json.dumps(decision["arguments"]))
    reply = await turn.apply([call])
    delivered.assert_not_called()
    assert turn.result is None and reply.get("replan")


@pytest.mark.asyncio
async def test_invalid_followup_cannot_short_circuit_as_single_verified_outcome(turn, monkeypatch):
    turn.control.effects.clear()
    turn.control.checks.clear()
    turn.criteria = ["资料可见"]
    turn.presentation_receipt = (301, 41032, "active")
    turn.snapshot = {"active": "Example", "user_view": "active"}
    monkeypatch.setattr(presentation, "visibility", Mock(return_value="active"))
    args = {"window": 3, "after": "finish"}
    turn.control.begin_plan(
        {
            "name": "present_window",
            "arguments": args,
            "remaining": "",
            "atomic": True,
            "receipt_plan": ["present_window"],
            "followup": {"name": "window_state", "arguments": {"action": "left", "window": 99}},
        },
        "none",
    )
    turn.control.propose({"mode": "desktop", "summary": "窗口可见"})
    await turn.control.after(
        Call("first", "present_window", json.dumps(args)), {}, {"ok": True, "feedback": "窗口可见"}, 0
    )
    assert turn.pipeline.ticket is None and turn.result is None


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_during", ["capture", "review"])
async def test_revision_during_intent_review_leaves_no_old_question(turn, monkeypatch, changed_during):
    # Exercise the speech gate with an entirely synthetic provider and view.
    turn.runtime.screen.allowed = None
    turn.runtime.question = None
    turn.speech_turn = True
    turn.dispatch_control = AsyncMock(side_effect=forbidden)
    monkeypatch.setattr(session_reasoning, "context", lambda _: [{"tools": ["open_app"]}])

    def supplement():
        turn.speech_revision += 1
        turn.speech_additions = ("只查看，不要输入",)
        turn.speech_changed.set()
        turn.discard_predictions()

    async def capture(*args, **kwargs):
        if changed_during == "capture":
            supplement()
        return None, "none"

    async def review(*args, **kwargs):
        if changed_during == "review":
            supplement()
        return {"decision": "clarify", "question": "之前的文字写到哪个位置？"}

    classify = AsyncMock(side_effect=review)
    monkeypatch.setattr(turn_view, "evidence_frame", capture)
    monkeypatch.setattr(planner, "request_json", classify)
    reply = await turn.apply([Call("speech", "write_text", '{"text":"example"}')])
    assert not reply["ok"] and turn.result is None
    assert turn.runtime.question is None
    assert not turn.control.intent_checked
    assert classify.await_count == int(changed_during == "review")
    turn.dispatch_control.assert_not_awaited()
