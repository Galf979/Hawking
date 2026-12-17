"""Synthetic duplex events and a read-only prefetch spy. No devices, users or network."""

import asyncio
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk.live import Duplex, SpokenPlan

pytestmark = pytest.mark.asyncio
ASR = "conversation.item.input_audio_transcription."
CALL = "response.function_call_arguments.done"
REQUEST = "请把当前项目标题修正。"


@pytest.fixture
def live():
    r = NS(model_led=True, enhance=True, armed=True, generation=1, busy=False, turn=None)
    r.prepared = []
    r.stages = []

    def start(audio, provider=None, *, text=""):
        r.busy = True
        r.generation += 1
        r.provider = provider
        turn = r.turn = NS(
            check=Mock(), runtime=r, trail=[], result=None, text=text, generation=r.generation
        )

        def prepare_next():
            r.prepared.append((turn.text or turn.transcript, len(turn.trail)))

        async def apply(calls):
            r.stages.append(turn.live_boundary)
            turn.trail.append((calls[0].name, True))
            return {"ok": True, "observation": {"effect": "confirmed"}}

        turn.prepare_next = prepare_next
        turn.apply = apply

    r.start = Mock(side_effect=start)
    link = Duplex(r, "", Mock())
    link.running = True
    link.output = AsyncMock()
    yield link
    for timer in link._grace.values():
        timer.cancel()


async def event(live, name, key="q", **fields):
    await live.event(
        {"type": name, ("item_id" if name.startswith(ASR) else "question_id"): key, **fields}
    )


async def issue(live, identifier, key="q"):
    await event(
        live,
        CALL,
        key,
        items=[{"name": "observe", "call_id": identifier, "arguments": "{}"}],
    )


async def settle(live):
    if live.pending:
        await asyncio.wait_for(asyncio.gather(*list(live.pending)), 0.4)


async def begin(live, *, late=False, batches=1, end=False):
    await event(live, ASR + "started")
    await event(live, ASR + "delta", text="删除草稿。")
    if not late:
        await event(live, ASR + "completed", text=REQUEST)
    await event(live, "response.created")
    for i in range(batches):
        await issue(live, str(i))
    if end:
        await event(live, "response.done")
    if late:
        await asyncio.sleep(0)
        assert not live.r.prepared and not live.r.start.called
        await event(live, ASR + "completed", text=REQUEST)
    await settle(live)
    live.r.start.assert_called_once()
    assert live.r.prepared == [(REQUEST, 0)]
    plan = live.r.provider
    assert isinstance(plan, SpokenPlan)
    plan.recover = AsyncMock()
    return plan


@pytest.mark.parametrize(("batches", "late"), [(1, False), (1, True), (2, True)])
async def test_last_batch_only_is_a_live_boundary_and_handoff_needs_no_sleep(live, batches, late):
    plan = await begin(live, batches=batches, late=late, end=True)
    start = time.perf_counter()
    await asyncio.wait_for(plan.run(live.r.turn, None), 0.14)
    print("closed receipt ms", round(1000 * (time.perf_counter() - start), 2))
    assert live.r.stages == [False] * (batches - 1) + [True]
    assert live.output.await_count == batches
    assert live.r.prepared == [(REQUEST, i) for i in range(batches + 1)]
    plan.recover.assert_awaited_once_with(live.r.turn)
    assert plan.q.calls.empty() and plan.q.replanning


async def test_completion_without_a_sentinel_or_prefetch_hook_is_immediate(live):
    plan = await begin(live)
    plan.q.ended = True
    del live.r.turn.prepare_next
    await asyncio.wait_for(plan.run(live.r.turn, None), 0.14)
    assert live.r.stages == [True]
    plan.recover.assert_awaited_once()


async def test_text_only_closed_response_transfers_once_without_old_grace(live):
    await event(live, ASR + "completed", text=REQUEST)
    await event(live, "response.created")
    await event(live, "response.output_text.done", text="我来处理。")
    await asyncio.sleep(0)
    start = time.perf_counter()
    await event(live, "response.done")
    await asyncio.wait_for(settle(live), 0.14)
    print("closed text ms", round(1000 * (time.perf_counter() - start), 2))
    await issue(live, "stale")
    await event(live, "response.done")
    live.r.start.assert_called_once_with(None, text=REQUEST)
    assert live.r.prepared == [(REQUEST, 0)] and live.questions["q"].calls.empty()


