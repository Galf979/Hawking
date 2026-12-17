"""Synthetic audio only. Never use a real key, stored voice or microphone."""

import json
import threading
from unittest.mock import Mock

import numpy as np
import pytest

from galfdesk import desktop, live, model_route
from galfdesk import speaker_gate as gate
from galfdesk import speaker_profile as profile
from galfdesk.media import CHUNK
from galfdesk.runtime import ProtocolFailure


@pytest.fixture
def private_store(tmp_path, monkeypatch):
    monkeypatch.setattr(profile, "REQUIRED", tmp_path / "require")
    monkeypatch.setattr(profile, "TEMPLATE", tmp_path / "voice.dpapi")


def test_opt_in_is_fail_closed_until_deliberately_disabled(private_store):
    assert not profile.enabled()
    profile.require_enrollment()
    assert profile.enabled() and not profile.ready()
    with pytest.raises(profile.VoiceError):
        profile.Verifier()
    profile.TEMPLATE.write_bytes(b"corrupt")
    assert profile.enabled() and not profile.ready()
    profile.clear()
    assert profile.enabled() and not profile.ready()
    profile.set_enabled(False)
    assert not profile.enabled()


def test_cancelled_recording_never_touches_device_or_template(private_store, monkeypatch):
    cancel = threading.Event()
    cancel.set()
    monkeypatch.setattr("sounddevice.RawInputStream", lambda **kw: pytest.fail("opened mic"))
    with pytest.raises(profile.VoiceError):
        profile.record_sample(cancel)
    assert not profile.registered()


def test_dpapi_and_cancellation(private_store, monkeypatch):
    vector = np.zeros(192, dtype=np.float32)
    vector[2] = 1
    monkeypatch.setattr(profile, "_get_engine", lambda: object())
    monkeypatch.setattr(profile, "_trim", lambda x: x)
    monkeypatch.setattr(profile, "embedding", lambda engine, pcm: vector)
    data = [b"a" * 128, b"b" * 128, b"c" * 128]
    profile.enroll(data, threading.Event())
    assert profile.registered() and profile.enabled()
    sealed = profile.TEMPLATE.read_bytes()
    assert vector.tobytes() not in sealed and not any(p in sealed for p in data)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(profile.VoiceError):
        profile.enroll(data, cancel)
    assert profile.TEMPLATE.read_bytes() == sealed
    profile.clear()
    assert not profile.registered() and profile.enabled()


@pytest.mark.asyncio
async def test_disabled_passthrough_and_no_untrusted_audio_when_pending(private_store):
    async def source():
        yield b"a" * CHUNK

    assert [v async for v in gate.filtered(source(), Mock())] == [b"a" * CHUNK]
    profile.require_enrollment()
    with pytest.raises(ProtocolFailure):
        _ = [v async for v in gate.filtered(source(), Mock())]


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [True, False])
async def test_only_verified_samples_are_released_with_bounded_delay(accepted):
    f = gate.Filter(lambda _: accepted)
    f.vad = Mock(is_speech=lambda data, rate: any(data))
    samples = [b"\x72\x01" * (CHUNK // 2)] * 88
    stream = samples + [bytes(CHUNK)] * 100
    actual = [await f.push(p, Mock()) for p in stream]
    assert actual[: gate._DELAY] == [bytes(CHUNK)] * gate._DELAY
    if accepted:
        assert actual[gate._DELAY : gate._DELAY + len(samples)] == samples
    else:
        assert not any(map(any, actual))


@pytest.mark.asyncio
async def test_invalidation_during_scoring_discards_queued_sound():
    def verify(data):
        gate.flush()
        return True

    f = gate.Filter(verify)
    f.vad = Mock(is_speech=lambda data, rate: any(data))
    all_data = [b"\x10\x11" * (CHUNK // 2)] * 52 + [bytes(CHUNK)] * 90
    assert not any(map(any, [await f.push(p, Mock()) for p in all_data]))


@pytest.mark.parametrize("text", ["143,387</point>", "143 387</point>", "143，387", "143, 387"])
def test_only_one_complete_point(text):
    c = live.realtime_call(dict(call_id="x", name="click_point", arguments=json.dumps({"point": text})))
    assert desktop.parse(c) == dict(x=143, y=387, button="left")


@pytest.mark.parametrize(
    "text", ["-2,30", "5,6,7", "35,5</point>junk", "1001,2", "12.4,9", "10</point>", "1 2,delete"]
)
def test_never_guess_invalid_coordinates(text):
    c = live.realtime_call(dict(call_id="x", name="click_point", arguments=json.dumps({"point": text})))
    with pytest.raises(ValueError):
        desktop.parse(c)


def test_realtime_delegation_is_scoped():
    with model_route.use_profile("realtime"):
        assert model_route.selected() == model_route.MODELS["deepseek"]
        assert model_route.current() == "realtime"
    assert model_route.current() == "legacy"


def test_quantity_review_checks_complete_values_and_units():
    from galfdesk.control import numeric_conflict

    samples = ["在借 18 本 可借 43 本"]
    assert numeric_conflict("还可以借3本", samples)
    assert not numeric_conflict("还可以借43本", samples)
    assert not numeric_conflict("另外还有 3 件", samples)


@pytest.mark.asyncio
async def test_click_failure_is_not_an_action_result():
    from types import SimpleNamespace as NS

    from galfdesk.virtual import VirtualTurn

    t = NS(
        text="打开后阅读",
        runtime=NS(planner_profile="realtime", model_led=True),
        presentation_pending=False,
        trail=[("click_control", True), ("click_point", False)],
        control=NS(frame_scope="window", has_proof=True, last_effect="click_control", restrict=False),
        target={"hwnd": 123, "pid": 22},
        speech_revision=2,
        pending_change=None,
        uncertain=set(),
    )
    with pytest.raises(ValueError):
        VirtualTurn.validate_finish(t)
    t.read_only_hit = (1, 123, 22, 2)
    VirtualTurn.validate_finish(t)
    t.speech_revision = 3
    with pytest.raises(ValueError):
        VirtualTurn.validate_finish(t)
    t.speech_revision = 2
    t.trail.append(("write_text", False))
    with pytest.raises(ValueError):
        VirtualTurn.validate_finish(t)
