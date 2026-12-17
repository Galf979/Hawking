"""Pure in-memory speech / controller tests. No OS input, accounts, or outbound inference."""

import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import planner, window_ops
from galfdesk.control import Controller, assisted_mode
from galfdesk.live import Duplex, SpokenPlan
from galfdesk.pipeline import Pipeline
from galfdesk.runtime import Call
from galfdesk.virtual import VirtualTurn

WIN = {"hwnd": 104, "pid": 22, "exe": "fixture.exe", "title": "本地测试"}
VIEW = {"active": "本地测试", "user_view": "visible", "window_id": 8, "controls": []}


def forbidden(*a, **kw):
    pytest.fail("unexpected network request or desktop input")


@pytest.fixture
def turn(monkeypatch):
    for attr in ("request_json", "load_ark", "_post"):
        monkeypatch.setattr(planner, attr, forbidden)
    r = NS(
        armed=True,
        model_led=True,
        enhance=True,
        qwen_only=False,
        planner_profile="deepseek",
        screen=NS(allowed={104: 22}, excluded=set()),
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
        remaining="",
        transcript="把当前窗口最大化",
    )
    t.control = Controller(t)
    t.pipeline = Pipeline(t)
    r.turn = t
    return t


def call(tool, **args):
    return Call("voice-1", tool, json.dumps(args, ensure_ascii=False))


def plan(t, actions):
    live = Duplex(t.runtime, "", Mock())
    live.running = True
    live.output = AsyncMock()
    q = live.question("question")
    q.transcript = t.transcript
    q.dispatched = True
    live.current = q
    q.ready.set()
    for i, (name, args) in enumerate(actions):
        q.calls.put_nowait([dict(name=name, arguments=json.dumps(args), call_id=str(i))])
    return SpokenPlan(live, q)


@pytest.mark.parametrize("profile", ["deepseek", "turbo", "evolving"])
@pytest.mark.asyncio
async def test_native_proof_completes_without_planner_or_protocol_mismatch(turn, profile, monkeypatch):
    turn.runtime.planner_profile = profile
    p = plan(
        turn,
        [
            ("window_state", dict(window=8, action="maximize")),
            ("finish", dict(summary="重复", evidence="已最大化")),
        ],
    )
    monkeypatch.setattr(planner.Planner, "continue_task", forbidden)

    async def apply(calls):
        (c,) = calls
        assert c.name == "window_state"
        assert turn.control.assisted_speech()
        assert await turn.control.before(c) is None
        turn.window_receipt = "maximize"
        turn.state_window = dict(WIN)
        turn.trail.append((c.name, True))
        return await turn.control.after(c, VIEW, dict(ok=True, feedback="已核实最大化"), 0)

    turn.apply = apply
    await asyncio.wait_for(p.run(turn, None), 0.3)
    assert turn.trail == [("window_state", True)]
    assert p.q.replanning and p.q.calls.empty()
    p.live.output.assert_awaited_once()
    assert turn.result == {"mode": "desktop", "summary": "已核实最大化"}
    assert turn.verification_method == "native" and not turn.control.need_result


@pytest.mark.parametrize("profile", ["deepseek", "turbo", "evolving"])
@pytest.mark.asyncio
async def test_compound_goal_hands_off_exactly_once_without_quiet_wait(turn, profile, monkeypatch):
    turn.runtime.planner_profile = profile
    turn.transcript = "把当前窗口放大，然后查看第二项。"
    p = plan(
        turn, [("window_state", dict(window=8, action="maximize")), ("click_control", dict(id=22))]
    )
    p.REVIEW_QUIET = 5

    async def apply(calls):
        (c,) = calls
        assert c.name == "window_state"
        assert await turn.control.before(c) is None
        turn.window_receipt = "maximize"
        turn.state_window = dict(WIN)
        turn.trail.append((c.name, True))
        return await turn.control.after(c, VIEW, dict(ok=True, feedback="窗口最大化"), 0)

    turn.apply = apply

    async def continuation(obj, t):
        assert obj.goal == turn.transcript
        assert t is turn and t.result is None
        assert t.control.need_result and t.control.effects[0]["effect"] == "confirmed"
        assert p.q.replanning and p.q.calls.empty()
        await p.live.event(
            {
                "type": "response.function_call_arguments.done",
                "question_id": "question",
                "items": [{"name": "click_point", "call_id": "late", "arguments": "{}"}],
            }
        )
        assert p.q.calls.empty()
        t.result = {"mode": "desktop", "summary": "已查看第二项。"}

    monkeypatch.setattr(planner.Planner, "continue_task", continuation)
    await asyncio.wait_for(p.run(turn, None), 0.3)
    assert turn.trail == [("window_state", True)]
    assert turn.result["summary"] == "已查看第二项。"
    p.live.output.assert_awaited_once()


