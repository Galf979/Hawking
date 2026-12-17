"""Async, nonactivating capture of one authorized HWND. No desktop pixel fallback."""

import asyncio
import ctypes
import threading
import time
from ctypes import wintypes

import cv2
import numpy as np
import win32gui
import win32process

from . import native as win32_native
from .desktop_screen import compress, display_stamp, protected, window_pixels
from .media import Frame
from .runtime import ProtocolFailure

_TIMEOUT = 1.6


class _Region(np.ndarray):
    """Pixels tagged with a window epoch so identical-looking targets cannot be swapped."""


def _render(hwnd, pid, rect):
    """PrintWindow may block in the target's WM_PRINT handler. Run off the UI thread."""
    if not hwnd or win32process.GetWindowThreadProcessId(hwnd)[1] != pid:
        raise ProtocolFailure("后台窗口所属进程已变化")
    if hwnd == win32gui.GetDesktopWindow() or win32gui.GetClassName(hwnd) in {
        "Progman",
        "WorkerW",
        "Shell_TrayWnd",
        "Shell_SecondaryTrayWnd",
    }:
        raise ProtocolFailure("仅可读取单个应用窗口")
    if win32gui.IsIconic(hwnd) or not win32gui.IsWindowVisible(hwnd):
        raise ProtocolFailure("目标已最小化或隐藏，未恢复窗口")
    # WM_NULL, SMTO_ABORTIFHUNG | SMTO_ERRORONEXIT. No focus or input messages.
    if not ctypes.windll.user32.SendMessageTimeoutW(wintypes.HWND(hwnd), 0, 0, 0, 0x22, 300, None):
        raise ProtocolFailure("目标窗口未响应，已暂停读取")
    # A window may be closed or minimized while the previous message is in flight.
    if win32process.GetWindowThreadProcessId(hwnd)[1] != pid or win32gui.IsIconic(hwnd):
        raise ProtocolFailure("读取时目标窗口发生变化")
    x, y, tile = window_pixels(hwnd)
    # PrintWindow includes the invisible resize border, unlike DWM's extended frame.
    left, top, width, height = rect
    dx, dy = left - x, top - y
    if dx < 0 or dy < 0 or dx + width > tile.shape[1] or dy + height > tile.shape[0]:
        raise ProtocolFailure("窗口边界发生变化，请重新定位")
    pixels = tile[dy : dy + height, dx : dx + width]
    # Some accelerated surfaces render a title bar correctly but a black client area.
    cx, cy = win32gui.ClientToScreen(hwnd, (0, 0))
    _, _, cw, ch = win32gui.GetClientRect(hwnd)
    x1, y1 = max(0, cx - left), max(0, cy - top)
    x2, y2 = min(width, cx - left + cw), min(height, cy - top + ch)
    if x2 <= x1 or y2 <= y1 or np.max(pixels[y1:y2, x1:x2]) < 6:
        raise ProtocolFailure("后台窗口内容为空或全黑，已停止采集")
    if win32process.GetWindowThreadProcessId(hwnd)[1] != pid or win32gui.IsIconic(hwnd):
        raise ProtocolFailure("读取时目标窗口发生变化")
    return pixels


