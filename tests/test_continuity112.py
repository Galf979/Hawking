"""No user documents or real network calls; validate the speech/decision boundary."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import page_pen, planner
from galfdesk.desktop import parse
from galfdesk.runtime import Call
from galfdesk.virtual import VirtualRuntime, VirtualTurn


@pytest.mark.asyncio
async def test_new_words_interrupt_inflight_decision_without_replaying(monkeypatch):
    rt = VirtualRuntime(Mock(), None, Mock(), model_led=True, allowed={})
    rt.armed = True
    rt.leave_panel = AsyncMock()
    dispatch = AsyncMock()
    monkeypatch.setattr(VirtualTurn, "dispatch_control", dispatch)
    received = []
    old = asyncio.Event()
    cancelled = asyncio.Event()

    async def model(prompt, payload, jpeg, **kwargs):
        received.append(payload["goal"])
        if len(received) == 1:
            old.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        return {"name": "clarify", "arguments": {"question": "哪一份？"}}

    monkeypatch.setattr(planner, "request_json", model)
    try:
        task = rt.start(None, text="查看刚才的记录")
        await asyncio.wait_for(old.wait(), 1)
        t = rt.turn
        t.speech_additions = ("然后按日期排列",)
        t.speech_revision += 1
        t.speech_changed.set()
        await asyncio.wait_for(task, 1.5)
        assert cancelled.is_set() and received == ["查看刚才的记录", "查看刚才的记录 然后按日期排列"]
        assert t.result["mode"] == "clarify"
        dispatch.assert_not_awaited()
    finally:
        await rt.shutdown()


@pytest.mark.asyncio
async def test_incomplete_reply_refreshes_without_dispatch(monkeypatch):
    rt = VirtualRuntime(Mock(), None, Mock(), model_led=True, allowed={})
    rt.armed = True
    rt.leave_panel = AsyncMock()
    model = AsyncMock(
        side_effect=[
            planner.DecisionError("truncated"),
            {"name": "clarify", "arguments": {"question": "哪一个？"}},
        ]
    )
    monkeypatch.setattr(planner, "request_json", model)
    try:
        await rt.start(None, text="修改第一个")
        assert rt.turn.trail == [("clarify", True)]
        assert rt.turn.reply_retries == 1 and rt.turn.reply_issue == "truncated"
        assert model.await_count == 2 and rt.turn.control.replans == 1
    finally:
        await rt.shutdown()


def test_no_prefix_execution_and_no_malformed_reply():
    with pytest.raises(planner.DecisionError):
        planner._decode_response(
            {"choices": [{"finish_reason": "length", "message": {"content": '{"name":"press"}'}}]}
        )
    with pytest.raises(ValueError):
        planner._decode_response(
            {"choices": [{"message": {"content": '{"name":"press"} {"name":"press"}'}}]}
        )


def test_compact_vector_and_numeric_bounds():
    assert (
        len(page_pen.paths("E 450,300 100,150|C 0,1 100,230 400,320 900,890|Q 0,0 200,300 400,400"))
        == 3
    )
    assert page_pen.paths("120 130 180 190")[0] == ((120, 130), (180, 190))
    for bad in (
        "1,1 1001,100",
        "E 500,500 700,120",
        "100,200",
        "1,1 1,1",
        "1,1 2,2 | 2,2 1,1",
        "Z 1,2 2,3",
    ):
        with pytest.raises(ValueError):
            page_pen.paths(bad)
    with pytest.raises(ValueError):
        parse(Call("a", "write_text", json.dumps({"text": "x" * 501})), VirtualTurn.schema)
    pts = "|".join(f"{i},1 100,100 200,200 300,300 400,400 500,500" for i in range(15))
    assert len(pts) > 500
    assert (
        parse(Call("b", "draw_path", json.dumps({"points": pts})), VirtualTurn.schema)["points"] == pts
    )


@pytest.mark.asyncio
async def test_distinct_strokes_permitted_replay_refused():
    r = VirtualRuntime(Mock(), None, Mock(), model_led=True, allowed={})
    r.armed = True
    t = VirtualTurn(r, r.generation, text="给当前图案添两条线")
    t.observe = AsyncMock(return_value={"active": "测试画布"})
    t._stroke = AsyncMock(return_value="已发送")
    try:

        async def run(n, points):
            return await t.apply([Call(str(n), "draw_path", json.dumps({"points": points}))])

        assert (await run(1, "1,1 2,2"))["ok"]
        assert (await run(2, "4,4 5,5"))["ok"]
        assert not (await run(3, "2,2 1,1"))["ok"]
        assert t._stroke.await_count == 2 and not t.result
    finally:
        await r.shutdown()
