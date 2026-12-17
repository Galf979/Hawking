"""Pure speech-event replays. No application windows, microphone, history or service."""

import asyncio
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk.live import Duplex, SpokenPlan

pytestmark = pytest.mark.asyncio
ASR = "conversation.item.input_audio_transcription."
FC = "response.function_call_arguments.done"


@pytest.fixture
def active():
    turn = NS(generation=8, result=None, check=Mock(), trail=[])
    runtime = NS(
        model_led=True,
        enhance=True,
        armed=True,
        busy=True,
        generation=8,
        hold_until=0,
        turn=turn,
        start=Mock(),
        check_progress=Mock(return_value=False),
    )
    turn.runtime = runtime

    def stop(_):
        runtime.generation += 1
        runtime.busy = False
        runtime.turn = None

    runtime.stop = Mock(side_effect=stop)
    link = Duplex(runtime, "", Mock())
    link.running = True
    link.output = AsyncMock()
    yield link, turn
    for timer in link._grace.values():
        timer.cancel()


async def emit(link, event, **fields):
    await link.event(dict(type=event, question_id="q", **fields))


async def settle(link):
    if link.pending:
        await asyncio.wait_for(asyncio.gather(*list(link.pending)), 1.3)


def call(name, identifier="1"):
    return dict(name=name, call_id=identifier, arguments="{}")


@pytest.mark.parametrize("resume", [False, True])
async def test_cancel_during_review_uses_plain_qasync_handle_without_when(active, monkeypatch, resume):
    link, turn = active
    link.CONTINUATION_SECONDS = 0.15
    q = link.current = link.question("q")
    q.ready.set()
    q.transcript = "显示当前窗口。"
    q.requested = q.dispatched = True
    q.worker = object()
    q.calls.put_nowait([call("present_window")])
    plan = SpokenPlan(link, q)
    plan.REVIEW_QUIET = 0.025
    plan.recover = AsyncMock()

    async def apply(items):
        turn.trail.append((items[0].name, True))
        if len(turn.trail) > 1:
            turn.result = {"mode": "desktop"}
        return {"ok": True, "observation": {"effect": "confirmed"}}

    turn.apply = apply
    task = asyncio.create_task(plan.run(turn, None))
    await asyncio.sleep(0)
    assert q.waiting
    loop = asyncio.get_running_loop()
    later = loop.call_later

    def qt_later(delay, callback, *args):
        # qasync's call_later schedules a timer but exposes only asyncio.Handle.
        handle = asyncio.Handle(callback, args, loop)
        later(delay, lambda: None if handle.cancelled() else callback(*args))
        return handle

    with monkeypatch.context() as local:
        local.setattr(loop, "call_later", qt_later)
        await emit(link, "response.canceled")
    assert not hasattr(link._grace[q.key], "when")
    await emit(link, "response.done")
    await asyncio.sleep(0.06)
    if resume:
        await emit(link, "response.created")
        await emit(link, FC, items=[call("observe", "2")])
        await emit(link, "response.done")
    await asyncio.wait_for(task, 0.45)
    assert not link._grace and not q.grace_until
    if resume:
        assert turn.trail == [("present_window", True), ("observe", True)]
        plan.recover.assert_not_called()
    else:
        assert turn.trail == [("present_window", True)]
        plan.recover.assert_awaited_once_with(turn)


@pytest.mark.parametrize(
    "text",
    [
        "你能识别这里的字吗？",
        "你现在看到什么了？",
        "你能看得到吗？",
        "这一项是什么用途？",
        "现在还要多久？",
        "怎么取消当前操作？",
        "你在忙吗？",
        "为什么还没有完成呢？",
        "别停，继续做。",
        "嗯哼。",
        "[键盘声]",
        "【笑声】",
        "额……",
    ],
)
@pytest.mark.parametrize("tool_first", [False, True])
async def test_inquiry_or_noise_cannot_supersede_a_running_task(active, text, tool_first):
    link, turn = active
    await emit(link, ASR + "started")
    assert link.r.hold_until > time.monotonic()
    await emit(link, "response.created")
    if tool_first:
        await emit(link, FC, items=[call("click_control")])
    await emit(link, ASR + "completed", text=text)
    await emit(link, "response.output_text.done", text="我正在处理。")
    await emit(link, "response.done")
    await settle(link)
    assert link.r.turn is turn and link.r.generation == 8 and not link.r.hold_until
    assert not hasattr(turn, "interrupt_reason")
    link.r.stop.assert_not_called()
    link.r.start.assert_not_called()
    assert not any(c.args[0] in ("answer", "error", "done") for c in link.notify.call_args_list)


@pytest.mark.parametrize(
    ("text", "reason", "new_work"),
    [
        ("停一下。", "voice_stop", False),
        ("请别再改了。", "voice_stop", False),
        ("你能不能别继续了？", "voice_stop", False),
        ("不对，把它换成第二种。", "speech_correction", True),
        ("不要改标题了，只选中第二项。", "speech_correction", True),
        ("你能否帮我打开下一项？", "new_intent", True),
        ("请把当前窗口放大。", "new_intent", True),
    ],
)
async def test_confirmed_steering_fences_immediately_and_labels_only_outgoing_turn(
    active, text, reason, new_work
):
    link, old = active
    await emit(link, ASR + "started")
    await emit(link, ASR + "delta", text=text)
    link.r.stop.assert_not_called()
    await emit(link, ASR + "completed", text=text)
    link.r.stop.assert_called_once_with(False)
    assert old.interrupt_reason == reason
    await emit(link, "response.created")
    await emit(link, FC, items=[call("observe")])
    await emit(link, "response.done")
    await settle(link)
    assert link.r.start.call_count == int(new_work)


async def test_keyboard_fence_rejects_late_voice_and_preserves_reason(active):
    link, old = active
    await emit(link, ASR + "started")
    link.invalidate()
    await emit(link, ASR + "completed", text="停止")
    await settle(link)
    assert old.interrupt_reason == "keyboard_input"
    link.r.stop.assert_not_called()
    link.r.start.assert_not_called()
