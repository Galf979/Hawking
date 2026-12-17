"""Passive, leased access to the latest authorized WindowVision frame."""

import asyncio
import os
import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from . import accessibility, displays
from .contract import contains_key
from .desktop_screen import SHELL, protected

_INTERVAL = 0.5
_PRIVATE = re.compile(
    r"密码|口令|登录|登入|验证码|身份验证|私钥|密钥|付款|支付|"
    r"\b(?:password|passcode|passkey|sign[ -]?in|log[ -]?in|private key|security code)\b",
    re.I,
)


@dataclass(frozen=True, slots=True)
class SceneFrame:
    """All times are perf_counter seconds. The JPEG belongs to WindowVision."""

    jpeg: bytes = field(repr=False)
    serial: int
    width: int
    height: int
    hwnd: int
    pid: int
    captured_at: float
    changed_at: float


@dataclass(frozen=True, slots=True)
class _Stamp:
    binding: tuple
    serial: int
    captured_at: float
    changed_at: float


class SceneFeed:
    """One event-loop producer shared by local dictation and planning leases.

    The shared capture provider owns all pixels. This feed keeps only metadata
    and never closes that provider, flushes evidence or triggers a model call.
    """

    def __init__(self, runtime):
        self._r = runtime
        self._window = runtime.screen.window
        self._users = 0
        self._task = None
        self._closed = False
        self._stamp = None
        self._next = 0.0
        self._readers = 0
        self._sampling = None
        self._published = asyncio.Event()

    @asynccontextmanager
    async def active(self):
        if self._closed:
            yield self
            return
        self._users += 1
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="bound-window-feed")
        try:
            yield self
        finally:
            self._users -= 1
            if not self._users:
                await self._stop()

    async def _stop(self):
        task, self._task = self._task, None
        self._stamp = None
        self._published.set()
        self._published = asyncio.Event()
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def shutdown(self):
        self._closed = True
        await self._stop()

    @asynccontextmanager
    async def evidence_read(self):
        """Give a decision priority over speculative UIA work on this same window."""
        self._readers += 1
        try:
            pending = self._sampling
            if pending and pending[0] == self._binding():
                # Let an already running check finish. Its exact sample may
                # satisfy this request without another UIA traversal.
                await pending[1].wait()
            yield
        finally:
            self._readers -= 1

    def note_screened(self, image):
        """Only a running producer may adopt a matching, already screened capture."""
        if self._task is None or self._task.done():
            return
        key = self._binding()
        if key and image is self._window.latest:
            self._record(key, image)
            self._next = max(self._next, self._window.taken + _INTERVAL)

    def _binding(self):
        """Pure loop-owned state, including rebinding to the same HWND."""
        r, w = self._r, self._window
        revision = displays.revision()
        if (
            not self._users
            or self._closed
            or not r.armed
            or r.closed
            or r.screen.closed
            or r.screen.window is not w
            or w.closed
            or not w.hwnd
            or r.io.target != w.hwnd
            or not w.pid
            or w.pid == os.getpid()
            or w.hwnd in w.excluded
            or (w.allowed is not None and w.allowed.get(w.hwnd) != w.pid)
            or not displays.usable(revision)
        ):
            return None
        return w.hwnd, w.pid, w._epoch, revision

    def frame(self) -> SceneFrame | None:
        """Read without any I/O. Never substitute a newer, unscreened frame."""
        stamp = self._stamp
        image = self._window.latest
        if (
            stamp is None
            or stamp.binding != self._binding()
            or image is None
            or stamp.serial != image.serial
            or time.perf_counter() - stamp.captured_at > 1.25
        ):
            return None
        return SceneFrame(
            image.jpeg,
            image.serial,
            image.width,
            image.height,
            *stamp.binding[:2],
            stamp.captured_at,
            stamp.changed_at,
        )

    def _identity(self, key):
        hwnd, pid = key[:2]
        win = self._r.io.window_info(hwnd)
        title = win.get("title", "")
        exe = win.get("exe")
        if (
            win.get("hwnd") != hwnd
            or win.get("pid") != pid
            or not exe
            or protected(win)
            or contains_key(title)
            or _PRIVATE.search(title)
            or (self._window.allowed is None and SHELL.fullmatch(exe))
        ):
            return None
        # Only compare across this read. No title is retained in the stamp.
        return hash((exe, title))

    def _busy(self):
        work = getattr(self._window, "_job", None)
        hints = getattr(self._r, "anticipation", None)
        return (
            self._window.lock.locked()
            or (work is not None and not work.done())
            or getattr(hints, "_job", None) is not None
        )

    async def _sample(self, key):
        w = self._window
        identity = self._identity(key)
        # Only UIA metadata for this HWND. Never use the action/inspector queue.
        if identity is None or await asyncio.to_thread(accessibility.private_scene, key[0]):
            self._stamp = None
            return
        if key != self._binding() or identity != self._identity(key):
            self._stamp = None
            return
        if self._busy():
            return
        self._next = time.perf_counter() + _INTERVAL
        image = await w.get(max_age=0.16 if getattr(self._r, "busy", False) else 0.4)
        if (
            key != self._binding()
            or identity != self._identity(key)
            or image is None
            or image is not w.latest
        ):
            self._stamp = None
            return
        self._record(key, image)

    def _record(self, key, image):
        w = self._window
        old = self._stamp
        unchanged = old and old.binding == key and old.serial == image.serial
        self._stamp = _Stamp(key, image.serial, w.taken, old.changed_at if unchanged else w.taken)
        self._published.set()
        self._published = asyncio.Event()

    async def wait_newer(self, since):
        """Subscribe only to the current binding, without starting another capture."""
        key = self._binding()
        while key and self._users and not self._closed and key == self._binding():
            event = self._published
            current = self.frame()
            if current and current.captured_at >= since:
                return current
            await event.wait()
        return None

    async def _run(self):
        while self._task is asyncio.current_task():
            try:
                key = self._binding()
                if not key or (self._stamp and self._stamp.binding != key):
                    self._stamp = None
                now = time.perf_counter()
                if key and not self._readers and now >= self._next and not self._busy():
                    self._next = now + _INTERVAL
                    finished = asyncio.Event()
                    self._sampling = (key, finished)
                    try:
                        await self._sample(key)
                        if getattr(self._r, "busy", False) and self._stamp:
                            if time.perf_counter() - self._stamp.changed_at < 0.8:
                                self._next = min(self._next, now + 0.25)
                    finally:
                        self._sampling = None
                        finished.set()
            except Exception:
                # UIA denial, disappearing window or renderer failure: no fallback.
                self._stamp = None
            await asyncio.sleep(max(0.08, self._next - time.perf_counter()))
