"""In-memory timing and privacy races. No real desktop, COM objects or images."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import scene_feed
from galfdesk import turn_view as view
from galfdesk.media import Frame


@pytest.fixture
def scene(monkeypatch):
    clock = NS(now=100.0)
    fake_time = NS(perf_counter=lambda: clock.now)
    monkeypatch.setattr(view, "time", fake_time)
    monkeypatch.setattr(scene_feed, "time", fake_time)
    target = dict(hwnd=251, pid=713014, exe="client.exe", title="Workspace")
    w = NS(
        hwnd=target["hwnd"],
        pid=target["pid"],
        _epoch=5,
        _job=None,
        lock=asyncio.Lock(),
        rect=(-860, 0, 860, 480),
        closed=False,
        allowed=None,
        excluded=set(),
        native=object(),
        latest=Frame(b"initial", 3, "window", 860, 480),
        taken=clock.now,
    )
    screen = NS(
        window=w, desktop=NS(get=AsyncMock(side_effect=AssertionError)), closed=False, allowed=None
    )
    io = NS(target=w.hwnd, window_info=Mock(return_value=target.copy()))
    r = NS(io=io, closed=False, armed=True, generation=2, screen=screen)
    t = NS(runtime=r, generation=2, target=target, rectangle=w.rect, check=Mock())
    s = NS(window=w, turn=t, clock=clock, privacy=False, change=False)

    def inspect(hwnd):
        assert hwnd == w.hwnd
        clock.now += 0.45
        return s.privacy

    async def read(max_age):
        if clock.now - w.taken >= max_age:
            clock.now += 0.08
            w.taken = clock.now
            # WindowVision advances taken but retains the identical Frame
            # when the fresh capture has not changed.
            if s.change:
                w.latest = Frame(b"new pixels", 4, "window", 860, 480)
        return w.latest

    w.get = AsyncMock(side_effect=read)
    s.inspect = Mock(side_effect=inspect)
    monkeypatch.setattr(view.accessibility, "private_scene", s.inspect)
    return s


@pytest.mark.asyncio
async def test_expensive_privacy_check_refreshes_same_image_without_lengthening_cache(scene):
    w = scene.window
    assert await view.evidence_frame(scene.turn) == (b"initial", "window")
    assert [call.args[0] for call in w.get.await_args_list] == [0.15, 0]
    assert w.taken == scene.clock.now
    scene.inspect.assert_called_once_with(w.hwnd)
    scene.turn.runtime.screen.desktop.get.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["content", "privacy", "rebind", "generation", "stale", "title"])
async def test_no_unchecked_pixels_after_slow_check(scene, change):
    w = scene.window
    rt = scene.turn.runtime
    if change == "content":
        scene.change = True
    elif change == "privacy":
        scene.privacy = True
    elif change == "stale":
        w.get.side_effect = None
        w.get.return_value = w.latest
    else:

        def interrupted(hwnd):
            scene.clock.now += 0.35
            if change == "rebind":
                w._epoch += 1
            elif change == "generation":
                rt.generation += 1
            else:
                rt.io.window_info.return_value["title"] = "登录"
            return False

        scene.inspect.side_effect = interrupted
    assert await view.evidence_frame(scene.turn) == (None, "none")
    assert w.get.await_count == (2 if change in ("content", "stale") else 1)
    rt.screen.desktop.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_live_feed_and_planner_share_an_inflight_screening(scene, monkeypatch):
    t = scene.turn
    r = t.runtime
    r.feed = scene_feed.SceneFeed(r)
    enter, release = asyncio.Event(), asyncio.Event()
    original = r.feed._sample

    async def delayed(key):
        enter.set()
        await release.wait()
        await original(key)

    monkeypatch.setattr(r.feed, "_sample", delayed)
    async with r.feed.active():
        await asyncio.wait_for(enter.wait(), 1)
        reader = asyncio.create_task(view.evidence_frame(t))
        await asyncio.sleep(0)
        release.set()
        assert await reader == (b"initial", "window")
        scene.inspect.assert_called_once()
        assert r.feed.frame().captured_at == scene.window.taken
    assert r.feed._readers == 0 and r.feed._sampling is None


@pytest.mark.asyncio
async def test_active_decision_suppresses_speculation_and_reuses_recent_check(scene):
    t = scene.turn
    r = t.runtime
    r.feed = scene_feed.SceneFeed(r)
    async with r.feed.active():
        assert await view.evidence_frame(t) == (b"initial", "window")
        assert r.feed.frame().jpeg is scene.window.latest.jpeg
        assert await view.evidence_frame(t) == (b"initial", "window")
        scene.inspect.assert_called_once()
        assert not r.feed._readers
