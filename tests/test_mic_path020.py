"""Microphone-path regressions. All audio callbacks and verification decisions are synthetic."""

import asyncio
import threading
from unittest.mock import Mock

import numpy as np
import pytest

from galfdesk import live
from galfdesk import speaker_gate as sg
from galfdesk import speaker_profile as sp
from galfdesk.media import CHUNK
from galfdesk.runtime import ProtocolFailure

WORD = (126).to_bytes(2, "little", signed=True) * (CHUNK // 2)
MUTE = bytes(CHUNK)


def fake_vad():
    return Mock(is_speech=lambda data, rate: any(data))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "length", [35, 40, 41, 42, 43, 44, 51, 52, 53, 54, 55, 61, 62, 63, 64, 82, 83, 84, 125]
)
async def test_matched_utterance_preserves_each_verified_packet(length):
    windows = []

    def verify(pcm):
        windows.append(len(pcm) // CHUNK)
        return len(pcm) >= sp.MIN_VERIFY_FRAMES * CHUNK

    f = sg.Filter(verify)
    f.vad = fake_vad()
    notes = []
    packets = [(120 + i).to_bytes(2, "little") * (CHUNK // 2) for i in range(length)]
    out = [
        await f.push(x, lambda key, text: notes.append((key, text)))
        for x in (*packets, *([MUTE] * (sg._DELAY + 15)))
    ]
    assert windows and min(windows) >= sp.MIN_VERIFY_FRAMES
    assert out[sg._DELAY : sg._DELAY + length] == packets
    assert not any(map(any, out[: sg._DELAY]))
    assert ("voice_status", sg._PASS) in notes and ("voice_status", sg._SHORT) not in notes


@pytest.mark.asyncio
@pytest.mark.parametrize(("n", "expected"), [(10, sg._SHORT), (54, sg._NO_MATCH)])
async def test_denied_speech_is_visible_and_silent(n, expected):
    check = sg.Filter(lambda _: False)
    check.vad = fake_vad()
    ui = []
    result = [await check.push(p, lambda key, text: ui.append(text)) for p in [WORD] * n + [MUTE] * 85]
    assert not any(map(any, result))
    assert expected in ui and sg._PASS not in ui


@pytest.mark.asyncio
async def test_unmatched_continuous_speech_notified_before_silence():
    check = sg.Filter(lambda _: False)
    check.vad = fake_vad()
    ui = []
    for _ in range(100):
        assert await check.push(WORD, lambda key, text: ui.append(text)) == MUTE
    assert ui.count(sg._NO_MATCH) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("value", "reason"), [(0, sg._NO_INPUT), (32, sg._QUIET)])
async def test_initial_silence_and_low_input_have_separate_feedback(value, reason):
    f = sg.Filter(lambda _: pytest.fail("no verification expected"))
    f.vad = fake_vad()
    ui = []
    for _ in range(160):
        assert (
            await f.push(value.to_bytes(2, "little") * (CHUNK // 2), lambda k, t: ui.append(t)) == MUTE
        )
    assert ui == [reason]


@pytest.mark.asyncio
async def test_local_try_never_stores_or_dispatches(monkeypatch):
    monkeypatch.setattr(sg.webrtcvad, "Vad", lambda _: fake_vad())
    cancel = threading.Event()
    assert "试说通过" in await sg.check_sample(lambda _: True, WORD * 62, cancel)
    assert "未匹配" in await sg.check_sample(lambda _: False, WORD * 62, cancel)
    assert "未收到声音" in await sg.check_sample(lambda _: True, MUTE * 180, cancel)
    assert "太短" in await sg.check_sample(lambda _: True, WORD * 14, cancel)
    cancel.set()
    with pytest.raises(sp.VoiceError):
        await sg.check_sample(lambda _: True, WORD * 80, cancel)


@pytest.mark.asyncio
@pytest.mark.parametrize("match", [True, False])
async def test_full_live_input_with_mock_portaudio_and_no_duplicate_gate(monkeypatch, match):
    notes = []

    class Input:
        def __init__(self, **kw):
            self.cb = kw["callback"]

        def __enter__(self):
            inputs = iter([WORD] * 84 + [MUTE] * 78)

            async def feed():
                for pcm in inputs:
                    self.cb(pcm, CHUNK // 2, None, False)
                    await asyncio.sleep(0.002)

            self.task = asyncio.create_task(feed())
            return self

        def __exit__(self, *a):
            self.task.cancel()

    def verify(pcm):
        assert set(np.frombuffer(pcm, dtype="<i2").tolist()) <= {126, 0}
        return match

    monkeypatch.setattr(live, "NoiseGate", lambda: pytest.fail("duplicate gate"))
    monkeypatch.setattr(live.sd, "RawInputStream", Input)
    monkeypatch.setattr(sp, "enabled", lambda: True)
    monkeypatch.setattr(sp, "Verifier", lambda: Mock(accepts=verify))
    monkeypatch.setattr(sg.webrtcvad, "Vad", lambda _: fake_vad())
    stream = live.microphone(lambda _: None, lambda key, text: notes.append(text))
    out = []
    try:
        async for pcm in stream:
            out.append(pcm)
            if len(out) == 159:
                break
    finally:
        await stream.aclose()
    assert sum(bool(any(pcm)) for pcm in out) == (84 if match else 0)
    assert (sg._PASS if match else sg._NO_MATCH) in notes


@pytest.mark.asyncio
async def test_disabled_verifier_does_not_silently_pass_on_initial_failure(monkeypatch):
    monkeypatch.setattr(sp, "enabled", lambda: True)

    def broken():
        raise sp.VoiceError("验证不可用")

    monkeypatch.setattr(sp, "Verifier", broken)
    monkeypatch.setattr(live.sd, "RawInputStream", lambda **_: pytest.fail("mic should stay closed"))
    with pytest.raises(ProtocolFailure, match="验证不可用"):
        await anext(live.microphone(Mock(), Mock()))
