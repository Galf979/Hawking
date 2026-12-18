"""Physical-pixel capture. The cross-process test has no path to a full-screen grab."""

import asyncio
import ctypes
import re
import time
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes

import cv2
import mss
import numpy as np

from . import displays
from . import native as win32_native
from .media import Frame
from .runtime import ProtocolFailure

# This is a best-effort extra mask. Full desktop mode is still screen sharing.
PRIVATE = re.compile(
    r"密码管理|安全桌面|凭据管理|用户账户控制|密钥管理|身份验证器|安全中心|"
    r"password manager|credential manager|1password|bitwarden|keepass|lastpass|"
    r"windows security|user account control|consent\.exe|credentialuibroker|logonui",
    re.I,
)
SHELL = re.compile(
    r"^(?:cmd|powershell(?:_ise)?|pwsh|windowsterminal|wt|conhost|openconsole|"
    r"regedit|taskmgr|wscript|cscript|mmc|mintty|bash|wsl|mshta|python|"
    r"python3(?:\.\d+)?|node|rundll32|runas|systemsettings)\.exe$",
    re.I,
)


def protected(win):
    return bool(PRIVATE.search(str(win.get("title", "")) + " " + str(win.get("exe", ""))))


def point(rect, x, y):
    left, t, w, h = rect
    if not (0 <= x <= 1000 and 0 <= y <= 1000):
        raise ValueError("坐标超出桌面")
    return left + round((w - 1) * x / 1000), t + round((h - 1) * y / 1000)


def normal(rect, x, y):
    left, t, w, h = rect
    return round((x - left) * 1000 / max(1, w - 1)), round((y - t) * 1000 / max(1, h - 1))


def display_stamp(native):
    """Read the virtual rectangle and revision from one stable display generation."""
    bounds = getattr(native, "virtual_rect", None)
    for _ in range(3):
        version = displays.revision()
        rect = tuple(bounds()) if bounds else None
        if version == displays.revision():
            return version, rect
    raise ProtocolFailure("显示器配置正在切换，请稍后重试")


class _Region(np.ndarray):
    """Region signatures are comparable only within one display generation."""


def _dpi_stretch(hwnd):
    """How much Windows enlarges this window on its monitor: a DPI-unaware or system-aware
    window (a dialog of an older app) on a 125% display is drawn at 96 DPI and stretched."""
    try:
        user32, shcore = ctypes.windll.user32, ctypes.windll.shcore
        user32.GetDpiForWindow.restype = wintypes.UINT
        user32.MonitorFromWindow.restype = ctypes.c_void_p
        shcore.GetDpiForMonitor.argtypes = (
            ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint)
        )
        own = user32.GetDpiForWindow(wintypes.HWND(hwnd))
        monitor = user32.MonitorFromWindow(wintypes.HWND(hwnd), 2)  # MONITOR_DEFAULTTONEAREST
        dpi_x, dpi_y = ctypes.c_uint(), ctypes.c_uint()
        if not own or not monitor or shcore.GetDpiForMonitor(
            monitor, 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y)  # MDT_EFFECTIVE_DPI
        ):
            return 1.0
        return dpi_x.value / own
    except (AttributeError, OSError):
        return 1.0


def _unstretch(hwnd, image):
    """PrintWindow renders a stretched window at its own size into the top-left corner of the
    on-screen-size bitmap and leaves the rest black, so the model saw a shrunken window and
    every click check compared against the wrong pixels. Enlarge it to what the screen shows,
    only when the DPI says so and the margins really are empty."""
    scale = _dpi_stretch(hwnd)
    if scale < 1.05:
        return image
    h, w = image.shape[:2]
    cw, ch = round(w / scale), round(h / scale)
    if not (0 < cw < w - 4 and 0 < ch < h - 4):
        return image
    if image[ch + 2 :, :].any() or image[:, cw + 2 :].any() or not image[:ch, :cw].any():
        return image
    return cv2.resize(image[:ch, :cw], (w, h), interpolation=cv2.INTER_LINEAR)