def _capture(hwnd, pid, rect, xy, previous):
    image = _render(hwnd, pid, rect)
    if xy is not None and len(xy) == 4:
        x, y, w, h = xy
        x -= rect[0]
        y -= rect[1]
        return image[y : y + h, x : x + w].copy()
    if xy is not None:
        x, y = xy[0] - rect[0], xy[1] - rect[1]
        local = image[max(0, y - 28) : y + 29, max(0, x - 54) : x + 55]
        return cv2.resize(local, (54, 28), interpolation=cv2.INTER_AREA).view(_Region)
    thumb = cv2.cvtColor(
        cv2.resize(image, (768, 432), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY
    )
    if (
        previous is not None
        and thumb.shape == previous.shape
        and np.count_nonzero(cv2.absdiff(thumb, previous) > 8) < 3
    ):
        return None
    return thumb, compress(image)


def _work(loop, future, args):
    try:
        with win32_native._physical():
            value = _capture(*args)
    except ProtocolFailure as exc:
        value = ProtocolFailure(str(exc))
    except Exception:
        value = ProtocolFailure("无法读取指定窗口，未采集桌面")

    def publish():
        if not future.done():
            future.set_result(value)

    try:
        loop.call_soon_threadsafe(publish)
    except RuntimeError:
        pass  # The event loop was closed while the target application was blocked.


class WindowVision:
    """Bind from the owning event loop. Only validated reads may publish to the cache."""

    def __init__(self, native, allowed=None):
        self.native = native
        self.allowed = None if allowed is None else dict(allowed)
        self.excluded = set()
        self.rect = (0, 0, 0, 0)
        self.hwnd = self.pid = 0
        self.samples = self.serial = self._epoch = 0
        self._release_epoch = 0
        self.released_at = 0.0
        self._display = None
        self.latest = self.previous = None
        self.taken = 0.0
        self.closed = False
        self.lock = asyncio.Lock()
        self._job = None

    def _identity(self, hwnd):
        if (
            self.closed
            or not hwnd
            or hwnd in self.excluded
            or (self.allowed is not None and hwnd not in self.allowed)
        ):
            return 0
        try:
            info = self.native.window_info(hwnd)
            pid = info.get("pid")
            if not pid or protected(info) or (self.allowed is not None and self.allowed[hwnd] != pid):
                return 0
            return pid
        except Exception:
            return 0

    def permitted(self, hwnd):
        pid = self._identity(hwnd)
        return bool(pid and (hwnd != self.hwnd or pid == self.pid))

    def _invalidate(self):
        self._epoch += 1
        self.latest = self.previous = None
        self.taken = 0.0

    def release(self, hwnd: int | None = None, pid: int | None = None) -> bool:
        """Forget a binding on its owning loop. A delayed receipt cannot clear a successor."""
        if (
            self.closed
            or not self.hwnd
            or (hwnd is not None and hwnd != self.hwnd)
            or (pid is not None and pid != self.pid)
        ):
            return False
        self._invalidate()
        self._release_epoch = self._epoch
        self.released_at = time.perf_counter()
        self.hwnd = self.pid = 0
        self.rect = (0, 0, 0, 0)
        self._display = None
        # A running PrintWindow still owns its native resources. Keep the
        # single-flight guard until it returns, then forget the old pixels.
        if self._job is not None:
            if self._job.done():
                self._job = None
            else:
                self._job.add_done_callback(self._forget_job)
        return True

    def _forget_job(self, job):
        if self._job is job:
            self._job = None

    def _geometry(self, hwnd):
        try:
            for _ in range(3):
                stamp = display_stamp(self.native)
                rect = tuple(self.native.window_rect(hwnd))
                if stamp != display_stamp(self.native):
                    continue
                if rect[2] < 4 or rect[3] < 4:
                    raise ValueError
                return rect, stamp
        except ProtocolFailure:
            raise
        except Exception as ex:
            raise ProtocolFailure("目标窗口不可用或已最小化，未改变前台窗口") from ex
        raise ProtocolFailure("显示布局变化，请重新定位")

    def bind(self, hwnd: int):
        try:
            pid = self._identity(hwnd)
            if not pid or (hwnd == self.hwnd and pid != self.pid):
                raise ProtocolFailure("后台窗口已关闭、进程变化或未获授权")
            rect, stamp = self._geometry(hwnd)
        except ProtocolFailure:
            self._invalidate()
            self.hwnd = self.pid = 0
            self.rect = (0, 0, 0, 0)
            self._display = None
            raise
        if (hwnd, pid, rect, stamp) != (self.hwnd, self.pid, self.rect, self._display):
            self._invalidate()
            self.hwnd, self.pid, self.rect = hwnd, pid, rect
            self._display = stamp

    def _check(self):
        if not self.permitted(self.hwnd):
            self._invalidate()
            raise ProtocolFailure("后台采集已关闭，或目标窗口不再可用")
        try:
            rect, stamp = self._geometry(self.hwnd)
        except ProtocolFailure:
            self._invalidate()
            raise
        if rect != self.rect or stamp != self._display:
            self._invalidate()
            self.rect = rect
            self._display = stamp
        return self._epoch

    async def _read(self, xy):
        # A hung PrintWindow cannot be canceled safely. Bound it to one daemon thread
        # and do not start another render until the previous callback has returned.
        loop = asyncio.get_running_loop()
        epoch = self._epoch
        try:
            async with asyncio.timeout(_TIMEOUT):
                if self._job is not None and not self._job.done():
                    await asyncio.shield(self._job)
                    if epoch != self._check():
                        raise ProtocolFailure("窗口已切换，请重新定位")
                if self.closed:
                    raise ProtocolFailure("后台窗口采集已关闭")
                args = (self.hwnd, self.pid, self.rect, xy, self.previous)
                self._job = loop.create_future()
                threading.Thread(
                    target=_work, args=(loop, self._job, args), daemon=True, name="window-print"
                ).start()
                return await asyncio.shield(self._job)
        except TimeoutError as ex:
            if self._epoch == epoch:
                self._invalidate()
            raise ProtocolFailure("后台渲染超时，未切换至桌面截图") from ex

    async def get(self, max_age=0.15):
        requested = self._release_epoch
        async with self.lock:
            if requested != self._release_epoch:
                raise ProtocolFailure("原窗口已解除绑定")
            for _ in range(3):
                epoch = self._check()
                if self.latest and time.perf_counter() - self.taken < max_age:
                    return self.latest
                capture = await self._read(None)
                if requested != self._release_epoch:
                    raise ProtocolFailure("原窗口已解除绑定")
                if epoch != self._check():
                    continue
                if isinstance(capture, ProtocolFailure):
                    self._invalidate()
                    raise capture
                self.samples += 1
                if capture is not None:
                    self.previous, (jpg, w, h) = capture
                    self.serial += 1
                    self.latest = Frame(jpg, self.serial, "后台窗口", w, h)
                self.taken = time.perf_counter()
                return self.latest
            raise ProtocolFailure("目标窗口持续变化，暂停采集")

    async def crop(self, box):
        """Return just a physical rectangle from the bound window, never the desktop."""
        requested = self._epoch
        async with self.lock:
            if self._check() != requested:
                raise ProtocolFailure("窗口已切换，请重新定位")
            left, top, w, h = self.rect
            x, y, width, height = box
            if not (
                width > 0
                and height > 0
                and left <= x
                and top <= y
                and x + width <= left + w
                and y + height <= top + h
            ):
                raise ProtocolFailure("要识别的标签区域已超出目标窗口")
            pixels = await self._read(box)
            if requested != self._check():
                raise ProtocolFailure("读取时窗口已变化")
            if isinstance(pixels, ProtocolFailure):
                raise pixels
            return pixels

    async def region(self, xy):
        requested = self._epoch
        async with self.lock:
            if self._check() != requested:
                raise ProtocolFailure("窗口已切换，请重新定位")
            left, top, w, h = self.rect
            if not (left <= xy[0] < left + w and top <= xy[1] < top + h):
                raise ProtocolFailure("目标区域超出指定窗口")
            patch = await self._read(xy)
            if requested != self._check():
                raise ProtocolFailure("窗口已切换，请重新定位")
            if isinstance(patch, ProtocolFailure):
                self._invalidate()
                raise patch
            patch.binding = (requested, self.hwnd, self.rect, tuple(xy))
            return patch

    @staticmethod
    def shifted(before, after):
        if getattr(before, "binding", None) != getattr(after, "binding", None):
            return True
        return bool(np.mean(np.max(cv2.absdiff(before, after), axis=2) > 30) > 0.10)

    async def close(self):
        if self.closed:
            return
        self.closed = True
        self._invalidate()
        self.hwnd = self.pid = 0
        self.rect = (0, 0, 0, 0)
        if self._job and not self._job.done():
            self._job.set_result(ProtocolFailure("后台窗口采集已关闭"))
        self._job = None
