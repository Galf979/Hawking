"""Replay sparse and reordered Seed events without any network or desktop input."""

import asyncio

import pytest

from galfdesk.live import Duplex

pytestmark = pytest.mark.asyncio
STARTED = "conversation.item.input_audio_transcription.started"
COMPLETED = "conversation.item.input_audio_transcription.completed"
FC = "response.function_call_arguments.done"


class Runtime:
    armed = True

    def __init__(self):
        self.actions = []

    def start(self, _, provider):
        self.actions.append(("start", provider.q.key))

    def stop(self, _):
        self.actions.append(("stop", None))


@pytest.fixture
def live():
    channel = Duplex(Runtime(), "", lambda *_: None)
    channel.running = True
    channel.CONTINUATION_SECONDS = 0.08
    yield channel
    for timer in channel._grace.values():
        timer.cancel()


async def asr(live, key, text):
    await live.event({"type": COMPLETED, "item_id": key, "text": text})


async def created(live, key, **fields):
    await live.event({"type": "response.created", "question_id": key, **fields})


async def call(live, call_id="tool-1", **fields):
    await live.event(
        {"type": FC, "items": [{"call_id": call_id, "name": "observe", "arguments": "{}"}], **fields}
    )


async def drain(live):
    if live.pending:
        await asyncio.wait_for(asyncio.gather(*live.pending), 1)


@pytest.mark.parametrize("cancel", [False, True])
async def test_stop_fences_pending_older_calls(live, cancel):
    await live.event({"type": STARTED, "item_id": "A"})
    await created(live, "A", response_id="old")
    await call(live, response_id="old")
    if cancel:
        await live.event({"type": "response.canceled", "response_id": "old"})
    await asr(live, "B", "停止")
    await asr(live, "A", "打开网页")
    await drain(live)
    assert live.r.actions == [("stop", None)]
    assert live.questions["A"].blocked
    await created(live, "C")
    await asr(live, "C", "打开网页")
    await call(live)
    await drain(live)
    assert live.r.actions[-1] == ("start", "C")


async def test_keyboard_fences_older_stop_and_worker(live):
    await live.event({"type": STARTED, "item_id": "old-stop"})
    await created(live, "A")
    await call(live)
    await asr(live, "A", "切换到任务窗口")
    live.invalidate()
    await asr(live, "old-stop", "别动")
    await drain(live)
    assert not live.r.actions


async def test_older_response_id_cannot_cross_questions(live):
    await created(live, "A", response_id="ra")
    await asr(live, "A", "读页面")
    await call(live, response_id="ra")
    await drain(live)
    await created(live, "B", response_id="rb")
    await asr(live, "B", "翻到下一页")
    await call(live, "b", response_id="rb")
    await drain(live)
    await call(live, "stale", response_id="ra")
    await call(live, "mismatch", question_id="B", response_id="ra")
    await call(live, "unknown", response_id="rc")
    await live.event({"type": "response.done", "response_id": "ra"})
    await created(live, "A", response_id="ra")
    assert live.current.key == "B" and not live.current.ended
    assert live.current.calls.qsize() == 1
    assert live.current.calls.get_nowait()[0]["call_id"] == "b"


async def test_short_asr_replay_does_not_cancel_or_relaunch(live):
    for q, text in [("A", "打开网页"), ("B", "打开 网页。")]:
        await live.event({"type": STARTED, "item_id": q})
        await created(live, q)
        await asr(live, q, text)
        await asr(live, q, text)
        await call(live, q)
        await drain(live)
    assert live.r.actions == [("start", "A")]
    live._last_dispatch_at -= 3
    await created(live, "C")
    await call(live, "new")
    await asr(live, "C", "打开网页")
    await drain(live)
    assert live.r.actions[-1] == ("start", "C")


@pytest.mark.parametrize("late", [True, False])
async def test_seed_sparse_ids_and_late_transcription(live, late):
    await live.event({"type": STARTED, "item_id": "Q1"})
    if not late:
        await asr(live, "Q1", "选中第一项")
    await created(live, "Q1")
    await call(live, "one")
    await call(live, "one")
    await call(live, "two")
    await live.event(
        {
            "type": "response.output_text.done",
            "question_id": "Q1",
            "response_id": "R1",
            "text": "已选择",
        }
    )
    if late:
        await asr(live, "Q1", "选中第一项")
    await live.event({"type": "response.done"})
    await drain(live)
    assert live.r.actions == [("start", "Q1")]
    queue = live.questions["Q1"].calls
    assert [queue.get_nowait()[0]["call_id"] for _ in range(2)] == ["one", "two"]
    assert queue.get_nowait() is None and queue.empty()


@pytest.mark.parametrize("repeat_id", [True, False])
async def test_canceled_then_done_does_not_end_plan_before_continuation(live, repeat_id):
    await created(live, "Q")
    await asr(live, "Q", "搜索资料")
    await call(live)
    await drain(live)
    q = live.current
    q.calls.get_nowait()
    await live.event({"type": "response.canceled"})
    await live.event({"type": "response.done"})
    assert q.calls.empty()
    await created(live, "Q" if repeat_id else None)
    await call(live, "continued")
    await asyncio.sleep(0.12)
    assert live.current is q
    assert q.calls.get_nowait()[0]["call_id"] == "continued"
    assert q.calls.empty() and live.r.actions == [("start", "Q")]


async def test_missing_continuation_closes_queue_once(live):
    await created(live, "Q")
    await asr(live, "Q", "搜索资料")
    await call(live)
    await drain(live)
    q = live.current
    q.calls.get_nowait()
    await live.event({"type": "response.canceled"})
    await live.event({"type": "response.done"})
    await live.event({"type": "response.done"})
    assert await asyncio.wait_for(q.calls.get(), 1) is None
    assert q.calls.empty()


async def test_late_stop_cannot_erase_new_speech_or_release_superseded_calls(live):
    notices = []
    live.notify = lambda k, t: notices.append((k, t))
    await live.event({"type": STARTED, "item_id": "old"})
    await created(live, "old")
    await call(live, "old-call")
    await live.event({"type": STARTED, "item_id": "new"})
    await live.event(
        {"type": "conversation.item.input_audio_transcription.delta", "item_id": "new", "text": "看"}
    )
    await asr(live, "old", "停止")
    await drain(live)
    assert notices[-1] == ("partial", "看")
    assert not live.r.actions
    await asr(live, "new", "看看这个页面")
    await created(live, "new")
    await call(live, "new-call")
    await drain(live)
    assert live.r.actions == [("start", "new")]
    assert ("caption", "看看这个页面") in notices


async def test_failed_asr_rejects_its_own_queued_tools_without_stopping_previous_task(live):
    await created(live, "active")
    await asr(live, "active", "读取页面")
    await call(live)
    await drain(live)
    await live.event({"type": STARTED, "item_id": "noise"})
    await created(live, "noise")
    await call(live, "noise-call")
    await live.event({"type": "conversation.item.input_audio_transcription.failed", "item_id": "noise"})
    await drain(live)
    assert live.r.actions == [("start", "active")]
    assert live.questions["noise"].blocked
    assert not live.questions["active"].blocked