def window_pixels(hwnd):
    """Offscreen render of one authorized test window, never a desktop copy."""
    import win32gui
    import win32ui

    x, y, r, b = win32gui.GetWindowRect(hwnd)
    w, h = r - x, b - y
    if not (0 < w <= 4096 and 0 < h <= 4096):
        raise ProtocolFailure("测试窗口尺寸无效")
    dc = win32gui.GetWindowDC(hwnd)
    src = win32ui.CreateDCFromHandle(dc)
    dst = src.CreateCompatibleDC()
    bmp = win32ui.CreateBitmap()
    try:
        bmp.CreateCompatibleBitmap(src, w, h)
        old = dst.SelectObject(bmp)
        try:
            dst.FillSolidRect((0, 0, w, h), 0)
            if not ctypes.windll.user32.PrintWindow(
                wintypes.HWND(hwnd), wintypes.HDC(dst.GetSafeHdc()), 2
            ):
                raise ProtocolFailure("无法单独渲染测试窗口")
            data = np.frombuffer(bmp.GetBitmapBits(True), np.uint8).reshape(h, w, 4)
            return x, y, _unstretch(hwnd, data[:, :, :3].copy())
        finally:
            dst.SelectObject(old)
    finally:
        dst.DeleteDC()
        src.DeleteDC()
        win32gui.ReleaseDC(hwnd, dc)
        win32gui.DeleteObject(bmp.GetHandle())


def compress(image):
    h, w = image.shape[:2]
    for bound in (1440, 1120, 896):
        scale = min(1, bound / w, 900 / h)
        pixels = (
            cv2.resize(image, (round(w * scale), round(h * scale)), interpolation=cv2.INTER_AREA)
            if scale < 1
            else image
        )
        for quality in (79, 63, 48):
            ok, buf = cv2.imencode(".jpg", pixels, [cv2.IMWRITE_JPEG_QUALITY, quality])
            if ok and buf.nbytes <= 165000:
                return buf.tobytes(), pixels.shape[1], pixels.shape[0]
    raise ProtocolFailure("桌面画面编码超出限制")


