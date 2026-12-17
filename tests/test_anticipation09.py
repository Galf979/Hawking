"""Pure asyncio fixtures: no display, UI automation, capture, microphone or transport."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from galfdesk import anticipation as a
from galfdesk.runtime import ProtocolFailure

pytestmark = pytest.mark.asyncio
H = 291
RECT = (-440, 85, 220, 180)


@pytest_asyncio.fixture
async def scene(monkeypatch):
    data = SimpleNamespace(
        version=3,
        usable=True,
        info={"pid": 101, "hwnd": H, "title": "fixture", "exe": "fixture.exe"},
        rect=RECT,
    )
    monkeypatch.setattr(a.displays, "revision", lambda: data.version)
    monkeypatch.setattr(a.displays, "usable", lambda rev: data.usable and data.version == rev)
    io = SimpleNamespace(target=H, window_rect=lambda h: data.rect, window_info=lambda h: data.info)
    v = data.v = SimpleNamespace(
        hwnd=H,
        pid=101,
        rect=RECT,
        closed=False,
        allowed=None,
        lock=asyncio.Lock(),
        _job=None,
        _epoch=8,
        latest=SimpleNamespace(serial=51),
        taken=0.0,
        permitted=Mock(return_value=True),
    )

    async def frame(age):
        assert age == 0
        v.taken = time.perf_counter()
        return v.latest

    v.get = AsyncMock(side_effect=frame)
    data.r = SimpleNamespace(
        io=io,
        armed=True,
        closed=False,
        screen=SimpleNamespace(
            window=v, get=AsyncMock(side_effect=AssertionError("no scene")), desktop=Mock()
        ),
        ui_query=AsyncMock(return_value=[{"role": "button", "tags": [1]}, {"role": "edit"}]),
    )
    data.pre = a.Anticipation(data.r)
    yield data
    await data.pre.shutdown()
    data.r.screen.get.assert_not_called()
    assert not data.r.screen.desktop.mock_calls


async def settle(scene):
    pending = list(scene.pre._tasks)
    if pending:
        await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), 0.5)
    await asyncio.sleep(0)


async def test_one_shot_target_only_reuses_independent_rows(scene):
    pre = scene.pre
    assert pre.start()
    assert not any(pre.warm() for _ in range(30))
    await settle(scene)
    scene.v.get.assert_awaited_once_with(0)
    scene.r.ui_query.assert_awaited_once_with(a.accessibility.controls, H, RECT, 48)
    rows = await pre.controls(H, RECT, 1)
    assert len(rows) == 1
    rows[0]["tags"].append(2)
    assert (await pre.controls(H, RECT))[0]["tags"] == [1]
    assert scene.r.ui_query.await_count == 1
    await pre.controls(H, RECT, 128)
    assert scene.r.ui_query.await_count == 2


@pytest.mark.parametrize(
    "reject", ["unarmed", "unbound", "denied", "pid", "moved", "dpi", "closed", "sensitive", "terminal"]
)
async def test_unauthorized_or_unstable_targets_never_capture(scene, reject):
    if reject == "unarmed":
        scene.r.armed = False
    elif reject == "unbound":
        scene.r.io.target = 0
    elif reject == "denied":
        scene.v.permitted.return_value = False
    elif reject == "pid":
        scene.info["pid"] = 999
    elif reject == "moved":
        scene.rect = (30, 20, 10, 10)
    elif reject == "dpi":
        scene.usable = False
    elif reject == "closed":
        scene.v.closed = True
    elif reject == "sensitive":
        scene.info["title"] = "Windows Security"
    elif reject == "terminal":
        scene.info["exe"] = "powershell.exe"
    assert not scene.pre.warm()
    with pytest.raises(ProtocolFailure):
        await scene.pre.controls(H, RECT)
    scene.v.get.assert_not_called()
    scene.r.ui_query.assert_not_called()


@pytest.mark.parametrize("change", ["frame", "dpi", "binding", "title", "timestamp", "action"])
async def test_never_reuse_stale_result(scene, change):
    scene.r.ui_query.side_effect = [[{"name": "old"}], [{"name": "fresh"}]]
    assert scene.pre.warm()
    await settle(scene)
    if change == "frame":
        scene.v.latest = SimpleNamespace(serial=52)
    elif change == "dpi":
        scene.version += 1
    elif change == "binding":
        scene.v._epoch += 1
    elif change == "title":
        scene.info["title"] = "new"
    elif change == "timestamp":
        scene.v.taken -= 1.0
    elif change == "action":
        prior = vars(scene.v).copy()
        scene.pre.invalidate()
        assert vars(scene.v) == prior
    assert await scene.pre.controls(H, RECT) == [{"name": "fresh"}]
    assert scene.v.get.await_count == 1


async def test_stale_capture_is_not_eligible_even_when_serial_is_identical(scene):
    scene.v.get.side_effect = None
    scene.v.get.return_value = scene.v.latest
    scene.v.taken = time.perf_counter() - 1
    assert scene.pre.warm()
    await settle(scene)
    scene.r.ui_query.assert_not_called()
    await scene.pre.controls(H, RECT)
    assert scene.r.ui_query.await_count == 1


async def test_slow_capture_does_not_block_interactive_query(scene):
    started = asyncio.Event()

    async def capture(age):
        started.set()
        await asyncio.Event().wait()

    scene.v.get.side_effect = capture
    assert scene.pre.warm()
    await asyncio.wait_for(started.wait(), 0.5)
    result = await asyncio.wait_for(scene.pre.controls(H, RECT), 0.14)
    assert result and scene.r.ui_query.await_count == 1
    await settle(scene)


async def test_concurrent_consumers_share_uia_and_caller_cancellation(scene):
    started = asyncio.Event()
    release = asyncio.Event()

    async def query(*args):
        started.set()
        await release.wait()
        return [{"id": 51}]

    scene.r.ui_query.side_effect = query
    assert scene.pre.warm()
    await asyncio.wait_for(started.wait(), 0.5)
    first = asyncio.create_task(scene.pre.controls(H, RECT))
    second = asyncio.create_task(scene.pre.controls(H, RECT))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    assert await second == [{"id": 51}]
    assert scene.r.ui_query.await_count == 1


async def test_invalidation_between_request_and_late_reply(scene):
    started = asyncio.Event()

    async def stale(*_):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return [{"id": "old"}]

    scene.r.ui_query.side_effect = stale
    assert scene.pre.start()
    await asyncio.wait_for(started.wait(), 0.5)
    reader = asyncio.create_task(scene.pre.controls(H, RECT))
    await asyncio.sleep(0)
    scene.pre.invalidate()
    await settle(scene)
    with pytest.raises(ProtocolFailure):
        await reader
    scene.r.ui_query.side_effect = None
    assert (await scene.pre.controls(H, RECT))[0]["role"] == "button"


async def test_shutdown_cancels_not_restarts(scene):
    started = asyncio.Event()

    async def slow(*_):
        started.set()
        await asyncio.Event().wait()

    scene.r.ui_query.side_effect = slow
    assert scene.pre.warm()
    await asyncio.wait_for(started.wait(), 0.5)
    await asyncio.wait_for(scene.pre.shutdown(), 0.2)
    assert not scene.pre.warm() and not scene.pre._tasks
    assert not scene.v.closed


async def test_expiry_does_not_install_idle_poll_or_extend_on_unchanged_render(scene):
    scene.pre._age = 0.04
    scene.pre._interval = 0
    assert scene.pre.warm()
    await settle(scene)
    assert scene.pre._cached is not None
    scene.v.taken = time.perf_counter()
    await asyncio.sleep(0.075)
    assert scene.pre._cached is None and not scene.pre._tasks
    assert scene.v.get.await_count == 1 and scene.r.ui_query.await_count == 1
