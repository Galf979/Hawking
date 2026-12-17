"""Synthetic bindings and fake frame bytes only. No native captures or desktop actions."""

import asyncio
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import turn_view, window_vision
from galfdesk.runtime import ProtocolFailure
from galfdesk.scene_feed import SceneFeed

pytestmark = pytest.mark.asyncio


@pytest.fixture
def turn(monkeypatch):
    monkeypatch.setattr(turn_view.displays, "revision", lambda: 5)
    monkeypatch.setattr(turn_view.displays, "usable", lambda revision: revision == 5)
    monkeypatch.setattr(turn_view.accessibility, "private_scene", Mock(return_value=False))
    monkeypatch.setattr(window_vision, "display_stamp", lambda _: (5, (-200, 0, 960, 540)))
    windows = {n: dict(hwnd=n, pid=n + 900000, exe="fixture.exe", title=f"示例 {n}") for n in (11, 12)}
    io = NS(
        target=11,
        foreground=Mock(return_value=0),
        window_info=Mock(side_effect=lambda h: windows[h].copy()),
        window_rect=Mock(return_value=(-130, 20, 480, 365)),
    )
    w = window_vision.WindowVision(io)
    w.bind(11)

    async def render(_):
        return object(), (f"window-{w.hwnd}".encode(), 480, 365)

    w._read = AsyncMock(side_effect=render)
    desktop = NS(
        _epoch=1,
        native=io,
        taken=time.perf_counter(),
        latest=NS(jpeg=b"before-minimize"),
        allowed=None,
        excluded=set(),
    )

    async def read(age):
        if age == 0:
            desktop.latest = NS(jpeg=b"new-desktop")
            desktop.taken = time.perf_counter()
        return desktop.latest

    desktop.get = AsyncMock(side_effect=read)
    scene = NS(
        closed=False,
        window=w,
        desktop=desktop,
        allowed=None,
        excluded=w.excluded,
        get=AsyncMock(side_effect=AssertionError),
    )
    runtime = NS(armed=True, closed=False, io=io, screen=scene, generation=8)
    return NS(
        runtime=runtime,
        target=windows[11],
        rectangle=w.rect,
        generation=8,
        check=Mock(),
        windows=windows,
    )


def unbind(turn):
    target = turn.target
    assert turn.runtime.screen.window.release(target["hwnd"], target["pid"])
    turn.target = turn.rectangle = None
    turn.runtime.io.target = 0


async def test_verified_minimize_forgets_pixels_and_readies_authorized_next_view(turn):
    r, w = turn.runtime, turn.runtime.screen.window
    r.feed = SceneFeed(r)
    r.feed._users = 1
    await r.feed._sample(r.feed._binding())
    assert r.feed.frame().jpeg == b"window-11"
    previous = w._epoch
    # No lookup of a hidden window is needed to accept a matching receipt.
    r.io.window_rect.side_effect = ValueError("minimized")
    unbind(turn)
    assert (w.hwnd, w.pid, w.rect) == (0, 0, (0, 0, 0, 0))
    assert w.latest is w.previous is r.feed.frame() is None
    assert not w.taken and w._epoch > previous and not w.closed
    assert not w.release(11, 900011)
    assert await turn_view.evidence_frame(turn) == (b"new-desktop", "desktop")
    r.screen.desktop.get.assert_awaited_once_with(0)
    r.io.window_rect.side_effect = None
    r.io.target = 12
    w.bind(12)
    turn.target, turn.rectangle = turn.windows[12], w.rect
    assert not w.release(11, 900011)
    assert not w.release(12, 900011)
    assert await turn_view.evidence_frame(turn) == (b"window-12", "window")
    assert w.serial == 2 and r.feed.frame() is None
    r.screen.get.assert_not_awaited()


