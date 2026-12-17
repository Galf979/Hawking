"""Cross-stage checks. No desktop input, credentials or external network required."""

import asyncio
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import cv2
import numpy as np
import pytest
from test_retry_budget121 import command
from test_retry_budget121 import turn as turn

from galfdesk import browser_links, claim_guard, diagnostics, next_view, planner
from galfdesk import decision_flow as flow
from galfdesk.feedback import Watch
from galfdesk.reactive import layout_changed
from galfdesk.runtime import Call
from galfdesk.scene_feed import SceneFeed


def test_reviewer_budget_and_cooldown(turn, monkeypatch):
    monkeypatch.setattr(flow, "_cooldown_until", 0)

    def ask():
        return flow.choose(turn, faults=2, idle_reads=0)

    turn.pending_change = object()
    assert ask() == "fast"
    turn.pending_change = None
    assert ask() == "review"
    assert ask() == "fast"
    turn._review_used = False
    flow.cool_down(403)
    assert ask() == "fast"


@pytest.mark.asyncio
async def test_two_distinct_non_dispatches_get_one_pro_review(turn, monkeypatch):
    monkeypatch.setattr(flow, "_cooldown_until", 0)
    seen = []
    replies = iter(
        [
            command("click_point", x=101, y=202),
            command("click_point", x=321, y=432),
            command("click_control", id=1),
            command("stop", summary="没有其余可用入口"),
            command("stop", summary="新画面也没有其余入口"),
        ]
    )

    async def model(_, payload, image, **kwargs):
        seen.append(flow.model())
        if len(seen) == 3:
            assert "click_point" not in payload["tools"]
        return next(replies)

    monkeypatch.setattr(planner, "request_json", model)
    await planner.Planner(turn.text).continue_task(turn)
    # The first stop is redirected to a final read-only check on the new page.
    # Even that replan cannot spend a second Pro request or repeat the click.
    assert seen == [flow.MODEL, flow.MODEL, flow.REVIEW, flow.MODEL, flow.MODEL]
    assert turn.result["mode"] == "stop"
    assert turn.trail.count(("click_control", True)) == 1


@pytest.mark.asyncio
async def test_review_failure_cannot_send_any_input_and_resets_lane(turn, monkeypatch):
    turn.speech_changed = asyncio.Event()
    model = AsyncMock(side_effect=planner.DecisionError("timeout"))
    monkeypatch.setattr(planner, "request_json", model)
    with pytest.raises(planner.DecisionError):
        await planner._route(turn, 0, "", {}, None, "review", seconds=7, limit=400)
    assert not turn.trail and flow.model() == flow.MODEL


@pytest.mark.asyncio
async def test_revision_preempts_pro_without_waiting_for_network(turn, monkeypatch):
    started = asyncio.Event()
    turn.speech_changed = asyncio.Event()

    async def slow(*a, **kw):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(planner, "request_json", slow)
    pending = asyncio.create_task(planner._route(turn, 0, "", {}, None, "review", seconds=5, limit=100))
    await asyncio.wait_for(started.wait(), 0.6)
    turn.speech_revision += 1
    turn.speech_changed.set()
    assert await asyncio.wait_for(pending, 0.2) is None
    assert not turn.trail and flow.model() == flow.MODEL


def test_wire_reduction_preserves_constraints_and_geometry():
    ctl = dict(id=4, selected=False, xy=[0, 25], role="tabitem", parent="")
    payload = {
        "tools": {"focus_window": ["window"]},
        "frame_scope": "window",
        "view": {"controls": [ctl]},
        "task_context": {"check_before_repeat": ["write_text"]},
        "goal": "请核对，别重发",
        "user_additions": ["先等等"],
        "recent": [1, 2, 3, 4],
    }
    wire = flow.compact(payload)
    assert wire["view"]["controls"] == [dict(id=4, selected=False, xy=[0, 25], role="tabitem")]
    assert (
        wire["task_context"] == payload["task_context"]
        and wire["user_additions"] == payload["user_additions"]
    )
    assert len(payload["recent"]) == 4 and "parent" in ctl


def candidate_turn(turn):
    turn.target["title"] = "host"
    turn.runtime.io = NS(target=4)
    turn.generation = 1
    turn.presentation_pending = False
    turn.text = "请显示这个窗口，然后打开近期项目"
    turn.allowed = Mock(return_value=dict(turn.target))
    turn.snapshot["controls"] = [dict(id=8, name="近期项目", role="tabitem")]
    turn.elements = {8: dict(runtime_id=(8, 2), role="tabitem", name="近期项目")}
    return dict(
        name="present_window",
        remaining="打开近期项目",
        next_visible=dict(role="tabitem", label="近期项目"),
    )


