"""Capture and filter locally. Neither desktop pixels nor audio are persisted."""

import asyncio
import ctypes
import sys
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import Event

import cv2
import mss
import numpy as np
import sounddevice as sd
import webrtcvad
from PySide6.QtCore import QPoint
from PySide6.QtGui import QImage

RATE = 16000
BLOCK = 320  # 20 ms, signed little-endian mono
CHUNK = BLOCK * 2


def desktop_rect(area):
    """Qt uses logical pixels. MSS on Windows uses physical virtual desktop pixels."""
    win = area.window()
    ratio = area.devicePixelRatioF()
    origin = area.mapTo(win, QPoint(0, 0))
    if sys.platform == "win32":
        from ctypes import wintypes

        point = wintypes.POINT(0, 0)
        if not ctypes.windll.user32.ClientToScreen(
            wintypes.HWND(int(win.winId())), ctypes.byref(point)
        ):
            return None
        left = point.x + round(origin.x() * ratio)
        top = point.y + round(origin.y() * ratio)
    else:
        point = area.mapToGlobal(QPoint())
        left, top = round(point.x() * ratio), round(point.y() * ratio)
    return dict(
        left=left, top=top, width=round(area.width() * ratio), height=round(area.height() * ratio)
    )


def owned_pixels(area):
    img = area.grab().toImage().convertToFormat(QImage.Format.Format_RGBA8888)
    data = np.frombuffer(img.constBits(), dtype=np.uint8).reshape(img.height(), img.bytesPerLine())
    return cv2.cvtColor(
        data[:, : img.width() * 4].reshape(img.height(), img.width(), 4), cv2.COLOR_RGBA2BGR
    )


@dataclass(frozen=True)
class Frame:
    jpeg: bytes
    serial: int
    source: str
    width: int
    height: int


def encode(pixels):
    h, w = pixels.shape[:2]
    scale = min(1.0, 960 / w, 720 / h)
    if scale < 1:
        pixels = cv2.resize(pixels, (round(w * scale), round(h * scale)), interpolation=cv2.INTER_AREA)
    for quality in (77, 68, 60, 40):
        ok, buffer = cv2.imencode(".jpg", pixels, [cv2.IMWRITE_JPEG_QUALITY, quality])
        if ok and buffer.nbytes < 110_000:
            return buffer.tobytes(), pixels.shape[1], pixels.shape[0]
    raise ValueError("图像过大，拒绝发送")


class Screen:
    """Sample 4 Hz locally. Only pixels identical to the owned surface may leave the host."""

    def __init__(self, area):
        self.area = area
        self.reader = None
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="desktop")
        self.lock = asyncio.Lock()
        self.taken = 0.0
        self.previous = self.latest = None
        self.samples = self.changes = self.grabs = self.matches = 0

    def close(self):
        self.worker.submit(self.release).result()
        self.worker.shutdown()

    def release(self):
        if self.reader is not None:
            self.reader.close()
            self.reader = None

    async def get(self, max_age=0.18):
        async with self.lock:
            if self.latest and time.perf_counter() - self.taken < max_age:
                return self.latest
            area = self.area
            if area.window().isMinimized() or not area.isVisible():
                raise ValueError("测试窗口不可见，已暂停采集")
            pixels = owned_pixels(area)
            rect = desktop_rect(area)
            frame = await asyncio.get_running_loop().run_in_executor(
                self.worker, self.process, pixels, rect
            )
            self.taken = time.perf_counter()
            return frame

    def process(self, pixels, rect):
        source = "窗口渲染"
        try:
            if self.reader is None:
                self.reader = mss.MSS()
            if rect:
                desktop = np.asarray(self.reader.grab(rect))[:, :, :3]
                self.grabs += 1
                # Any occlusion, different color profile, open dialog, or move: drop MSS data.
                if np.array_equal(desktop, pixels):
                    pixels = desktop
                    self.matches += 1
                    source = "MSS"
        except (OSError, mss.exception.ScreenShotError):
            self.release()
        self.samples += 1
        thumb = cv2.resize(
            cv2.cvtColor(pixels, cv2.COLOR_BGR2GRAY), (192, 128), interpolation=cv2.INTER_AREA
        )
        if self.previous is not None:
            diff = cv2.absdiff(thumb, self.previous)
            if np.count_nonzero(diff > 12) < 12:
                return self.latest
        self.previous = thumb
        jpg, w, h = encode(pixels)
        self.changes += 1
        self.latest = Frame(jpg, self.changes, source, w, h)
        return self.latest

    async def monitor(self, callback):
        while True:
            if self.area.isVisible() and not self.area.window().isMinimized():
                frame = await self.get()
                callback(frame, self.samples, self.changes)
            await asyncio.sleep(0.25)


