"""A microphone that delivers exact digital silence is named to the user."""

import asyncio
import time

import numpy as np
import pytest

from galfdesk import live
from galfdesk.media import CHUNK

UU = "麦克风阵列 (UU远程虚拟音频设备)"


def fake_input(block):
    class Input:
        def __init__(self, **kw):
            self.cb = kw["callback"]

        def __enter__(self):
            async def feed():
                while True:
                    self.cb(block, CHUNK // 2, None, False)
                    await asyncio.sleep(0.002)

            self.task = asyncio.create_task(feed())
            return self

        def __exit__(self, *a):
            self.task.cancel()

    return Input


async def silent_notes(monkeypatch, block, seconds=0.4):
    # Real time, not a packet count: asyncio.sleep(0.002) returns at once on Windows (its
    # clock resolution is about 15 ms), so packets arrive far faster than 20 ms apart.
    notes = []
    monkeypatch.setattr(live, "_SILENT_SECONDS", 0.05)
    monkeypatch.setattr(live.sd, "RawInputStream", fake_input(block))
    monkeypatch.setattr(live.sd, "query_devices", lambda kind=None: {"name": UU})
    stream = live._raw_microphone(lambda _: None, lambda kind, text: notes.append((kind, text)))
    start = time.perf_counter()
    try:
        while time.perf_counter() - start < seconds:
            await anext(stream)
    finally:
        await stream.aclose()
    return [n for n in notes if n[0] == "mic_silent"]


@pytest.mark.asyncio
async def test_exact_silence_names_the_input_device_once(monkeypatch):
    # A remote-desktop tool's virtual microphone had become the default input: every word
    # went unheard and nothing said why.
    assert await silent_notes(monkeypatch, bytes(CHUNK)) == [("mic_silent", UU)]


@pytest.mark.asyncio
async def test_a_quiet_room_is_not_silence(monkeypatch):
    noise = np.random.default_rng(1).integers(-6, 7, CHUNK // 2).astype("<i2").tobytes()
    assert await silent_notes(monkeypatch, noise) == []