@pytest.mark.parametrize(
    "change", ["same", "pid", "revision", "ambiguous", "disabled", "time", "scope", "selected"]
)
def test_new_view_requires_unique_fresh_match(turn, change):
    cmd = candidate_turn(turn)
    hint = next_view.propose(turn, cmd, {"ok": True}, 0)
    assert hint is not None
    if change == "pid":
        turn.allowed.return_value["pid"] = 500
    if change == "revision":
        turn.speech_revision += 1
    if change == "ambiguous":
        turn.elements[9] = turn.elements[8]
    if change == "time":
        from dataclasses import replace

        hint = replace(hint, created=hint.created - 3)
    if change == "selected":
        turn.elements[8]["selected"] = True
    match = next_view.resolve(
        turn,
        hint,
        {} if change == "disabled" else {"click_control": []},
        "none" if change == "scope" else "window",
    )
    assert (match is not None) == (change == "same")
    if match:
        assert match["arguments"] == {"id": 8}


@pytest.mark.parametrize(
    "text", ["只看看近期项目", "我没说打开近期项目", "不要打开近期项目", "打开其他项目"]
)
def test_lookahead_not_authorized_by_screen_text(turn, text):
    cmd = candidate_turn(turn)
    turn.text = text
    assert next_view.propose(turn, cmd, {"ok": True}, 0) is None


def test_selection_and_document_transition():
    w = Watch(10, 12, "A", frozenset(), None, "click_control", True)
    w.selection = ((8,), "tabitem", "清单")
    node = dict(runtime_id=[8], role="tabitem", name="清单", selected=True)
    win = {"hwnd": 10, "pid": 12, "title": "A"}
    assert w.changed(win, {77: node})
    assert not w.changed(win, {8: {**node, "runtime_id": [99]}})
    w.document = hash("https://example.invalid/")
    assert w.changed(win, {1: {"expected_document": "https://example.invalid/page"}})
    assert not w.changed(win, {1: {"expected_document": "a"}, 2: {"expected_document": "b"}})


@pytest.mark.parametrize("case", ["ok", "unrelated", "hidden", "changed", "forbidden", "not_new"])
def test_optional_named_navigation_uses_current_page_only(turn, case):
    decision = candidate_turn(turn)
    turn.text = "请点目录，然后点击近期项目，核对状态。"
    decision["name"] = "click_control"
    decision["next_visible"]["role"] = "button"
    turn.snapshot["controls"][0]["role"] = "button"
    turn.elements[8].update(role="button", in_document=case != "hidden")
    delta = {"controls_added": ["button · 近期项目"], "controls_removed": ["button · 目录"]}
    response = {"ok": True, "observation": {"changes": delta}}
    if case == "unrelated":
        decision["remaining"] = "核对别的内容"
    if case == "forbidden":
        turn.text = "不要点目录，然后点击近期项目"
    if case == "not_new":
        delta["controls_added"] = []
    hint = next_view.propose(turn, decision, response, 0)
    if case == "changed":
        turn.speech_revision = 1
    result = hint and next_view.resolve(turn, hint, {"click_control": []}, "window")
    assert bool(result) == (case == "ok")


@pytest.mark.asyncio
async def test_new_same_process_foreground_is_a_lead_not_success(turn):
    win = {"hwnd": 10, "pid": 12, "exe": "test.exe", "title": "A"}
    sibling = {**win, "hwnd": 11}
    turn.target = win
    turn.windows = {1: win, 2: sibling}
    turn.runtime.io = NS(target=10, foreground=lambda: 11)
    turn.allowed = lambda _: sibling
    w = Watch(10, 12, "A", frozenset(), None, "click_control", True, bindings=frozenset({(10, 12)}))
    assert w.opened_window(turn) == 2
    turn.read_next = (2, sibling)
    result = await turn.control.before(Call("bad", "click_control", '{"id":1}'))
    assert result["ok"] is False and turn.result is None
    turn.windows[3] = {**sibling, "hwnd": 12}
    assert not w.opened_window(turn)


def test_combined_tree_one_snapshot(monkeypatch):
    a = browser_links.a
    base = NS(CachedProcessId=10)
    snapshot = Mock(return_value=(base, {}))
    monkeypatch.setattr(a, "_snapshot", snapshot)
    monkeypatch.setattr(a, "_inspect", Mock(return_value=[]))
    doc = NS(links=[], marked=[], selected=[], headings=["new"])
    monkeypatch.setattr(browser_links, "_read", Mock(return_value=doc))
    rows = browser_links._combined(None, None, 1, 10, (0, 0, 900, 600), 72)
    assert rows.page["headings"] == ["new"]
    assert snapshot.call_count == 1


