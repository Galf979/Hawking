"""No OS capture. Simulate a window provider, UIA work, and independently scheduled turns."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import turn_view as v
from galfdesk.media import Frame


@pytest.fixture
def pipeline(monkeypatch):
    fake = NS(now=100.0, renders=0, changed=False)
    monkeypatch.setattr(v, "time", NS(perf_counter=lambda: fake.now))
    target = dict(hwnd=12, pid=752011, exe="example.exe", title="Window")
    w = NS(
        hwnd=12,
        pid=target["pid"],
        rect=(-700, 40, 700, 480),
        _epoch=1,
        _job=None,
        latest=None,
        taken=0.0,
        allowed=None,
        excluded=set(),
        native=object(),
    )

    async def get(age):
        if not w.latest or fake.now - w.taken >= age:
            fake.renders += 1
            w.taken = fake.now
            w._job = object()
            if w.latest is None or fake.changed:
                w.latest = Frame(f"sample {fake.renders}".encode(), fake.renders, "window", 700, 480)
        return w.latest

    w.get = AsyncMock(side_effect=get)
    screen = NS(window=w, desktop=NS(get=AsyncMock(side_effect=AssertionError)), allowed=None)
    io = NS(target=w.hwnd, window_info=Mock(return_value=target.copy()))
    r = NS(io=io, screen=screen, armed=True, model_led=True, generation=2)
    r.turn = t = NS(
        runtime=r, target=target, generation=2, rectangle=w.rect, speech_revision=0, check=Mock()
    )
    fake.inspect = Mock(return_value=False)
    monkeypatch.setattr(v.accessibility, "private_scene", fake.inspect)
    fake.turn, fake.window = t, w
    return fake


@pytest.mark.asyncio
async def test_prefetch_overlaps_control_scan_and_uses_one_render_and_one_inspection(pipeline):
    s = pipeline
    t = s.turn
    started = asyncio.Event()
    release = asyncio.Event()
    raw = s.window.get.side_effect

    async def capture(age):
        started.set()
        await release.wait()
        return await raw(age)

    s.window.get.side_effect = capture
    assert v.prime(t)
    t.runtime.io.window_info.assert_not_called()
    assert not v.prime(t)
    # Simulated control scan can only finish once the render has actually started.
    await asyncio.wait_for(started.wait(), 1)
    release.set()
    await asyncio.wait_for(asyncio.shield(t._view_prime.task), 1)
    assert s.renders == 1 and s.inspect.call_count == 1
    assert await v.evidence_frame(t) == (b"sample 1", "window")
    assert s.renders == 1 and s.inspect.call_count == 1 and t._view_prime is None
    t.runtime.screen.desktop.get.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    ["quick", "fast_view", "fast_speech_view", "disabled", "test", "disarmed", "unbound", "old"],
)
async def test_no_speculative_work_for_fast_actions_or_unavailable_scope(pipeline, reason):
    t = pipeline.turn
    if reason == "disabled":
        t.runtime.model_led = False
    elif reason == "test":
        t.runtime.screen.allowed = {}
    elif reason == "disarmed":
        t.runtime.armed = False
    elif reason == "unbound":
        t.target = None
    elif reason == "old":
        t.runtime.generation += 1
    else:
        setattr(t, reason, True)
    assert not v.prime(t)
    await asyncio.sleep(0)
    pipeline.window.get.assert_not_awaited()
    t.runtime.screen.desktop.get.assert_not_awaited()
    pipeline.inspect.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason", ["speech", "binding", "title", "revision", "generation", "protection", "restricted"]
)
async def test_changed_authority_or_intent_blocks_reuse(pipeline, reason):
    s = pipeline
    t = s.turn
    assert v.prime(t)
    await t._view_prime.task
    if reason == "speech":
        t.speech_revision += 1
    elif reason == "binding":
        s.window._epoch += 1
    elif reason == "revision":
        t.display_revision = 9999
    elif reason == "generation":
        t.runtime.generation += 1
    elif reason == "protection":
        s.window.excluded.add(s.window.hwnd)
    elif reason == "restricted":
        t.runtime.screen.allowed = {}
    else:
        t.runtime.io.window_info.return_value["title"] = "Sign in"
    assert await v.evidence_frame(t) == (None, "none")
    assert t._view_prime is None
    t.runtime.screen.desktop.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_obsolete_or_expired_pixels_are_checked_again(pipeline):
    s = pipeline
    t = s.turn
    assert v.prime(t)
    await t._view_prime.task
    s.now += 0.3
    # An identical fresh render preserves the already checked bytes.
    assert await v.evidence_frame(t) == (b"sample 1", "window")
    assert s.renders == 2 and s.inspect.call_count == 1
    assert v.prime(t)
    await t._view_prime.task
    s.now += 0.2
    s.changed = True
    s.inspect.return_value = True
    assert await v.evidence_frame(t) == (None, "none")
    assert s.inspect.call_count == 3


@pytest.mark.asyncio
async def test_later_effect_fence_forces_a_fresh_inspection(pipeline):
    s = pipeline
    assert v.prime(s.turn)
    await s.turn._view_prime.task
    s.changed = True
    s.now += 0.09
    assert await v.evidence_frame(s.turn, after=s.now - 0.02) == (b"sample 2", "window")
    assert s.renders == 2 and s.inspect.call_count == 2


@pytest.mark.asyncio
async def test_revocation_during_join_does_not_cancel_new_speech_turn(pipeline):
    t = pipeline.turn
    started = asyncio.Event()

    async def blocked(age):
        started.set()
        await asyncio.Event().wait()

    pipeline.window.get.side_effect = blocked
    assert v.prime(t)
    await asyncio.wait_for(started.wait(), 1)
    reader = asyncio.create_task(v.evidence_frame(t))
    await asyncio.sleep(0)
    t.speech_revision += 1
    v.discard(t)
    v.discard(t)
    assert await asyncio.wait_for(reader, 1) == (None, "none")
    assert t._view_prime is None
    pipeline.inspect.assert_not_called()


@pytest.mark.asyncio
async def test_cancelling_the_waiter_cancels_the_unneeded_job(pipeline):
    started = asyncio.Event()

    async def blocked(age):
        started.set()
        await asyncio.Event().wait()

    pipeline.window.get.side_effect = blocked
    t = pipeline.turn
    assert v.prime(t)
    worker = t._view_prime.task
    await asyncio.wait_for(started.wait(), 1)
    reader = asyncio.create_task(v.evidence_frame(t))
    await asyncio.sleep(0)
    reader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reader
    assert worker.cancelled() and t._view_prime is None
    pipeline.inspect.assert_not_called()