async def test_preamble_then_real_call_cancels_the_text_route(live):
    await event(live, ASR + "completed", text=REQUEST)
    await event(live, "response.created")
    await event(live, "response.output_text.done", text="马上开始。")
    await asyncio.sleep(0)
    await issue(live, "a")
    await issue(live, "a")
    await event(live, "response.done")
    await settle(live)
    assert isinstance(live.r.provider, SpokenPlan)
    live.r.start.assert_called_once()
    assert live.r.prepared == [(REQUEST, 0)]


async def test_quiet_confirmed_receipt_hands_off_before_the_full_call_budget(live):
    plan = await begin(live)
    start = time.perf_counter()
    await asyncio.wait_for(plan.run(live.r.turn, None), 1.8)
    duration = time.perf_counter() - start
    print("quiet receipt ms", round(duration * 1000, 2))
    assert plan.REVIEW_QUIET <= duration < plan.CALL_TIMEOUT
    await issue(live, "late")
    assert live.r.stages == [False] and plan.q.calls.empty()
    plan.recover.assert_awaited_once_with(live.r.turn)


@pytest.mark.parametrize("source", ["arguments", "cancel_resume", "read", "no_enhance"])
async def test_keep_genuine_follow_up_calls_past_review_quiet_time(live, source):
    plan = await begin(live)
    plan.REVIEW_QUIET = 0.03
    plan.READ_QUIET = 0.22
    plan.CALL_TIMEOUT = 0.45
    live.CONTINUATION_SECONDS = 0.23
    original = live.r.turn.apply
    returned = asyncio.Event()

    async def apply(calls):
        reply = await original(calls)
        if len(live.r.stages) == 2:
            live.r.turn.result = {"mode": "desktop"}
        elif source == "read":
            reply.pop("observation")
        return reply

    async def output(*_):
        returned.set()

    live.r.turn.apply = apply
    live.output = output
    if source == "no_enhance":
        live.r.enhance = False
    running = asyncio.create_task(plan.run(live.r.turn, None))
    await asyncio.wait_for(returned.wait(), 0.2)
    if source == "arguments":
        await event(live, "response.function_call_arguments.delta", delta="{")
    elif source == "cancel_resume":
        await event(live, "response.canceled")
        await event(live, "response.done")
    await asyncio.sleep(0.07)
    assert not running.done()
    if source == "cancel_resume":
        await event(live, "response.created")
    await issue(live, "2")
    await event(live, "response.done")
    await asyncio.wait_for(running, 0.2)
    assert live.r.stages == [False, True]
    assert live.r.prepared == [(REQUEST, 0), (REQUEST, 1)]
    plan.recover.assert_not_awaited()


async def test_idle_queue_releases_immediately_on_keyboard_invalidation(live):
    plan = await begin(live)
    job = asyncio.create_task(plan.run(live.r.turn, None))
    await asyncio.sleep(0)
    assert plan.q.waiting
    live.invalidate()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(job, 0.15)
    plan.recover.assert_not_awaited()
    assert not plan.q.calls.qsize()


async def test_completed_addition_discards_predictions_after_revision_before_waking_planner(live):
    await begin(live)
    turn = live.r.turn
    turn.speech_revision = 0
    turn.speech_changed = asyncio.Event()
    seen = []

    def discard():
        seen.append((turn.speech_revision, turn.speech_additions, turn.speech_changed.is_set()))

    turn.discard_predictions = discard
    extra = "接下来请打开第二项。"
    await event(live, ASR + "started", "b")
    await event(live, ASR + "delta", "b", text=extra)
    assert not seen
    await event(live, ASR + "completed", "b", text=extra)
    assert seen == [(1, (extra,), False)] and turn.speech_changed.is_set()
    assert live.r.start.call_count == 1


async def test_closed_receipt_is_bounded_and_cannot_block_the_audio_receiver(live):
    plan = await begin(live, end=True)
    entered = asyncio.Event()

    async def stall(*_):
        assert live.r.prepared == [(REQUEST, 0), (REQUEST, 1)]
        entered.set()
        await asyncio.Event().wait()

    live.output = stall
    running = asyncio.create_task(plan.run(live.r.turn, None))
    await asyncio.wait_for(entered.wait(), 0.2)
    await event(live, ASR + "started", "new")
    await event(live, ASR + "delta", "new", text="下一句")
    assert live.questions["new"].partial == "下一句"
    await event(live, ASR + "failed", "new")
    await asyncio.wait_for(running, 0.4)
    plan.recover.assert_awaited_once()
    assert live.r.start.call_count == 1
