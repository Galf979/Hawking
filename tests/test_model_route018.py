"""Model isolation, telemetry, and progress receipts. No desktop access or network."""

import asyncio
import json
import time
from unittest.mock import AsyncMock, Mock

import pytest
from test_retry_budget121 import turn as turn

from galfdesk import ark_transport, decision_flow, diagnostics, model_route, planner
from galfdesk.planner import request_json as local_request
from galfdesk.runtime import Call


@pytest.mark.asyncio
async def test_assisted_voice_warmup_keeps_first_audio_and_stops_padding_on_image(turn, monkeypatch):
    from galfdesk import live

    turn.runtime.planner_profile = "deepseek"
    turn.runtime.armed = True
    link = live.Duplex(turn.runtime, None, Mock())
    link.running = True
    sent = []

    async def send(kind, **kw):
        sent.append(kw["audio"])
        link.first_frame_at = time.perf_counter()

    link.wire = Mock(send=send)
    monkeypatch.setattr(live, "precise_sleep", AsyncMock())

    async def audio():
        yield b"a" * live.CHUNK

    await link.audio(audio())
    assert sent == [live.b64(bytes(live.CHUNK)), live.b64(b"a" * live.CHUNK)]


@pytest.mark.asyncio
async def test_title_transition_repairs_locally_before_next_inference(turn, monkeypatch):
    from galfdesk import turn_view

    turn.target["title"] = "old"
    turn.allowed = lambda hwnd: {**turn.target, "title": "new"}

    async def updated():
        turn.target = dict(turn.target, title="new")
        return {**turn.snapshot, "active": "new"}

    turn.observe = AsyncMock(side_effect=updated)
    monkeypatch.setattr(
        turn_view, "evidence_frame", AsyncMock(side_effect=[(None, "none"), (b"fresh", "window")])
    )

    async def model(_, payload, jpeg, **kw):
        assert payload["view"]["active"] == "new" and jpeg == b"fresh"
        return {"name": "stop", "arguments": {"summary": "没有可用目标"}}

    stub = AsyncMock(side_effect=model)
    monkeypatch.setattr(planner, "request_json", stub)
    with model_route.use_profile("deepseek"):
        await planner.Planner(turn.text).continue_task(turn)
    stub.assert_awaited_once()


@pytest.mark.asyncio
async def test_parallel_scopes_never_mix_or_escalate_to_another_model(monkeypatch):
    seen = []
    monkeypatch.setattr(planner, "load_ark", lambda: "dummy")

    async def post(url, key, body, seconds):
        await asyncio.sleep(0)
        seen.append(body["model"])
        assert body["model"] == model_route.MODELS[model_route.current()]
        assert body["thinking"]["type"] == "disabled"
        return {"choices": [{"finish_reason": "stop", "message": {"content": '{"ok":true}'}}]}

    monkeypatch.setattr(ark_transport, "post_json", post)

    async def run(p):
        with model_route.use_profile(p):
            token = decision_flow.lane.set("review")
            try:
                assert (await planner.request_json("json", {}, None))["ok"]
                assert await asyncio.to_thread(decision_flow.model) == model_route.MODELS[p]
            finally:
                decision_flow.lane.reset(token)

    await asyncio.gather(*(run(k) for k in model_route.MODELS))
    assert sorted(seen) == sorted(model_route.MODELS.values())
    assert model_route.current() == "legacy"


@pytest.mark.asyncio
async def test_mismatch_never_touches_transport(monkeypatch):
    monkeypatch.setattr(ark_transport, "_acquire", lambda: pytest.fail("should not connect"))
    with model_route.use_profile("deepseek"), pytest.raises(ValueError, match="模型"):
        await ark_transport.post_json(planner.URL, "dummy", {"model": planner.MODEL}, 3)
    with pytest.raises(ValueError), model_route.use_profile("stranger"):
        pytest.fail("unknown")


@pytest.mark.asyncio
async def test_cancellation_restores_models_and_logs_only_fixed_names(monkeypatch, turn):
    started = asyncio.Event()

    async def wait(*a, **kw):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(planner, "_post", wait)
    monkeypatch.setattr(planner, "load_ark", lambda: "dummy")
    with model_route.use_profile("deepseek"):
        token = diagnostics.begin(turn, turn)
        task = asyncio.create_task(local_request("never_print", {"view": "never_print"}, b"image"))
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        row = diagnostics.end(token, turn, "interrupted")
    assert row["planner_profile"] == "deepseek"
    assert row["planner_calls"][0]["status"] == "cancelled"
    assert "never_print" not in json.dumps(row)
    assert model_route.selected() is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "matched,cells,ok", [(True, 1584, True), (True, 1583, False), (False, 1584, False)]
)
async def test_verified_fill_counts_as_progress_but_not_full_completion(turn, matched, cells, ok):
    t = turn
    t.text = "请在当前表格里填色画一张图"
    t.paint_target = (4, 12 if matched else 13)
    t.paint_receipt = {"in_place": True, "verified_rows": 44, "columns": 36, "verified_cells": cells}
    t.presentation_pending = False
    t.pipeline.stage = lambda *_: False
    call = Call("paint", "paint_sheet", json.dumps({"window": 1, "subject": "测试图"}))
    t.control.begin_plan({"name": "paint_sheet"}, "window")
    assert not await t.control.before(call)
    reply = await t.control.after(
        call, dict(t.snapshot), {"ok": True, "feedback": "绘图工具返回"}, time.perf_counter()
    )
    assert bool(reply.get("progress")) is ok
    assert (reply["observation"]["changes"].get("verified_cells") == 1584) is ok
    assert not t.result and t.control.need_visual and t.control.need_result


def test_the_default_profile_reviews_with_the_stronger_model():
    with model_route.use_profile("realtime"):
        assert decision_flow.model() == model_route.MODELS["deepseek"]
        token = decision_flow.lane.set("review")
        try:
            assert decision_flow.model() == decision_flow.REVIEW
        finally:
            decision_flow.lane.reset(token)