@pytest.mark.parametrize(
    "remaining,allowed",
    [
        ("点击近期项目并核对状态。", True),
        ("不要点击近期项目。", False),
        ("先核实是否可以点击近期项目", False),
        ("点击近期项目详情", False),
    ],
)
def test_semantic_prediction_is_an_intersection_of_three_sources(turn, remaining, allowed):
    candidate_turn(turn)
    turn.text = "请点击目录，然后点击近期项目，核对状态。"
    turn.snapshot["controls"][0]["role"] = "button"
    turn.elements[8].update(role="button", in_document=True)
    delta = {"controls_added": ["button · 近期项目"], "controls_removed": ["button · 目录"]}
    reply = {"ok": True, "observation": {"changes": delta}}
    cmd = {"name": "click_control", "remaining": remaining}
    cue = next_view.propose(turn, cmd, reply, 0)
    assert bool(cue) == allowed
    if cue:
        assert next_view.resolve(turn, cue, {"click_control": []}, "window")["arguments"] == {"id": 8}
    turn.text = "请点击目录。"
    assert not next_view.propose(turn, cmd, reply, 0)


def test_small_motion_does_not_invalidate_all_finishes():
    frame = np.zeros((400, 600), np.uint8)

    def jpeg():
        return cv2.imencode(".jpg", frame)[1].tobytes()

    initial = jpeg()
    frame[:40, :40] = 255
    assert not layout_changed(initial, jpeg())
    frame[:220, :] = 225
    assert layout_changed(initial, jpeg())


@pytest.mark.asyncio
async def test_frame_subscription_is_cancelled_on_shutdown():
    feed = SceneFeed(NS(screen=NS(window=NS())))
    feed._binding = lambda: (1, 2)
    feed.frame = lambda: None
    feed._users = 1
    event = asyncio.create_task(feed.wait_newer(time.perf_counter()))
    await asyncio.sleep(0)
    assert not event.done()
    await feed.shutdown()
    assert await asyncio.wait_for(event, 0.2) is None


def test_action_intervals_from_completed_speech_exclude_observation(turn):
    token = diagnostics.begin(turn, turn)
    turn.asr_final_at = 12
    diagnostics.action_boundary(turn, 12.56)
    diagnostics.action_boundary(turn, 13.10)
    data = diagnostics.end(token, turn, "desktop")
    assert data["asr_to_action_ms"] == 560
    assert data["action_intervals_ms"] == [540]


def test_voice_sequence_is_not_a_stop_or_an_obsolete_request():
    assert claim_guard.continuation_piece("接着往下滑一下", "打开刚才的页面")
    assert not claim_guard.continuation_piece("等等，不要再往下滑了", "先打开页面")
    assert not claim_guard.explicit_operation("请解释一下如何向下滚动")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["recovers", "background", "asked_to_show", "revision"])
async def test_blank_renderer_is_not_a_clickable_page(turn, case):
    from galfdesk.reactive import scroll_ready

    flat = cv2.imencode(".jpg", np.full((400, 640, 3), 65, dtype=np.uint8))[1].tobytes()
    loaded = cv2.imencode(
        ".jpg", np.random.default_rng(42).integers(0, 255, (360, 600), dtype=np.uint8)
    )[1].tobytes()
    turn.elements = {}
    turn.text = (
        "请后台往下滑"
        if case == "background"
        else "把网页往下滑给我看"
        if case == "asked_to_show"
        else "只往下滑"
    )
    turn.speech_additions = ()
    turn.rectangle = (10, 18, 600, 480)
    turn.allowed = lambda h: turn.target
    turn.dispatch_check = Mock(side_effect=asyncio.CancelledError if case == "revision" else None)
    turn.present_selected = AsyncMock()
    turn.runtime.io = NS(target=4, foreground=lambda: 56, window_rect=lambda h: turn.rectangle)
    value = flat if case == "background" else loaded
    turn.runtime.screen.window = NS(get=AsyncMock(side_effect=[NS(jpeg=flat)] + [NS(jpeg=value)] * 3))
    watch = NS(before_image=flat, hwnd=4)
    if case == "revision":
        with pytest.raises(asyncio.CancelledError):
            await scroll_ready(turn, watch)
    else:
        assert await scroll_ready(turn, watch) == (case != "background")
        assert watch.before_image == value
    assert turn.present_selected.await_count == int(case == "asked_to_show")
