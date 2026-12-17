"""Audio-free regression tests for terminal quota fallback and interruption."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import live, local_voice
from galfdesk.fast import match_command
from galfdesk.media import CHUNK
from galfdesk.seed import QuotaExceeded


def runtime():
    return SimpleNamespace(
        armed=True,
        enhance=False,
        generation=1,
        direct=lambda s: match_command(s, True),
        start=Mock(),
        stop=Mock(),
        question=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["qpm", "tpm", "concurrency", "unknown"])
async def test_no_auto_fallback_on_unrelated_quota(monkeypatch, scope):
    async def mic(*args):
        await asyncio.Event().wait()
        yield b""

    monkeypatch.setattr(live, "microphone", mic)
    channel = live.Duplex(runtime(), "", Mock())
    channel.on_exhausted = AsyncMock()
    channel._run = AsyncMock(side_effect=QuotaExceeded(scope))
    with pytest.raises(QuotaExceeded):
        await channel.run()
    channel._run.assert_awaited_once()
    channel.on_exhausted.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("after_upload", [True, False])
async def test_one_microphone_no_audio_replay(monkeypatch, after_upload):
    captures = []
    primed = asyncio.Event()
    fresh = asyncio.Event()
    closed = asyncio.Event()
    received = []

    async def mic(*args):
        captures.append(True)
        try:
            yield b"first"
            yield b"old"
            primed.set()
            await fresh.wait()
            yield b"fresh"
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(live, "microphone", mic)
    channel = live.Duplex(runtime(), "", Mock())

    async def session(stream):
        await primed.wait()
        if after_upload:
            assert await anext(stream) == b"first"
        raise QuotaExceeded("duration_lifetime")

    async def local(error, stream):
        assert error.scope == "duration_lifetime"
        fresh.set()
        async for data in stream:
            received.append(data)
            if data == b"fresh":
                return

    channel._run = session
    channel.on_exhausted = local
    async with asyncio.timeout(2):
        await channel.run()
    assert received == ([b"fresh"] if after_upload else [b"first", b"old", b"fresh"])
    assert captures == [True] and closed.is_set()


@pytest.mark.asyncio
async def test_cancellation_releases_both_listeners(monkeypatch):
    closed = []
    local_ready = asyncio.Event()

    async def mic(*args):
        try:
            while True:
                await asyncio.sleep(0.001)
                yield bytes(CHUNK)
        finally:
            closed.append("pump")

    async def local(error, stream):
        try:
            local_ready.set()
            async for _ in stream:
                pass
        finally:
            closed.append("recognizer")

    monkeypatch.setattr(live, "microphone", mic)
    channel = live.Duplex(runtime(), "", Mock())
    channel._run = AsyncMock(side_effect=QuotaExceeded("duration_lifetime"))
    channel.on_exhausted = local
    async with asyncio.timeout(2):
        task = asyncio.create_task(channel.run())
        await local_ready.wait()
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert sorted(closed) == ["pump", "recognizer"]


def test_transcript_and_stop_and_dedup():
    rt = runtime()
    channel = local_voice.LocalVoice(rt, Mock(), Mock())
    channel.running = True
    text = local_voice.transcript("把 谷歌 浏览器 窗口 最大 化")
    assert text == "把谷歌浏览器窗口最大化"
    channel.dispatch(text, 0.93)
    channel.dispatch(text, 0.93)
    rt.start.assert_called_once()
    assert rt.start.call_args.args[1].intent.argument == "maximize"
    channel.dispatch("停止", 0.2)
    rt.stop.assert_called_once_with(False)
    channel.dispatch("打开浏览器", 0.2)
    channel.dispatch("我们上次讨论了打开浏览器的事情", 0.96)
    rt.start.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalidate", [True, False])
async def test_partials_not_actions_and_keyboard_fences_voice(monkeypatch, invalidate):
    rt = runtime()
    notify = Mock()
    keyboard = Mock()
    voice = local_voice.LocalVoice(rt, notify, Mock(), keyboard)

    class Fake:
        def read(self, buf, final):
            return final, "打开浏览器", 0.9

    monkeypatch.setattr(local_voice, "Decoder", Fake)

    async def stream():
        for _ in range(4):
            yield b"x" * CHUNK
        rt.start.assert_not_called()
        if invalidate:
            voice.invalidate()
        for _ in range(16):
            yield bytes(CHUNK)

    await voice.run(stream())
    assert rt.start.call_count == (0 if invalidate else 1)
    assert keyboard.call_count == int(invalidate)
    assert not voice.running
    notify.assert_any_call("partial", "打开浏览器")
