"""One-shot, local UIA prefetch for the existing WindowVision binding."""

import asyncio
import os
import re
import time
from copy import deepcopy
from dataclasses import dataclass

from . import accessibility, displays
from .contract import contains_key
from .desktop_screen import SHELL, protected
from .runtime import ProtocolFailure

_SHELL_TITLE = re.compile(
    r"^(运行|Run|Windows PowerShell|命令提示符|终端|Windows Terminal|管理员:)(\s|$)", re.I
)


@dataclass(frozen=True)
class _Target:
    epoch: int
    binding: int
    hwnd: int
    pid: int
    rect: tuple
    display: int
    identity: int


@dataclass(frozen=True)
class _Hints:
    target: _Target
    serial: int
    sampled: float
    limit: int
    rows: list


class Anticipation:
    """Share one short-lived read, never a desktop image or an action capability.

    All methods run on the owning asyncio loop. Call warm on a speech or
    planning event and invalidate before and after an action. No polling task
    is installed, and a cold controls() read never waits for image capture.
    """

    def __init__(self, runtime, *, max_age=0.32, interval=0.25):
        self.runtime = runtime
        self.window = runtime.screen.window
        self._age = max_age
        self._interval = interval
        self._epoch = 0
        self._closed = False
        self._expiry = None
        self._cached = None
        self._next = 0.0
        self._job = None
        self._tasks = set()
        self._reading = False
        self._request = None

    def _target(self):
        r = self.runtime
        v = self.window
        if self._closed or not r.armed or r.closed or v.closed or r.screen.window is not v:
            return None
        hwnd = r.io.target
        rev = displays.revision()
        if not hwnd or hwnd != v.hwnd or not displays.usable(rev):
            return None
        try:
            if not v.permitted(hwnd):
                return None
            info = r.io.window_info(hwnd)
            rect = tuple(v.rect)
            if (
                not v.pid
                or v.pid == os.getpid()
                or info.get("pid") != v.pid
                or info.get("hwnd") != hwnd
                or not info.get("exe")
                or protected(info)
                or contains_key(info.get("title", ""))
                or (
                    v.allowed is None
                    and (SHELL.fullmatch(info["exe"]) or _SHELL_TITLE.match(info.get("title", "")))
                )
                or tuple(r.io.window_rect(hwnd)) != rect
                or not displays.usable(rev)
            ):
                return None
            return _Target(
                self._epoch,
                v._epoch,
                hwnd,
                v.pid,
                rect,
                rev,
                hash((info["exe"], info.get("title", ""))),
            )
        except Exception:
            # A disappearing window or inaccessible process is not a usable binding.
            return None

    def _fresh(self, key, limit):
        entry = self._cached
        v = self.window
        now = time.perf_counter()
        return bool(
            entry
            and entry.target == key
            and limit <= entry.limit
            and v.latest is not None
            and entry.serial == v.latest.serial
            and entry.sampled <= v.taken <= now
            and now - entry.sampled <= self._age
        )

    def _expire(self):
        self._cached = None
        if self._expiry is not None:
            self._expiry.cancel()
            self._expiry = None

    def invalidate(self):
        """Fence stale results without changing the vision serial or invalidating action evidence."""
        self._epoch += 1
        self._next = 0.0
        self._expire()
        if self._job and not self._job.done():
            self._job.cancel()
        self._job = None
        self._request = None

    def warm(self, limit=48):
        """Schedule one speculative read, returning immediately. Repeated hints coalesce."""
        if limit <= 0 or self._closed or self._job is not None or time.perf_counter() < self._next:
            return False
        render = getattr(self.window, "_job", None)
        if self.window.lock.locked() or (render and not render.done()):
            return False
        key = self._target()
        if key is None or self._fresh(key, limit):
            return False
        self._next = time.perf_counter() + self._interval
        self._spawn(key, limit, True)
        return True

    start = warm

    def _spawn(self, key, limit, warm):
        self._request = (key, limit, warm)
        self._reading = False
        job = asyncio.create_task(self._read(key, limit, warm), name="window-hints")
        self._job = job
        self._tasks.add(job)
        job.add_done_callback(self._finished)
        return job

    def _finished(self, job):
        self._tasks.discard(job)
        if job is self._job:
            self._job = self._request = None
        if not job.cancelled():
            job.exception()

    async def _read(self, key, limit, warm):
        if key != self._target():
            return None
        if warm:
            started = time.perf_counter()
            previous = self.window.taken
            # This is the bound HWND provider, never Scene.get or DesktopScreen.get.
            async with asyncio.timeout(0.22):
                frame = await self.window.get(0)
            sampled = self.window.taken
            if (
                frame is None
                or self._job is not asyncio.current_task()
                or sampled <= previous
                or sampled < started
                or sampled > time.perf_counter()
                or key != self._target()
            ):
                return None
        self._reading = True
        async with asyncio.timeout(1.60):
            r = self.runtime
            if (
                not warm
                and getattr(r, "model_led", False) is True
                and getattr(r.screen, "in_web", False) is True
            ):
                from .browser_links import inspect_window

                info = r.io.window_info(key.hwnd)
                if not info or info.get("pid") != key.pid or info.get("hwnd") != key.hwnd:
                    return None
                turn = getattr(r, "turn", None)
                query = getattr(turn, "text", "") or getattr(turn, "transcript", "")
                quantities = bool(
                    getattr(r, "planner_profile", None) == "realtime"
                    and re.search(
                        r"多少|数量|几个|几本|几件|数值|合计|总计|how many|how much", query or "", re.I
                    )
                )
                rows = await r.ui_query(inspect_window, dict(info), key.rect, limit, quantities)
            else:
                rows = await r.ui_query(accessibility.controls, key.hwnd, key.rect, limit)
        if key != self._target() or self._job is not asyncio.current_task():
            return None
        if warm:
            # WindowVision may keep the same frame serial after a fresh, identical render.
            # Control data has its own TTL; further identical frames do not extend it.
            data = self.window.latest
            remaining = self._age - (time.perf_counter() - sampled)
            if (
                not rows
                or not data
                or data.serial != frame.serial
                or self.window.taken < sampled
                or remaining <= 0
            ):
                return None
            self._expire()
            self._cached = _Hints(key, frame.serial, sampled, limit, deepcopy(rows))
            self._expiry = asyncio.get_running_loop().call_later(remaining, self._expire)
        return rows

    async def controls(self, hwnd, rect, limit=48):
        """Read current controls. Join a live UIA lookup, bypass speculative capture if necessary."""
        if limit <= 0:
            return []
        key = self._target()
        if key is None or hwnd != key.hwnd or tuple(rect) != key.rect:
            raise ProtocolFailure("窗口未绑定或位置已变，请重新观察")
        if self._fresh(key, limit):
            return deepcopy(self._cached.rows[:limit])
        job = self._job
        warm = False
        if job is not None:
            owner, count, warm = self._request
            if owner != key or count < limit or (warm and not self._reading):
                job.cancel()
                job = None
        if job is None:
            warm = False
            job = self._spawn(key, limit, False)
        try:
            rows = await asyncio.shield(job)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            if key == self._target() and self._job is not None and self._job is not job:
                return await self.controls(hwnd, rect, limit)
            rows = None
        except (TimeoutError, RuntimeError, OSError, ProtocolFailure):
            if not warm:
                raise
            rows = None
        if key != self._target():
            raise ProtocolFailure("预取期间目标已变化，请重新观察")
        if warm and (rows is None or not self._fresh(key, limit)):
            # A newer frame invalidated the speculative read. Retry only the read path.
            if self._job is job:
                self._job = self._request = None
            return await self.controls(hwnd, rect, limit)
        if rows is not None and not warm and len(rows) <= limit:
            return deepcopy(rows)
        return deepcopy((rows or [])[:limit])

    async def shutdown(self):
        self._closed = True
        self.invalidate()
        pending = list(self._tasks)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