@pytest.mark.parametrize(
    "reason",
    ["io", "target", "window", "scope", "private", "shell", "unmasked", "disabled", "closed"],
)
async def test_unsafe_or_partial_release_never_grants_desktop_access(turn, reason):
    r, w = turn.runtime, turn.runtime.screen.window
    desktop = r.screen.desktop
    if reason == "scope":
        w.allowed = {11: 900011}
    unbind(turn)
    if reason == "io":
        r.io.target = 11
    elif reason == "target":
        turn.target = turn.windows[11]
    elif reason == "window":
        w.bind(11)
    elif reason == "scope":
        assert w.allowed == {11: 900011}
    elif reason == "private":
        r.io.foreground.return_value = 12
        turn.windows[12]["title"] = "Sign in"
    elif reason == "shell":
        r.io.foreground.return_value = 12
        turn.windows[12]["exe"] = "cmd.exe"
    elif reason == "unmasked":
        r.io.foreground.return_value = 12
        r.screen.excluded.add(12)
    elif reason == "disabled":
        r.screen.desktop = None
    else:
        await w.close()
    assert await turn_view.evidence_frame(turn) == (None, "none")
    desktop.get.assert_not_awaited()
    r.screen.get.assert_not_awaited()


async def test_refuse_desktop_provider_returning_frame_from_before_release(turn):
    desktop = turn.runtime.screen.desktop
    unbind(turn)
    desktop.get = AsyncMock(return_value=desktop.latest)
    assert await turn_view.evidence_frame(turn) == (None, "none")
    desktop.get.assert_awaited_once_with(0)


async def test_desktop_read_rejected_even_if_temporary_binding_has_already_been_released(turn):
    w = turn.runtime.screen.window
    unbind(turn)
    desktop = turn.runtime.screen.desktop

    async def read(_):
        w.bind(12)
        assert w.release()
        desktop.taken = time.perf_counter()
        return desktop.latest

    desktop.get.side_effect = read
    assert await turn_view.evidence_frame(turn) == (None, "none")


@pytest.mark.parametrize("next_window", [0, 11, 12])
async def test_release_fences_inflight_and_queued_window_reads(turn, next_window):
    w = turn.runtime.screen.window
    entered, resume = asyncio.Event(), asyncio.Event()
    original = w._read.side_effect

    async def delayed(_):
        old = await original(None)
        entered.set()
        await resume.wait()
        return old

    w._read.side_effect = delayed
    first = asyncio.create_task(w.get())
    await entered.wait()
    queued = asyncio.create_task(w.get())
    await asyncio.sleep(0)
    unbind(turn)
    if next_window:
        w.bind(next_window)
    resume.set()
    for job in (first, queued):
        with pytest.raises(ProtocolFailure):
            await job
    assert not w.samples and not w.serial and w.latest is None and w._read.await_count == 1
    if next_window:
        assert (await w.get()).jpeg == f"window-{next_window}".encode()


async def test_release_does_not_cancel_native_work_or_replace_next_job(turn):
    w = turn.runtime.screen.window
    work = w._job = asyncio.get_running_loop().create_future()
    unbind(turn)
    assert w._job is work and not work.done()
    work.set_result(b"discard")
    await asyncio.sleep(0)
    assert w._job is None
    w.bind(12)
    old = w._job = asyncio.get_running_loop().create_future()
    assert w.release()
    old.set_result(b"old")
    new = w._job = asyncio.get_running_loop().create_future()
    await asyncio.sleep(0)
    assert w._job is new
    new.cancel()


async def test_crop_waiting_for_previous_native_worker_cannot_read_the_new_window(turn, monkeypatch):
    w = turn.runtime.screen.window
    del w._read  # Exercise the real single-flight guard, but never start a native worker.
    start = Mock(side_effect=AssertionError("stale crop attempted a new read"))
    monkeypatch.setattr(window_vision.threading, "Thread", start)
    prior = w._job = asyncio.get_running_loop().create_future()
    crop = asyncio.create_task(w.crop((0, 30, 40, 30)))
    await asyncio.sleep(0)
    assert w.lock.locked()
    unbind(turn)
    w.bind(12)
    prior.set_result(None)
    with pytest.raises(ProtocolFailure):
        await crop
    start.assert_not_called()
