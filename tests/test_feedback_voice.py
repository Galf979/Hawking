"""Speech replies with synthetic PCM. No SAPI or audio device is used by this suite."""

import threading
import time
from unittest.mock import Mock

import pytest

from galfdesk import feedback_voice as fv


@pytest.fixture(autouse=True)
def no_devices(monkeypatch):
    # Unexpected calls are recorded even when the worker catches their error.
    fake_synth = Mock(side_effect=AssertionError("no real synthesis"))
    fake_output = Mock(side_effect=AssertionError("no real audio"))
    monkeypatch.setattr(fv, "synthesize", fake_synth)
    monkeypatch.setattr(fv.sd, "RawOutputStream", fake_output)
    yield
    fake_synth.assert_not_called()
    fake_output.assert_not_called()


def wait_for(predicate):
    deadline = time.monotonic() + 2
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.005)
    assert predicate()


@pytest.mark.parametrize(
    "kind",
    [
        "progress",
        "action",
        "caption",
        "partial",
        "target",
        "connect",
        "notice",
        "ready",
        "heartbeat",
        "retry",
        "pending",
        "live",
        "speech",
        "stopped",
        "unknown",
    ],
)
def test_ignored_events_do_not_start_a_worker(kind):
    r = fv.ReplyVoice()
    assert not r.speaking and not r.error
    assert not r.say("无须播报", kind=kind)
    assert r._thread is None
    r.close()


@pytest.mark.parametrize(
    "text",
    [
        "正在定位网页元素",
        "第 2 步",
        "处理中",
        "执行中",
        "继续聆听",
        "",
        "https://example.com/path?a=b",
        "邮件是 person@example.com",
        "这是 sk-" + "x" * 18,
        "授权口令 ABC",
        "Bearer sample",
        "API key 123",
        "验证码 5678",
        "编号 1234567890",
        r"本机文件 C:\Local\private.txt",
    ],
)
def test_never_read_private_or_progress_text(text):
    assert not fv._reply(text, "done")


@pytest.mark.parametrize("kind", ["done", "answer", "error", "clarify"])
def test_final_text_is_short_and_plain(kind):
    reply = fv._reply(
        "已打开[大会日程](https://example.com/path)。详情 https://example.org/page 。" + "长" * 160,
        kind,
    )
    assert "大会日程" in reply and "example" not in reply
    assert len(reply) <= 96
    assert "<" not in fv._reply("<speak>完成</speak>", kind)


def test_synthesis_is_nonblocking_and_superseded_results_are_discarded(monkeypatch):
    start, allow = threading.Event(), threading.Event()
    rendered = []
    played = []

    def synth(text):
        rendered.append(text)
        if len(rendered) == 1:
            start.set()
            allow.wait(2)
        return text.encode()

    monkeypatch.setattr(fv, "synthesize", synth)
    monkeypatch.setattr(fv, "_play", lambda data, token: played.append(data.decode()))
    r = fv.ReplyVoice()
    try:
        assert r.say("第一条") and start.wait(1) and r.speaking
        assert r.say("第二条")
        assert r.say("第三条")
        allow.set()
        wait_for(lambda: not r.speaking)
        assert rendered == ["第一条", "第三条"] and played == ["第三条"]
        assert r.error == ""
    finally:
        allow.set()
        r.close()
    assert not r._thread.is_alive()


def test_stop_during_background_synthesis_prevents_audio(monkeypatch):
    start, allow = threading.Event(), threading.Event()

    def synth(text):
        start.set()
        allow.wait(2)
        return b"old"

    monkeypatch.setattr(fv, "synthesize", synth)
    played = Mock()
    monkeypatch.setattr(fv, "_play", played)
    r = fv.ReplyVoice()
    try:
        assert r.say("旧结果") and start.wait(1)
        r.stop()
        assert not r.speaking
    finally:
        allow.set()
        r.close()
    played.assert_not_called()
    r.close()
    assert not r.say("已关闭")


def test_active_playback_abort_and_silent_stale_callback(monkeypatch):
    started, aborted = threading.Event(), threading.Event()
    callbacks = []

    class FakeStream:
        def __init__(self, **options):
            callbacks.append(options["callback"])
            assert options["samplerate"] == 16000 and options["blocksize"] == 320

        def __enter__(self):
            started.set()
            return self

        def abort(self):
            aborted.set()

        def __exit__(self, *args):
            pass

    monkeypatch.setattr(fv.sd, "RawOutputStream", FakeStream)
    monkeypatch.setattr(fv, "synthesize", lambda text: b"\x01" * fv.CHUNK * 6)
    r = fv.ReplyVoice()
    try:
        r.say("示例")
        assert started.wait(1) and r.speaking
        r.stop()
        assert not r.speaking and aborted.wait(1)
        frame = bytearray(b"\x22" * fv.CHUNK)
        with pytest.raises(fv.sd.CallbackAbort):
            callbacks[0](frame, fv.BLOCK, None, None)
        assert not any(frame)
    finally:
        r.close()


def test_errors_are_sanitized_and_retry_clears_status(monkeypatch):
    render = Mock(side_effect=[RuntimeError("never show this string"), b"ok", b"ok"])
    output = Mock(side_effect=[RuntimeError("never show this device name"), None])
    monkeypatch.setattr(fv, "synthesize", render)
    monkeypatch.setattr(fv, "_play", output)
    r = fv.ReplyVoice()
    try:
        for message, expected in [("一", "普通话"), ("二", "输出"), ("三", "")]:
            assert r.say(message)
            wait_for(lambda: not r.speaking)
            assert "never" not in r.error
            assert expected in r.error if expected else not r.error
    finally:
        r.close()


def test_pcm_last_frame_is_padded_and_finished(monkeypatch):
    first = bytearray(fv.CHUNK)
    last = bytearray(fv.CHUNK)

    class FakeStream:
        def __init__(self, **options):
            self.callback = options["callback"]
            self.finish = options["finished_callback"]

        def __enter__(self):
            self.callback(first, fv.BLOCK, None, None)
            with pytest.raises(fv.sd.CallbackStop):
                self.callback(last, fv.BLOCK, None, None)
            self.finish()
            return self

        def __exit__(self, *args):
            pass

    monkeypatch.setattr(fv.sd, "RawOutputStream", FakeStream)
    fv._play(b"A" * fv.CHUNK + b"BB", threading.Event())
    assert first == b"A" * fv.CHUNK and last == b"BB" + bytes(fv.CHUNK - 2)