@pytest.mark.parametrize(
    "change", ["legacy", "no_enhance", "other", "qwen", "not_model_led", "planner"]
)
def test_isolated_routing(turn, change):
    if change == "legacy":
        turn.runtime.planner_profile = "legacy"
    elif change == "other":
        turn.runtime.planner_profile = "test"
    elif change == "no_enhance":
        turn.runtime.enhance = False
    elif change == "not_model_led":
        turn.runtime.model_led = False
    elif change == "qwen":
        turn.runtime.qwen_only = True
    elif change == "planner":
        turn.control.begin_plan({"completion": "continue"}, "window")
    assert assisted_mode(turn.runtime) == (change == "planner")
    assert not turn.control.assisted_speech()


@pytest.mark.parametrize(
    "why",
    [
        "no_proof",
        "addition",
        "read_next",
        "uncertain",
        "pending",
        "changed_window",
        "criteria",
        "remaining",
    ],
)
@pytest.mark.asyncio
async def test_after_finish_never_beats_unresolved_target(turn, why):
    c = call("window_state", window=8, action="maximize")
    assert await turn.control.before(c) is None
    turn.window_receipt = "maximize"
    turn.state_window = dict(WIN)
    if why == "no_proof":
        turn.window_receipt = None
    if why == "addition":
        turn.speech_revision = 1
    if why == "read_next":
        turn.read_next = (11, {})
    if why == "uncertain":
        turn.uncertain.add("write_text")
    if why == "pending":
        turn.pending_change = object()
    if why == "changed_window":
        turn.state_window["hwnd"] = 135
    if why == "criteria":
        turn.criteria = ["先显示", "再最大化"]
    if why == "remaining":
        turn.remaining = "查看结果"
    reply = await turn.control.after(c, VIEW, dict(ok=True, feedback="已最大化"), 0)
    assert reply["replan"] and not reply["goal_complete"] and turn.result is None


@pytest.mark.asyncio
async def test_wrong_action_or_window_not_sent(turn, monkeypatch):
    c = call("window_state", window=8, action="minimize")
    assert not (await turn.control.before(c))["ok"]
    c = call("window_state", window=42, action="maximize")
    assert not (await turn.control.before(c))["ok"]
    turn.transcript = "最大化浏览器"
    select = AsyncMock(return_value=None)
    monkeypatch.setattr(window_ops, "select_observed", select)
    assert not (await turn.control.before(c))["ok"]
    assert select.await_args.args[3] == "浏览器"


@pytest.mark.parametrize(
    "visible,extra,complete", [(True, False, True), (False, False, False), (True, True, False)]
)
@pytest.mark.asyncio
async def test_single_opened_app_requires_visible_window_and_exact_goal(turn, visible, extra, complete):
    turn.transcript = "帮我打开计算器" + ("然后算二加二" if extra else "")
    c = call("open_app", name="计算器")
    assert await turn.control.before(c) is None
    turn.app_receipt = "计算器"
    turn.opened_identity = (104, 22)
    if not visible:
        turn.snapshot["user_view"] = None
    reply = await turn.control.after(c, VIEW, dict(ok=True, feedback="已打开计算器"), 0)
    assert reply["goal_complete"] == complete and bool(turn.result) == complete


@pytest.mark.parametrize(
    "goal,complete", [("用Excel新建一个空白工作簿", True), ("新建一个Excel表格然后填内容", False)]
)
@pytest.mark.asyncio
async def test_workbook_receipt_requires_only_blank_book(turn, goal, complete):
    turn.transcript = goal
    c = call("new_workbook", app="Excel", after="finish")
    assert await turn.control.before(c) is None
    turn.target["title"] = "file.xlsx"
    turn.workbook_receipt = {"hwnd": 104, "pid": 22, "file": "file.xlsx", "app": "Excel"}
    reply = await turn.control.after(c, VIEW, dict(ok=True, feedback="已核实新建工作簿"), 0)
    assert reply["goal_complete"] == complete and bool(turn.result) == complete


@pytest.mark.asyncio
async def test_abort_during_receipt_prevents_continuation(turn, monkeypatch):
    p = plan(turn, [("observe", {}), ("click_control", {"id": 12})])
    turn.apply = AsyncMock(return_value={"ok": True})

    async def abort(*args):
        assert p.q.replanning and p.q.calls.empty()
        p.live.invalidate()

    p.live.output = abort
    monkeypatch.setattr(planner.Planner, "continue_task", forbidden)
    with pytest.raises(asyncio.CancelledError):
        await p.run(turn, None)
    assert p.q.calls.empty() and not turn.result and turn.apply.await_count == 1
