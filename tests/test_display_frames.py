"""Synthetic display hot-plug, DPI, and in-flight frame tests. No actual window or screen."""

import asyncio
import threading
from contextlib import contextmanager
from types import SimpleNamespace as NS

import cv2
import numpy as np
import pytest

from galfdesk import desktop_screen as ds
from galfdesk import displays, native
from galfdesk import window_vision as vis
from galfdesk.runtime import ProtocolFailure


@pytest.fixture
def env(monkeypatch):
    main = threading.get_ident()
    local = threading.local()
    state = NS(
        rev=1,
        rect=(-160, -30, 400, 200),
        window=(-100, 0, 200, 100),
        readers=[],
        captures=0,
        color=85,
        intercept=None,
    )
    state.io = NS(
        virtual_rect=lambda: state.rect,
        windows=lambda: [],
        window_info=lambda h: {"hwnd": h, "pid": 11, "exe": "sample", "title": "fixture"},
        window_rect=lambda h: state.window,
    )

    @contextmanager
    def physical():
        assert threading.get_ident() != main
        assert not getattr(local, "active", False)
        local.active = True
        try:
            yield
        finally:
            local.active = False

    def sample(w, h, c):
        assert local.active
        state.captures += 1
        data = np.full((h, w, c), state.color, np.uint8)
        if state.intercept:
            state.intercept()
        return data

    class Reader:
        def __init__(self):
            assert local.active and all(r.closed for r in state.readers)
            self.tid = threading.get_ident()
            self.closed = False
            state.readers.append(self)

        def grab(self, bounds):
            assert self.tid == threading.get_ident() and not self.closed
            return sample(bounds["width"], bounds["height"], 4)

        def close(self):
            assert local.active and self.tid == threading.get_ident()
            self.closed = True

    def render(hwnd, pid, rect):
        assert (hwnd, pid) == (7, 11)
        return sample(rect[2], rect[3], 3)

    def tile(hwnd):
        return (*state.window[:2], render(hwnd, 11, state.window))

    monkeypatch.setattr(displays, "revision", lambda: state.rev)
    monkeypatch.setattr(native, "_physical", physical)
    monkeypatch.setattr(vis, "_render", render)
    monkeypatch.setattr(ds, "window_pixels", tile)
    monkeypatch.setattr(ds.mss, "MSS", Reader)
    return state


def camera(env, kind):
    if kind == "window":
        screen = vis.WindowVision(env.io, {7: 11})
        screen.bind(7)
        return screen
    return ds.DesktopScreen(env.io, set(), {7: 11} if kind == "sealed" else None)


def intensity(frame):
    image = cv2.imdecode(np.frombuffer(frame.jpeg, np.uint8), cv2.IMREAD_GRAYSCALE)
    return image[image.shape[0] // 2, image.shape[1] // 2]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["window", "desktop", "sealed"])
async def test_dpi_only_change_expires_cache_even_when_pixels_equal(env, kind):
    screen = camera(env, kind)
    try:
        first = await screen.get()
        assert await screen.get(60) is first
        assert await screen.get(0) is first and screen.samples == 2
        initial = await screen.region((0, 50))
        epoch = screen._epoch
        env.rev += 1
        second = await screen.get(60)
        assert first.jpeg == second.jpeg
        assert second.serial == first.serial + 1 and screen._epoch > epoch
        current = await screen.region((0, 50))
        assert np.array_equal(initial, current) and screen.shifted(initial, current)
        if kind == "desktop":
            assert len(env.readers) == 2 and env.readers[0].closed
        else:
            assert not env.readers
    finally:
        await screen.close()
    assert all(r.closed for r in env.readers)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["window", "desktop"])
async def test_temporary_zero_revision_and_uncached_geometry_change(env, kind):
    screen = camera(env, kind)
    try:
        a = await screen.get()
        env.rev = 0
        b = await screen.get(60)
        env.rect = (-640, -210, 940, 430)
        c = await screen.get(60)
        env.rev = 3
        d = await screen.get(60)
        assert [f.serial for f in (a, b, c, d)] == [1, 2, 3, 4]
        assert screen.rect == (env.window if kind == "window" else env.rect)
        assert (d.width, d.height) == screen.rect[2:]
        if kind == "desktop":
            assert len(env.readers) == 4
    finally:
        await screen.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["window", "desktop", "sealed"])
@pytest.mark.parametrize("fail", [True, False])
async def test_changed_generation_during_grab_cannot_publish_stale_pixels(env, kind, fail):
    screen = camera(env, kind)

    def disconnect():
        env.intercept = None
        env.rev += 1
        env.color = 175
        if fail:
            raise OSError("removed monitor")

    env.intercept = disconnect
    try:
        final = await screen.get()
        assert env.captures == 2 and screen.samples == screen.serial == 1
        assert final is screen.latest and intensity(final) == 175
        if kind == "desktop":
            assert len(env.readers) == 2 and env.readers[0].closed
    finally:
        await screen.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["desktop", "window"])
@pytest.mark.parametrize("fail", [False, True])
async def test_old_regions_rejected_during_change(env, kind, fail):
    screen = camera(env, kind)
    try:
        first = await screen.get()

        def change():
            env.rev += 1
            if fail:
                raise OSError("unplugged")

        env.intercept = change
        with pytest.raises(ProtocolFailure):
            await screen.region((0, 30))
        assert screen.latest is None and screen.serial == 1
        env.intercept = None
        assert (await screen.get(60)).serial > first.serial
    finally:
        await screen.close()


@pytest.mark.asyncio
async def test_crop_epoch_revalidated_on_bind_and_after_read(env):
    screen = camera(env, "window")
    try:
        await screen.get()
        old = screen._epoch
        env.rev += 1
        screen.bind(7)
        assert screen._epoch > old and screen.latest is None
        assert (await screen.crop((0, 20, 8, 6))).shape == (6, 8, 3)
        env.intercept = lambda: setattr(env, "rev", env.rev + 1)
        with pytest.raises(ProtocolFailure):
            await screen.crop((0, 20, 8, 6))
        env.intercept = None
        assert (await screen.get()).serial == 2
    finally:
        await screen.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["desktop", "window"])
async def test_unstable_display_fails_bounded_and_keeps_session_reusable(env, kind):
    screen = camera(env, kind)
    try:
        env.intercept = lambda: setattr(env, "rev", env.rev + 1)
        with pytest.raises(ProtocolFailure):
            await screen.get()
        assert env.captures == 3 and not screen.closed and screen.latest is None
        env.intercept = None
        assert (await screen.get()).serial == 1
    finally:
        await screen.close()


@pytest.mark.asyncio
async def test_close_during_desktop_frame_never_publishes(env):
    screen = camera(env, "desktop")
    entered = threading.Event()
    release = threading.Event()

    def block():
        entered.set()
        release.wait(0.6)

    env.intercept = block
    job = asyncio.create_task(screen.get())
    try:
        assert await asyncio.to_thread(entered.wait, 0.4)
        stop = asyncio.create_task(screen.close())
        await asyncio.sleep(0)
        release.set()
        await stop
        with pytest.raises(ProtocolFailure):
            await job
        assert screen.latest is None and screen.samples == 0
        assert env.readers[0].closed
    finally:
        release.set()
        await screen.close()
