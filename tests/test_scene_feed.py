"""No windows, devices or network. All reads are from this in-memory fake."""

import asyncio
import time
from dataclasses import FrozenInstanceError
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import scene_feed
from galfdesk.media import Frame
from galfdesk.scene_feed import SceneFeed


class Window:
    def __init__(self):
        self.hwnd, self.pid = 84, 789010
        self.closed, self.excluded, self.allowed = False, set(), None
        self._epoch, self.taken, self.serial = 1, 0, 1
        self.latest = None
        self.lock = asyncio.Lock()
        self.reads = asyncio.Queue()
        self.gate = asyncio.Event()
        self.gate.set()

    async def get(self, max_age):
        assert 0 < max_age < 0.5
        self.reads.put_nowait(time.perf_counter())
        await self.gate.wait()
        self.taken = time.perf_counter()
        self.latest = Frame(b"fake", self.serial, "target", 640, 360)
        return self.latest


@pytest.fixture
def runtime(monkeypatch):
    w = Window()
    win = {"hwnd": w.hwnd, "pid": w.pid, "title": "窗口", "exe": "editor.exe"}
    io = SimpleNamespace(target=w.hwnd, window_info=Mock(return_value=win))
    screen = SimpleNamespace(window=w, closed=False, get=AsyncMock(side_effect=AssertionError))
    check = Mock(return_value=[])
    monkeypatch.setattr(scene_feed.accessibility, "private_scene", check)
    return SimpleNamespace(screen=screen, io=io, closed=False, armed=True, check=check, win=win)


async def read(w):
    return await asyncio.wait_for(w.reads.get(), 1.8)


@pytest.mark.asyncio
async def test_shared_producer_passive_read_and_two_fps(runtime):
    w = runtime.screen.window
    feed = SceneFeed(runtime)
    assert feed.frame() is None
    async with feed.active():
        async with feed.active():
            t0 = await read(w)
            first = feed.frame()
            assert first.jpeg is w.latest.jpeg
            assert (first.hwnd, first.pid, first.width, first.height) == (84, 789010, 640, 360)
            with pytest.raises(FrozenInstanceError):
                first.serial = 5
            calls = runtime.io.window_info.call_count
            assert all(feed.frame() == first for _ in range(20))
            assert runtime.io.window_info.call_count == calls
        assert feed.frame() == first
        assert await read(w) - t0 >= 0.5
        second = feed.frame()
        assert second.changed_at == first.changed_at < second.captured_at
        w.serial += 1
        await read(w)
        last = feed.frame()
        assert last.serial == 2 and last.changed_at == last.captured_at > first.changed_at
    assert feed.frame() is None and w.latest is not None
    assert not w.closed and w.reads.empty()
    runtime.screen.get.assert_not_awaited()
    await feed.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["unarmed", "missing", "pid", "title", "password", "error", "busy"])
async def test_fail_closed_no_desktop_capture(runtime, reason):
    w = runtime.screen.window
    if reason == "unarmed":
        runtime.armed = False
    elif reason == "missing":
        runtime.io.target = 0
    elif reason == "pid":
        runtime.win["pid"] += 1
    elif reason == "title":
        runtime.win["title"] = "Sign in - 密码"
    elif reason == "password":
        runtime.check.return_value = [(0, 0, 40, 20)]
    elif reason == "error":
        runtime.check.side_effect = ValueError("inaccessible")
    else:
        await w.lock.acquire()
    feed = SceneFeed(runtime)
    async with feed.active():
        await asyncio.sleep(0.04)
        assert feed.frame() is None and w.reads.empty()
    if reason in {"error", "password"}:
        runtime.check.assert_called_once_with(w.hwnd)
    else:
        runtime.check.assert_not_called()
    runtime.screen.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_pending_capture_fenced_by_rebind_and_shutdown(runtime):
    w = runtime.screen.window
    w.gate.clear()
    feed = SceneFeed(runtime)
    async with feed.active():
        await read(w)
        w._epoch += 1
        w.gate.set()
        await asyncio.sleep(0)
        assert w.latest is not None and feed.frame() is None
        await feed.shutdown()
        await feed.shutdown()
    async with feed.active():
        await asyncio.sleep(0)
        assert feed.frame() is None and w.reads.empty()


@pytest.mark.asyncio
async def test_stop_cancels_in_flight_without_closing_shared_provider(runtime):
    w = runtime.screen.window
    w.gate.clear()
    feed = SceneFeed(runtime)
    async with feed.active():
        await read(w)
    w.gate.set()
    await asyncio.sleep(0)
    assert feed.frame() is None and w.latest is None and not w.closed


@pytest.mark.asyncio
async def test_other_reads_never_replace_validated_frame_silently(runtime):
    w = runtime.screen.window
    feed = SceneFeed(runtime)
    async with feed.active():
        await read(w)
        assert feed.frame() is not None
        runtime.armed = False
        assert feed.frame() is None
        runtime.armed = True
        w.latest = Frame(b"unchecked", 100, "target", 640, 360)
        assert feed.frame() is None
