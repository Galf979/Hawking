"""Generate test phrases and the fixed keyboard cue in memory, without touching speakers."""

import asyncio
from functools import lru_cache

import numpy as np

from .media import CHUNK, SpeechGate


def synthesize(text):
    import pythoncom
    from win32com.client import Dispatch

    pythoncom.CoInitialize()
    try:
        voice = Dispatch("SAPI.SpVoice")
        for v in voice.GetVoices():
            if "804" in v.GetAttribute("Language").lower().split(";"):
                voice.Voice = v
                break
        else:
            raise RuntimeError("需要 Windows 普通话语音")
        voice.Rate = 2
        stream = Dispatch("SAPI.SpMemoryStream")
        fmt = Dispatch("SAPI.SpAudioFormat")
        fmt.Type = 18
        stream.Format = fmt
        voice.AudioOutputStream = stream
        voice.Speak(text)
        if stream.Format.Type != 18:
            raise RuntimeError("SAPI 音频格式有误")
        raw = np.frombuffer(bytes(stream.GetData()), "<i2").astype(np.float32)
        nonzero = np.flatnonzero(np.abs(raw) > 120)
        if len(nonzero) == 0:
            raise RuntimeError("合成语音静音")
        raw = raw[max(0, nonzero[0] - 1600) : nonzero[-1] + 1]
        # Limit peak and normalize RMS to a moderate level.
        gain = min(27000 / max(1, np.max(np.abs(raw))), 1250 / max(1, np.std(raw)))
        pcm = (raw * gain).astype("<i2").tobytes()
        return pcm + bytes((-len(pcm)) % CHUNK) + bytes(40 * CHUNK)
    finally:
        pythoncom.CoUninitialize()


def detect(pcm):
    gate = SpeechGate()
    return [gate.process(pcm[i : i + CHUNK])[0] for i in range(0, len(pcm), CHUNK)]


@lru_cache(maxsize=1)
def _cue():
    # Keep 80 ms of tail padding for the explicit audio commit.
    return synthesize("执行。")[: -36 * CHUNK]


async def keyboard_cue():
    """Trigger inference without speaking the command or recording the room."""
    from .runtime import ProtocolFailure

    try:
        yield await asyncio.to_thread(_cue)
    except Exception as exc:
        raise ProtocolFailure("无法生成键盘触发音，请检查 Windows 普通话语音包") from exc
