"""Window-only capture checks. The only real windows are created in this test process."""

import asyncio
import os
import sys
import threading

import numpy as np
import pytest

if sys.platform != "win32":
    pytest.skip("Windows capture only", allow_module_level=True)

import win32api
import win32con as wc
import win32gui as gui

from galfdesk import window_vision as vision
from galfdesk.native import NativeDesktop
from galfdesk.runtime import ProtocolFailure


class Fake:
    def __init__(self):
        self.pids = {1: 80, 2: 90}
        self.rect = (-300, 32, 210, 140)
        self.minimized = False

    def window_info(self, hwnd):
        return {"hwnd": hwnd, "pid": self.pids[hwnd], "exe": "fake.exe", "title": "示例"}

    def window_rect(self, hwnd):
        if self.minimized:
            raise ValueError
        return self.rect


def solid(hwnd, pid, rect):
    return np.full((rect[3], rect[2], 3), hwnd * 83, dtype=np.uint8)


@pytest.mark.asyncio
async def test_scoped_and_stale(monkeypatch):
    monkeypatch.setattr(vision, "_render", solid)
    native = Fake()
    screen = vision.WindowVision(native, {1: 80})
    assert not screen.permitted(2)
    with pytest.raises(ProtocolFailure):
        screen.bind(2)
    screen.bind(1)
    initial = await screen.get()
    assert await screen.get() is initial and screen.samples == 1
    assert await screen.get(0) is initial and screen.samples == 2
    patch = await screen.region((-153, 112))
    assert patch.shape == (28, 54, 3)
    assert not screen.shifted(patch, await screen.region((-153, 112)))
    with pytest.raises(ProtocolFailure):
        await screen.region((0, 0))
    native.rect = (-260, 32, 210, 140)
    new = await screen.get()
    assert new.serial > initial.serial and screen.rect == native.rect
    assert screen.shifted(patch, await screen.region((-153, 112)))
    native.minimized = True
    with pytest.raises(ProtocolFailure):
        await screen.get()
    assert screen.latest is None
    native.minimized = False
    native.pids[1] = 1234
    with pytest.raises(ProtocolFailure):
        await screen.get()
    await screen.close()
    with pytest.raises(ProtocolFailure):
        await screen.get()


@pytest.mark.asyncio
async def test_switch_discards_old_pixels(monkeypatch):
    screen = vision.WindowVision(Fake())
    gate = threading.Event()
    entered = threading.Event()

    def block(hwnd, pid, rect):
        if hwnd == 1:
            entered.set()
            gate.wait(0.6)
        return solid(hwnd, pid, rect)

    monkeypatch.setattr(vision, "_render", block)
    screen.bind(1)
    job = asyncio.create_task(screen.get())
    assert await asyncio.to_thread(entered.wait, 0.3)
    screen.bind(2)
    gate.set()
    result = await job
    assert screen.hwnd == 2 and result is screen.latest and screen.samples == 1
    assert result is await screen.get(0)
    assert screen.serial == 1
    await screen.close()


@pytest.mark.asyncio
async def test_timeout_and_close_discard_late_result(monkeypatch):
    screen = vision.WindowVision(Fake())
    screen.bind(1)
    gate = threading.Event()

    def block(hwnd, pid, rect):
        gate.wait(0.9)
        return solid(hwnd, pid, rect)

    monkeypatch.setattr(vision, "_render", block)
    monkeypatch.setattr(vision, "_TIMEOUT", 0.04)
    with pytest.raises(ProtocolFailure, match="超时"):
        await screen.get()
    assert screen.latest is None
    await screen.close()
    gate.set()
    await asyncio.sleep(0.04)
    assert screen.latest is None and screen.serial == 0


async def pump(job):
    task = asyncio.create_task(job)
    async with asyncio.timeout(4):
        while not task.done():
            gui.PumpWaitingMessages()
            await asyncio.sleep(0.002)
    return await task


@pytest.mark.asyncio
async def test_occluded_private_window_no_activation():
    colors = {}

    def proc(hwnd, msg, wparam, lparam):
        if msg in (wc.WM_PRINT, wc.WM_PRINTCLIENT, wc.WM_ERASEBKGND):
            brush = gui.CreateSolidBrush(colors.get(hwnd, 0))
            try:
                gui.FillRect(wparam, gui.GetClientRect(hwnd), brush)
            finally:
                gui.DeleteObject(brush)
            return 1
        return gui.DefWindowProc(hwnd, msg, wparam, lparam)

    hinst = win32api.GetModuleHandle(None)
    cls = gui.WNDCLASS()
    cls.lpszClassName = "WindowVisionTest" + str(os.getpid())
    cls.hInstance = hinst
    cls.lpfnWndProc = proc
    atom = gui.RegisterClass(cls)
    try:
        for color in (win32api.RGB(216, 66, 2), win32api.RGB(0, 255, 0)):
            hwnd = gui.CreateWindowEx(
                wc.WS_EX_NOACTIVATE | wc.WS_EX_TOOLWINDOW,
                atom,
                "Galf Desk · 窗口验收",
                wc.WS_POPUP,
                125,
                125,
                360,
                240,
                0,
                0,
                hinst,
                None,
            )
            colors[hwnd] = color
            gui.ShowWindow(hwnd, wc.SW_SHOWNOACTIVATE)
            gui.PumpWaitingMessages()
        hwnd = next(iter(colors))
        sc = vision.WindowVision(NativeDesktop(), {hwnd: os.getpid()})
        sc.bind(hwnd)
        frame = await pump(sc.get())
        x, y, w, h = sc.rect
        assert frame.jpeg.startswith(b"\xff\xd8")
        patch = await pump(sc.region((x + w // 2, y + h // 2)))
        b, g, r = patch.mean(axis=(0, 1))
        assert b < 10 and g < 80 and r > 200
        assert gui.GetForegroundWindow() != hwnd
        colors[hwnd] = 0
        with pytest.raises(ProtocolFailure, match="黑"):
            await pump(sc.get(0))
        gui.ShowWindow(hwnd, wc.SW_SHOWMINNOACTIVE)
        gui.PumpWaitingMessages()
        with pytest.raises(ProtocolFailure, match="最小化"):
            await pump(sc.get(0))
        assert gui.IsIconic(hwnd)
        await sc.close()
    finally:
        for hwnd in colors:
            gui.DestroyWindow(hwnd)
        gui.UnregisterClass(atom, hinst)
