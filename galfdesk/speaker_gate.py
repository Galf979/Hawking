"""Delay microphone packets locally; replace unverified speech with paced silence.

The service receives no unscored window. Every accepted span must be covered by
a fresh rolling speaker comparison. No speaker or microphone data is logged.
"""

import asyncio
import time
from collections import deque

import numpy as np
import webrtcvad

from . import speaker_profile
from .media import CHUNK, RATE
from .runtime import ProtocolFailure

_EMPTY = bytes(CHUNK)
_WINDOW = 52
# A trailing partial window must still be long enough for the verifier.
# Previously 52 - 20 + 1 = 33 frames caused valid 840 ms words to lose the tail.
_STEP = min(16, _WINDOW - speaker_profile.MIN_VERIFY_FRAMES)
_PAUSE = 11
_DELAY = _WINDOW + 2
_epoch = 0
_CHECKING = "已检测到声音，正在验证"
_SHORT = "声音太短，请说完整一句"
_NO_MATCH = "声纹未通过，未转发"
_PASS = "声纹已通过，正在识别"
_QUIET = "声音过小，请靠近麦克风"
_NO_INPUT = "未收到声音，检查远程麦克风"


def flush():
    """A keyboard correction also discards audio waiting inside the local verification delay."""
    global _epoch
    _epoch += 1


class Filter:
    def __init__(self, verify):
        self.verify = verify
        self.reset()
        self.last_notice = 0.0
        self.previous_status = ""

    def _status(self, notify, message):
        now = time.monotonic()
        if self.previous_status != message or now - self.last_notice > 3.0:
            self.previous_status = message
            self.last_notice = now
            notify("voice_status", message)

    def reset(self):
        self.epoch = _epoch
        self.queue = deque()
        self.segment = []
        self.voiced = 0
        self.trailing = 0
        self.denied = False
        self.passed = False
        self.rejection = None
        self.frames = 0
        self.peak = 0
        self.heard = False
        self.vad = webrtcvad.Vad(2)

    async def _check(self, tail):
        segment = self.segment
        voiced = sum(v for _, v in segment)
        if voiced < 23 or len(segment) < speaker_profile.MIN_VERIFY_FRAMES:
            self.rejection = _SHORT
            return False
        pcm = b"".join(packet[0] for packet, _ in segment)
        if not await asyncio.to_thread(self.verify, pcm):
            self.rejection = _NO_MATCH
            return False
        if _epoch != self.epoch:
            return False
        for packet, _ in segment[: len(segment) if tail else _STEP]:
            packet[1] = True
        return True

    async def push(self, pcm, notify):
        if len(pcm) != CHUNK:
            raise speaker_profile.VoiceError("音频格式异常，语音已暂停。")
        if self.epoch != _epoch:
            self.reset()
        energy = float(np.mean(np.frombuffer(pcm, "<i2").astype(np.float32) ** 2))
        self.frames += 1
        self.peak = max(self.peak, energy)
        # Quiet syllables in a sentence (especially through RDP) are not
        # separate short commands. Only relax the *activity* floor inside
        # an existing segment. No waveform is released without verification.
        floor = 35 if self.segment and not self.denied else 70
        speech = self.vad.is_speech(pcm, RATE) and energy > floor**2
        if self.frames == 150 and not self.heard:
            if self.peak < 8**2:
                self._status(notify, _NO_INPUT)
            elif self.peak < 90**2:
                self._status(notify, _QUIET)
        packet = [pcm, False]
        self.queue.append(packet)
        if speech or self.segment or self.denied:
            self.trailing = 0 if speech else self.trailing + 1
            self.voiced += int(speech)
            if self.voiced == 5 and speech:
                self.heard = True
                self._status(notify, _CHECKING)
            if not self.denied:
                self.segment.append((packet, speech))
                tail = self.trailing >= _PAUSE
                if tail or len(self.segment) >= _WINDOW:
                    # Do not let a partial final window release previous audio twice.
                    if not await self._check(tail):
                        if _epoch != self.epoch:
                            self.reset()
                            return _EMPTY
                        self.denied = True
                        self.segment.clear()
                        if self.voiced >= 5:
                            self._status(notify, self.rejection or _NO_MATCH)
                    else:
                        if not self.passed:
                            self.passed = True
                            self._status(notify, _PASS)
                        del self.segment[:_STEP]
            if self.trailing >= _PAUSE:
                self.segment.clear()
                self.voiced = self.trailing = 0
                self.denied = self.passed = False
                self.rejection = None
        if self.epoch != _epoch:
            self.reset()
        if len(self.queue) <= _DELAY:
            return _EMPTY
        past, accepted = self.queue.popleft()
        return past if accepted else _EMPTY


async def check_sample(verify, data, cancel):
    """Replay the same live filter locally, counting accepted spans, never emitting audio."""
    events = []
    check = Filter(verify)
    sent = 0
    for i in range(0, len(data) + _DELAY * CHUNK, CHUNK):
        if cancel.is_set():
            raise speaker_profile.VoiceError("试说已取消。")
        packet = data[i : i + CHUNK] if i < len(data) else _EMPTY
        out = await check.push(packet, lambda kind, value: events.append(value))
        sent += int(any(out))
    if cancel.is_set():
        raise speaker_profile.VoiceError("试说已取消。")
    if sent and _NO_MATCH not in events and _SHORT not in events:
        return "试说通过。关闭此窗口后点「开启实时语音」再下指令。"
    if sent:
        return "只有部分声音通过，请连续说一句，保持音量和距离稳定。"
    if _NO_MATCH in events:
        return "未匹配已录入的声纹。请用录入时的麦克风，在安静处再试。"
    if _SHORT in events:
        return "声音太短，请连续说两三秒再试。"
    if check.peak < 8**2:
        return "未收到声音，请检查远程麦克风是否已重定向。"
    return "未检测到清晰人声，请靠近麦克风再试。"


def _gain(pcm):
    if pcm == _EMPTY:
        return pcm
    samples = np.frombuffer(pcm, "<i2").astype(np.float32)
    rms = float(np.sqrt(np.mean(samples**2)))
    if 32 < rms < 610:
        samples *= min(4.0, 720 / rms, 29000 / max(1, float(np.max(np.abs(samples)))))
        return samples.astype("<i2").tobytes()
    return pcm


async def filtered(source, notify, *, required=False):
    try:
        guard = None
        if required or speaker_profile.enabled():
            verifier = await asyncio.to_thread(speaker_profile.Verifier)
            guard = Filter(verifier.accepts)
        elif speaker_profile.REQUIRED.exists():
            raise ProtocolFailure("声纹状态已变化，请重新开启。")
        async for pcm in source:
            if guard is None:
                yield pcm
            else:
                try:
                    # Preserve the unmodified samples used for identity comparison.
                    # Gain is applied only to a window which has already passed.
                    yield _gain(await guard.push(pcm, notify))
                except Exception as e:
                    raise ProtocolFailure("声纹验证异常，已停止语音，不会放行未验证的声音。") from e
    except speaker_profile.VoiceError as e:
        raise ProtocolFailure(str(e)) from None
    finally:
        if hasattr(source, "aclose"):
            await source.aclose()
