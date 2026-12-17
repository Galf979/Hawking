"""Two independent, in-memory Windows targets for cross-process acceptance.

Run this file once with "source" and once with "target". Read one UTF-8 JSON
object per line on stdout. Write "state\n" or "close\n" to either stdin.
Coordinates in the ready/state payloads are absolute physical screen pixels.
No workspace documents, clipboard APIs, network or synthetic input are needed.
"""

import argparse
import ctypes
import json
import os
import queue
import sys
import threading

import win32api
import win32con as wc
import win32event
import win32gui as gui

SAMPLE = "星河计划 42"
TITLES = {"source": "Galf Desk 来源卡", "target": "Galf Desk 接收单"}


def emit(role, event, hwnd, controls, text, result="", submits=0):
    if sys.stdout is None:
        return
    x, y, right, bottom = gui.GetWindowRect(hwnd)
    data = dict(
        pid=os.getpid(),
        event=event,
        role=role,
        hwnd=hwnd,
        title=TITLES[role],
        rect=[x, y, right - x, bottom - y],
        controls=controls,
        text=text,
        result=result,
        submits=submits,
    )
    try:
        sys.stdout.write(json.dumps(data, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    except BrokenPipeError:
        pass


def placement(role, scale):
    monitor = win32api.MonitorFromPoint((0, 0), wc.MONITOR_DEFAULTTOPRIMARY)
    x, y, right, bottom = win32api.GetMonitorInfo(monitor)["Work"]
    gap = round(16 * scale)
    width = min(round(448 * scale), (right - x - gap * 3) // 2)
    height = round(300 * scale)
    mid = (x + right) // 2
    left = mid - width - gap // 2 if role == "source" else mid + gap // 2
    return left, max(y, (bottom + y - height) // 2), width, height


def expose(hwnd, left, top):
    """Keep only our transient target above other apps, without taking focus."""
    gui.SetWindowPos(
        hwnd,
        wc.HWND_TOPMOST,
        left,
        top,
        0,
        0,
        wc.SWP_NOSIZE | wc.SWP_NOACTIVATE | wc.SWP_SHOWWINDOW,
    )


def inbox():
    messages = queue.SimpleQueue()
    if sys.stdin is None:
        return messages

    def read():
        pending = b""
        try:
            while data := os.read(sys.stdin.fileno(), 512):
                pending += data
                while b"\n" in pending:
                    line, pending = pending.split(b"\n", 1)
                    if line.strip() in (b"state", b"close"):
                        messages.put(line.strip())
                pending = pending[:64]
        except OSError:
            pass
        if not sys.stdin.isatty():
            messages.put(b"close")

    threading.Thread(target=read, daemon=True).start()
    return messages


def source():
    from PySide6.QtCore import QPoint, Qt, QTimer
    from PySide6.QtWidgets import QApplication, QLabel, QLineEdit, QVBoxLayout, QWidget

    class SourceWindow(QWidget):
        def closeEvent(self, event):
            report("closed")
            super().closeEvent(event)

    app = QApplication([])
    window = SourceWindow()
    window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    window.setWindowTitle(TITLES["source"])
    scale = app.primaryScreen().devicePixelRatio()
    left, top, width, height = placement("source", scale)
    window.setFixedSize(round(width / scale) - 16, round(height / scale) - 38)
    window.setStyleSheet("""
        QWidget { background:#f1f8f6; color:#425e65; font:14px 'Microsoft YaHei UI' }
        QLabel#heading { font-size:21px; font-weight:bold; color:#173a45 }
        QLineEdit { background:white; color:#006b5e; border:1px solid #b6d9cf;
                    border-radius:8px; font-size:26px; padding:12px }
    """)
    layout = QVBoxLayout(window)
    layout.setContentsMargins(26, 22, 26, 24)
    layout.setSpacing(10)
    heading = QLabel("项目名称")
    heading.setObjectName("heading")
    field = QLineEdit(SAMPLE)
    field.setAccessibleName(SAMPLE)
    field.setReadOnly(True)
    layout.addWidget(heading)
    layout.addWidget(QLabel("把下面的项目名称输入接收单。"))
    layout.addStretch()
    layout.addWidget(field)
    layout.addStretch()
    layout.addWidget(QLabel("来源卡   /   只读测试数据"))
    window.show()
    app.processEvents()
    hwnd = int(window.winId())
    expose(hwnd, left, top)
    messages = inbox()

    def report(event):
        pos = field.mapTo(window, QPoint(field.width() // 2, field.height() // 2))
        ratio = window.devicePixelRatioF()
        point = gui.ClientToScreen(hwnd, (round(pos.x() * ratio), round(pos.y() * ratio)))
        emit("source", event, hwnd, {"text": point}, SAMPLE)

    def poll():
        while not messages.empty():
            if messages.get() == b"close":
                window.close()
                break
            report("state")

    timer = QTimer(window)
    timer.timeout.connect(poll)
    timer.start(25)
    report("ready")
    app.exec()


def target():
    user32 = ctypes.windll.user32
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    scale = user32.GetDpiForSystem() / 96
    left, top, width, height = placement("target", scale)
    hinst = win32api.GetModuleHandle(None)
    controls = {}
    fonts = []
    count = 0
    white = gui.GetStockObject(wc.WHITE_BRUSH)

    def report(event):
        centers = {}
        for name in ("input", "confirm", "result"):
            x, y, right, bottom = gui.GetWindowRect(controls[name])
            centers[name] = ((x + right) // 2, (y + bottom) // 2)
        emit(
            "target",
            event,
            hwnd,
            centers,
            gui.GetWindowText(controls["input"]),
            gui.GetWindowText(controls["result"]) if count else "",
            count,
        )

    def submit():
        nonlocal count
        value = gui.GetWindowText(controls["input"])
        if value.strip():
            count += 1
            gui.SetWindowText(controls["result"], "已确认 " + value)
            report("submit")

    def window_proc(handle, msg, wp, lp):
        if msg == wc.WM_CTLCOLORSTATIC:
            gui.SetBkMode(wp, wc.TRANSPARENT)
            color = (0, 107, 94) if lp == controls.get("result") else (24, 51, 68)
            gui.SetTextColor(wp, win32api.RGB(*color))
            return white
        if msg == wc.WM_COMMAND and "result" in controls:
            notification = win32api.HIWORD(wp)
            if lp == controls["input"] and notification == wc.EN_CHANGE:
                report("change")
            elif lp == controls["confirm"] and notification == wc.BN_CLICKED:
                submit()
            return 0
        if msg == wc.WM_CLOSE:
            report("closed")
            gui.DestroyWindow(handle)
            return 0
        if msg == wc.WM_DESTROY:
            gui.PostQuitMessage(0)
            return 0
        return gui.DefWindowProc(handle, msg, wp, lp)

    cls = gui.WNDCLASS()
    cls.lpszClassName = "GalfDeskFixtureReceiver"
    cls.hInstance = hinst
    cls.hCursor = gui.LoadCursor(0, wc.IDC_ARROW)
    cls.hbrBackground = white
    cls.lpfnWndProc = window_proc
    gui.RegisterClass(cls)
    hwnd = gui.CreateWindowEx(
        wc.WS_EX_TOPMOST,
        cls.lpszClassName,
        TITLES["target"],
        wc.WS_CAPTION | wc.WS_SYSMENU | wc.WS_MINIMIZEBOX,
        left,
        top,
        width,
        height,
        0,
        0,
        hinst,
        None,
    )
    inner = round(gui.GetClientRect(hwnd)[2] / scale)

    def child(name, kind, value, x, y, w, h, size, style, extra=0):
        handle = gui.CreateWindowEx(
            extra,
            kind,
            value,
            wc.WS_CHILD | wc.WS_VISIBLE | style,
            *(round(v * scale) for v in (x, y, w, h)),
            hwnd,
            101 + len(controls),
            hinst,
            None,
        )
        controls[name] = handle
        font = gui.LOGFONT()
        font.lfFaceName = "Microsoft YaHei UI"
        font.lfHeight = -round(size * scale)
        font.lfWeight = 600 if size >= 20 else 400
        fonts.append(gui.CreateFontIndirect(font))
        gui.SendMessage(handle, wc.WM_SETFONT, fonts[-1], 1)

    child("heading", "STATIC", "项目接收单", 22, 16, inner - 44, 34, 21, wc.SS_CENTERIMAGE)
    child("label", "STATIC", "项目名称", 22, 61, inner - 44, 24, 14, wc.SS_CENTERIMAGE)
    child(
        "input",
        "EDIT",
        "",
        22,
        92,
        inner - 136,
        37,
        18,
        wc.WS_TABSTOP | wc.ES_AUTOHSCROLL,
        wc.WS_EX_CLIENTEDGE,
    )
    child("confirm", "BUTTON", "确认", inner - 102, 91, 80, 39, 16, wc.WS_TABSTOP | wc.BS_DEFPUSHBUTTON)
    child(
        "result", "STATIC", "等待确认", 22, 146, inner - 44, 45, 18, wc.SS_NOPREFIX | wc.SS_CENTERIMAGE
    )
    child(
        "hint",
        "STATIC",
        "仅在内存中显示，不会写入文件。",
        22,
        199,
        inner - 44,
        30,
        13,
        wc.SS_CENTERIMAGE,
    )
    gui.SendMessage(controls["input"], wc.EM_SETLIMITTEXT, 60, 0)

    def edit_proc(handle, msg, wp, lp):
        if wp == wc.VK_RETURN and msg in (wc.WM_KEYDOWN, wc.WM_CHAR):
            if msg == wc.WM_KEYDOWN and not lp & (1 << 30):
                submit()
            return 0
        return gui.CallWindowProc(original, handle, msg, wp, lp)

    original = gui.SetWindowLong(controls["input"], wc.GWL_WNDPROC, edit_proc)
    gui.ShowWindow(hwnd, wc.SW_SHOWNOACTIVATE)
    expose(hwnd, left, top)
    gui.UpdateWindow(hwnd)
    messages = inbox()
    gui.PumpWaitingMessages()
    expose(hwnd, left, top)
    report("ready")
    try:
        while not gui.PumpWaitingMessages():
            while not messages.empty():
                if messages.get() == b"close":
                    gui.SendMessage(hwnd, wc.WM_CLOSE, 0, 0)
                    return
                report("state")
            win32event.MsgWaitForMultipleObjects((), False, 20, wc.QS_ALLINPUT)
    finally:
        for font in fonts:
            gui.DeleteObject(font)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("source", "target"))
    parser.add_argument("--alternate", action="store_true")
    args = parser.parse_args()
    role = args.role
    if args.alternate:
        SAMPLE = "青松计划 87"
    if sys.stdout is not None:
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    (source if role == "source" else target)()
