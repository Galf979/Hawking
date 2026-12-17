"""24 kHz PCM output. ASR has no side effects on playback."""

import base64
import threading
from enum import Enum

import sounddevice as sd


class State(Enum):
    LISTENING = 0
    SPEAKING = 1


class Player:
    def __init__(self, audible=False):
        self.state = State.LISTENING
        self.audible = audible
        self.buffer = bytearray()
        self.lock = threading.Lock()
        self.stream = None
        self.response_id = ""

    def open(self):
        if self.audible:
            self.stream = sd.RawOutputStream(
                samplerate=24000,
                channels=1,
                dtype="int16",
                blocksize=480,
                latency="low",
                callback=self._play,
            )
            self.stream.start()

    def _play(self, outdata, frames, timing, status):
        n = frames * 2
        with self.lock:
            audio = self.buffer[:n]
            del self.buffer[:n]
        outdata[:] = bytes(audio).ljust(n, b"\0")

    def handle(self, event):
        t = event.get("type")
        rid = event.get("response_id") or (event.get("response") or {}).get("id", "")
        if t == "response.created":
            self.state = State.SPEAKING
            self.response_id = rid
        elif rid and self.response_id and rid != self.response_id:
            return
        elif t == "response.canceled":
            self.reset()
        elif t == "response.done":
            self.state = State.LISTENING
        elif t == "response.output_audio.delta" and self.audible and self.state == State.SPEAKING:
            data = base64.b64decode(event["delta"], validate=True)
            if len(data) % 2:
                raise ValueError("PCM 音频长度无效")
            with self.lock:
                if len(self.buffer) + len(data) > 48000 * 30:
                    raise ValueError("播放积压超限")
                self.buffer.extend(data)

    def reset(self):
        self.state = State.LISTENING
        self.response_id = ""
        with self.lock:
            self.buffer.clear()

    def close(self):
        self.reset()
        if self.stream is not None:
            self.stream.abort()
            self.stream.close()
            self.stream = None