class SpeechGate:
    """Run on 20 ms frames before network IO. Pre-roll avoids clipping the first syllable."""

    def __init__(self):
        self.vad = webrtcvad.Vad(2)
        self.pre = deque(maxlen=9)
        self.recent = deque(maxlen=4)
        self.active = False
        self.silence = self.duration = 0

    def process(self, pcm):
        if len(pcm) != CHUNK:
            raise ValueError("麦克风帧长度错误")
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
        level = int(np.sqrt(np.mean(samples * samples)))
        voice = self.vad.is_speech(pcm, RATE) and level >= 100
        if not self.active:
            self.pre.append(pcm)
            self.recent.append(voice)
            if sum(self.recent) < 3:
                return "idle", b"", level
            self.active = True
            self.duration = self.silence = 0
            self.recent.clear()
            audio = b"".join(self.pre)
            self.pre.clear()
            return "start", audio, level
        self.duration += 1
        self.silence = 0 if voice else self.silence + 1
        if self.duration >= 1500:
            raise ValueError("单段发言超过 30 秒，已停止")
        if self.silence >= 23:
            self.active = False
            return "end", pcm, level
        return "audio", pcm, level


class Utterance:
    """A single bounded, async PCM stream, consumed in 20 ms chunks after pre-roll."""

    def __init__(self):
        self.packets = asyncio.Queue(maxsize=1550)
        self.recording = True
        self.buffer = bytearray()

    def add(self, data, final=False):
        self.buffer.extend(data)
        if len(self.buffer) >= CHUNK or final:
            self.packets.put_nowait(bytes(self.buffer))
            self.buffer.clear()
        if final:
            self.recording = False
            self.packets.put_nowait(None)

    async def __aiter__(self):
        while (packet := await self.packets.get()) is not None:
            yield packet


async def prerecorded(pcm, pace=False):
    for i in range(0, len(pcm), 5 * CHUNK):
        packet = pcm[i : i + 5 * CHUNK]
        yield packet
        if pace:
            await asyncio.sleep(len(packet) / (RATE * 2))


async def listen(runtime, meter):
    """The audio thread fences saves even if Qt is still rendering or awaiting a socket."""
    loop = asyncio.get_running_loop()
    events = asyncio.Queue(maxsize=100)
    gate = SpeechGate()
    broken = Event()
    last_meter = 0.0

    def enqueue(kind, audio, level, stamp=0):
        if events.full():
            broken.set()
            runtime.fence.set()
            return
        events.put_nowait((kind, audio, level, stamp))

    def callback(indata, frames, timing, status):
        try:
            if status or frames != BLOCK:
                raise ValueError("麦克风丢帧")
            stamp = time.perf_counter_ns()
            kind, data, level = gate.process(bytes(indata))
            if kind == "start" and stamp > runtime.cutoff:
                runtime.fence.set()
            loop.call_soon_threadsafe(enqueue, kind, data, level, stamp)
        except Exception:
            broken.set()
            runtime.fence.set()
            loop.call_soon_threadsafe(enqueue, "error", b"", 0)
            raise sd.CallbackAbort from None

    stream = sd.RawInputStream(
        samplerate=RATE, channels=1, dtype="int16", blocksize=BLOCK, callback=callback, latency="low"
    )
    current = None
    try:
        stream.start()
        while True:
            kind, data, level, stamp = await asyncio.wait_for(events.get(), timeout=2)
            if broken.is_set() or kind == "error":
                raise RuntimeError("音频中断、积压或发言过长，请重新开启语音")
            now = time.monotonic()
            if now - last_meter > 0.09:
                meter(level)
                last_meter = now
            if kind == "start":
                if stamp <= runtime.cutoff:
                    current = None
                    continue
                current = Utterance()
                runtime.start(current)
            if current and data and runtime.turn and runtime.turn.stream is current:
                current.add(data, final=kind == "end")
                if kind == "end":
                    current = None
    finally:
        stream.abort()
        stream.close()
        meter(0)