class DesktopScreen:
    def __init__(self, native, excluded, allowed=None):
        self.native = native
        self.excluded = excluded
        self.allowed = None if allowed is None else dict(allowed)  # hwnd -> fixed test pid
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="screen-share")
        self.lock = asyncio.Lock()
        self.reader = None
        self.latest = self.previous = None
        self.taken = self.serial = self.samples = 0
        self._revision, self.rect = display_stamp(native)
        self._epoch = 0
        self._reader_epoch = -1
        self.closed = False

    def _check(self):
        if self.closed:
            raise ProtocolFailure("桌面共享已关闭")
        version, rect = display_stamp(self.native)
        if (version, rect) != (self._revision, self.rect):
            self._revision, self.rect = version, rect
            self._epoch += 1
            self.previous = self.latest = None
            self.taken = 0.0
        if not rect or rect[2] <= 0 or rect[3] <= 0:
            raise ProtocolFailure("正在等待有效的显示器尺寸")
        return self._epoch

    def permitted(self, hwnd):
        if self.allowed is None:
            return hwnd not in self.excluded
        return hwnd in self.allowed and self.native.window_info(hwnd).get("pid") == self.allowed[hwnd]

    def _pixels(self, rect):
        left, top, width, height = rect
        if self.allowed is not None:
            # Isolation is structural. Do not acquire a screen DC even if rendering fails.
            data = np.full((height, width, 3), 42, dtype=np.uint8)
            for handle in self.allowed:
                if not self.permitted(handle):
                    raise ProtocolFailure("测试进程或窗口已变化")
                x, y, tile = window_pixels(handle)
                x -= left
                y -= top
                h, w = tile.shape[:2]
                a, b = max(0, x), max(0, y)
                r, d = min(width, x + w), min(height, y + h)
                if r > a and d > b:
                    data[b:d, a:r] = tile[b - y : d - y, a - x : r - x]
            return data
        if self.reader is None:
            self.reader = mss.MSS()
        mask = set(self.excluded)
        mask.update(w["hwnd"] for w in self.native.windows() if protected(w))
        frame = np.asarray(self.reader.grab(dict(left=left, top=top, width=width, height=height)))
        data = cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)
        for handle in mask:
            try:
                x, y, w, h = self.native.window_rect(handle)
            except Exception:
                continue
            x -= left
            y -= top
            if x + w > 0 and y + h > 0 and x < width and y < height:
                data[max(0, y - 4) : min(height, y + h + 4), max(0, x - 4) : min(width, x + w + 4)] = 38
        return data

    def _capture(self, rect, previous):
        data = self._pixels(rect)
        thumb = cv2.cvtColor(
            cv2.resize(data, (384, 216), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY
        )
        if previous is not None and np.count_nonzero(cv2.absdiff(thumb, previous) > 9) < 6:
            return None
        return thumb, compress(data)

    def _sample(self, epoch, rect, previous, xy):
        # MSS acquisition, reads and release must all happen on its owning thread.
        with win32_native._physical():
            if self._reader_epoch != epoch:
                self._drop_reader()
                self._reader_epoch = epoch
            if xy is not None:
                return self._region(xy, rect)
            return self._capture(rect, previous)

    async def _read(self, epoch, xy=None):
        return await asyncio.get_running_loop().run_in_executor(
            self.worker, self._sample, epoch, self.rect, self.previous, xy
        )

    async def get(self, max_age=0.15):
        async with self.lock:
            for _ in range(3):
                epoch = self._check()
                if self.latest and time.perf_counter() - self.taken < max_age:
                    return self.latest
                try:
                    capture = await self._read(epoch)
                except Exception:
                    if epoch != self._check():
                        continue  # A disconnected monitor can fail a grab in progress.
                    raise
                if epoch != self._check():
                    continue
                # Only the event loop publishes a completed, current-generation frame.
                self.samples += 1
                if capture is not None:
                    self.previous, (jpg, w, h) = capture
                    self.serial += 1
                    self.latest = Frame(
                        jpg,
                        self.serial,
                        "隔离验收" if self.allowed is not None else "Windows 桌面",
                        w,
                        h,
                    )
                self.taken = time.perf_counter()
                return self.latest
            raise ProtocolFailure("显示器布局持续变化，暂缓共享")

    def _region(self, xy, rect):
        x, y = xy
        left, top, width, height = rect
        if not (left <= x < left + width and top <= y < top + height):
            raise ProtocolFailure("目标区域已超出当前桌面")
        x0 = max(x - 54, left)
        y0 = max(y - 28, top)
        w = min(left + width, x + 55) - x0
        h = min(top + height, y + 29) - y0
        if self.allowed is not None:
            frame = self._pixels(rect)
            area = frame[y0 - top : y0 - top + h, x0 - left : x0 - left + w]
        else:
            if self.reader is None:
                self.reader = mss.MSS()
            area = np.asarray(self.reader.grab(dict(left=x0, top=y0, width=w, height=h)))[:, :, :3]
        return cv2.resize(area, (54, 28), interpolation=cv2.INTER_AREA).view(_Region)

    async def region(self, xy):
        requested = self._check()
        async with self.lock:
            if requested != self._check():
                raise ProtocolFailure("显示布局已变化，请重新定位")
            try:
                patch = await self._read(requested, tuple(xy))
            except Exception as exc:
                if requested != self._check():
                    raise ProtocolFailure("读取时显示布局已变化，请重新定位") from exc
                raise
            if requested != self._check():
                raise ProtocolFailure("读取时显示布局已变化，请重新定位")
            patch.binding = (requested, self._revision, self.rect, tuple(xy))
            return patch

    @staticmethod
    def shifted(before, after):
        if getattr(before, "binding", None) != getattr(after, "binding", None):
            return True
        return bool(np.mean(np.max(cv2.absdiff(before, after), axis=2) > 30) > 0.10)

    def _drop_reader(self):
        reader, self.reader = self.reader, None
        if reader is not None:
            reader.close()

    def _release(self):
        with win32_native._physical():
            self._drop_reader()

    async def close(self):
        if not self.closed:
            self.closed = True
            self.previous = self.latest = None
            try:
                await asyncio.get_running_loop().run_in_executor(self.worker, self._release)
            finally:
                self.worker.shutdown(wait=False, cancel_futures=True)
