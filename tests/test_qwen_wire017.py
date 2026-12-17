"""Captured event shapes, synthetic values. Does not use network, audio or a credential store."""

import asyncio
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import planner, qwen_tasks
from galfdesk import qwen_config as cfg
from galfdesk import qwen_wire as wire
from galfdesk.provider_scope import qwen_only
from galfdesk.qwen_live import QwenDuplex
from galfdesk.runtime import ProtocolFailure

PREFIX = "conversation.item.input_audio_transcription."


def message(kind, item_id="i", **kwargs):
    return dict(type=kind, item_id=item_id, **kwargs)


@pytest.fixture
def app():
    r = NS(
        armed=True,
        busy=False,
        turn=None,
        hold_until=0,
        generation=1,
        stop=Mock(),
        start=Mock(),
        check_progress=lambda _: False,
    )
    link = QwenDuplex(r, "", Mock())
    link.running = True
    return link


@pytest.mark.asyncio
async def test_three_vad_segments_one_decision(app):
    ev = app.event
    start = "input_audio_buffer.speech_started"
    stop = "input_audio_buffer.speech_stopped"
    previous = ""
    for i, word in enumerate(("请在当前网页。", "往下滑一下。", "不要点击。")):
        await ev(message(start, str(i)))
        await ev(message(PREFIX + "delta", str(i), text=word[:2]))
        await ev(message(stop, str(i)))
        if i:
            await ev(message(PREFIX + "completed", str(i - 1), transcript=previous))
        previous = word
    assert not app.r.start.called
    assert len(app.pending) == 1
    await ev(message("response.created", response={"id": "reply"}))
    await ev(message("response.done", response={"id": "reply", "status": "completed"}))
    assert not app.r.start.called
    await ev(message(PREFIX + "completed", "2", transcript=previous))
    app.r.start.assert_called_once()
    assert app.r.start.call_args.args[1].transcript == "请在当前网页。往下滑一下。不要点击。"
    await ev(message("response.done", response={"id": "reply", "status": "completed"}))
    assert app.owner.responses.qsize() == 1
    await ev(message(start, "2"))
    assert app.current is app.owner


@pytest.mark.asyncio
async def test_stopped_utterance_cannot_resurrect(app):
    ev = app.event
    await ev(message("input_audio_buffer.speech_started", "first"))
    await ev(message("input_audio_buffer.speech_stopped", "first"))
    await ev(message(PREFIX + "completed", "first", transcript="打开窗口"))
    await ev(message("response.created", response={"id": "before"}))
    app.r.busy = True
    app.r.turn = NS()
    old = app.owner
    await ev(message("input_audio_buffer.speech_started", "two"))
    assert app.r.hold_until > time.monotonic()
    await ev(message(PREFIX + "completed", "two", transcript="停止"))
    assert app.r.hold_until == 0 and old.closed
    app.r.stop.assert_called_once_with(False)
    await ev(message("response.done", response={"id": "before", "status": "completed"}))
    assert old.responses.empty()


@pytest.mark.asyncio
async def test_no_speech_during_visual_commit(app):
    await app.event(message("input_audio_buffer.committed"))
    await app.event(message(PREFIX + "completed", transcript="伪转写"))
    await app.event(message("response.created", response={"id": "unknown"}))
    assert not app.r.start.called and not app.active


@pytest.mark.asyncio
async def test_partial_and_late_response_are_not_input(app):
    await app.event(message("input_audio_buffer.speech_started"))
    await app.event(message(PREFIX + "delta", text="删除"))
    await app.event(message("input_audio_buffer.speech_stopped"))
    app.current.ended_at = time.perf_counter() - 7
    app.check_expiry()
    await app.event(message(PREFIX + "completed", transcript="打开文件"))
    await app.event(message("response.created", response={"id": "retired"}))
    assert not app.r.start.called and not app.active


@pytest.mark.asyncio
async def test_keyboard_invalidation_retires_inflight_voice(app):
    await app.event(message("input_audio_buffer.speech_started"))
    await app.event(message("input_audio_buffer.speech_stopped"))
    await app.event(message(PREFIX + "completed", transcript="打开文件"))
    await app.event(message("response.created", response={"id": "old"}))
    old = app.owner
    app.invalidate()
    await app.event(message("response.done", response={"id": "old", "status": "completed"}))
    assert old.closed and old.responses.empty()
    with pytest.raises(asyncio.CancelledError):
        app.guard(NS(check=Mock()), old)


@pytest.mark.asyncio
async def test_voice_commit_is_one_serial_exchange():
    w = wire.Wire(None, True)
    w.send = AsyncMock()
    await w.commit_image(b"image")
    items = w.send.await_args_list
    assert [it.args[0] for it in items] == [
        "session.update",
        "input_audio_buffer.append",
        "input_image_buffer.append",
        "input_audio_buffer.commit",
        "session.update",
    ]
    assert items[0].kwargs["session"]["turn_detection"] is None
    assert items[-1].kwargs["session"]["turn_detection"] == wire.VAD


@pytest.mark.parametrize(
    "item",
    [
        "wss://example.com/foo",
        "http://foo.cn-beijing.maas.aliyuncs.com/",
        "x/../../other",
        "a@b",
        "https://example.com",
        ".bad",
        "wss://other@foo.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime",
    ],
)
def test_only_trusted_workspace_endpoint(item):
    with pytest.raises(ValueError):
        cfg.endpoint(item)


def test_key_never_in_endpoint(monkeypatch):
    monkeypatch.setattr(cfg, "load_workspace", lambda: "llm-testing")
    uri = cfg.endpoint()
    assert uri == "wss://llm-testing.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime?model=" + cfg.MODEL
    assert uri == cfg.endpoint(uri)


@pytest.mark.asyncio
async def test_ancillary_requests_never_load_ark(monkeypatch):
    monkeypatch.setattr(planner, "load_ark", lambda: pytest.fail("cross provider"))
    request = AsyncMock(return_value={"scope": "all_only"})
    monkeypatch.setattr(wire, "request_json", request)
    mark = qwen_only.set(True)
    try:
        assert (await planner.request_json("scope", {}, None))["scope"] == "all_only"
        request.assert_awaited_once()
    finally:
        qwen_only.reset(mark)


@pytest.mark.asyncio
async def test_repeated_call_cannot_reach_dispatch():
    w = wire.Wire(None)
    w.consumed.add("aa")
    obj = dict(
        status="completed",
        output=[dict(type="function_call", name="scroll", arguments='{"steps":1}', call_id="aa")],
    )
    channel = NS(next=AsyncMock(return_value=obj))
    t = NS(check=Mock(), apply=AsyncMock())
    with pytest.raises(ProtocolFailure, match="重复"):
        await qwen_tasks.execute(t, w, channel, qwen_tasks.View())
    t.apply.assert_not_awaited()


def test_incomplete_call_rejected():
    with pytest.raises(ProtocolFailure):
        wire.output({"status": "cancelled", "output": []})
    with pytest.raises(ProtocolFailure):
        wire.output({"status": "completed", "output": [{"type": "function_call", "name": "scroll"}]})
