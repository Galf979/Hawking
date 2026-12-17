"""Attach to the exact running spreadsheet. No DispatchEx, Add, Save, Activate or Quit."""

import asyncio
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import groupby

import pythoncom
import pywintypes
import win32gui as gui
import win32process
from win32com.client import dynamic

from . import art, launcher, presentation, window_ops
from .cell_art import column
from .office_art import _rgb
from .runtime import ProtocolFailure

_CHANGED = "工作簿或工作表已切换，已停止原表操作"
_NOT_BLANK = "绘制区域已有内容、格式或图形，未覆盖原表，也没有另建文件"
_UNAVAILABLE = "未能连接到该窗口正在显示的工作簿，未另建文件"


@dataclass(frozen=True)
class SheetIdentity:
    root: int
    pid: int
    host: str
    view: int
    file: str
    sheet: str
    index: int


def _host(win):
    ident = window_ops._identify(win)
    if ident.exe in ("wps.exe", "et.exe") and window_ops._matches(win, ident, "WPS表格"):
        return "WPS表格"
    if ident.exe == "excel.exe" and window_ops._matches(win, ident, "Excel"):
        return "Excel"
    raise ValueError("请从窗口列表选择已打开的表格工作簿")


def _belongs(handle, root):
    return bool(handle and gui.IsWindow(handle) and gui.GetAncestor(handle, 2) == root)


def _running(win, host):
    # Only attach to running objects. The WPS UI host and sheet can be different
    # processes, so the COM window must resolve to this exact top-level HWND.
    progid = "Ket.Application" if host == "WPS表格" else "Excel.Application"
    try:
        obj = pythoncom.GetActiveObject(progid).QueryInterface(pythoncom.IID_IDispatch)
        app = dynamic.Dispatch(obj)
        if _belongs(int(app.Hwnd), win["hwnd"]):
            return app
    except (AttributeError, pywintypes.com_error):
        pass
    table = pythoncom.GetRunningObjectTable()
    ctx = pythoncom.CreateBindCtx(0)
    for moniker in table.EnumRunning():
        try:
            name = moniker.GetDisplayName(ctx, None).replace("/", "\\").split("\\")[-1]
            if not name or not _title_matches(name, win["title"]):
                continue
            obj = table.GetObject(moniker).QueryInterface(pythoncom.IID_IDispatch)
            app = dynamic.Dispatch(obj).Application
            if _belongs(int(app.Hwnd), win["hwnd"]):
                return app
        except (AttributeError, pywintypes.com_error):
            continue
    raise ValueError(_UNAVAILABLE)


def _title_matches(name, title):
    title = title.strip(" *").casefold()
    name = name.strip().casefold()
    return bool(
        name and (title == name or title.startswith((name + " -", name + "* -", name + " * -")))
    )


def _identity(app, win, host):
    book = app.ActiveWorkbook
    sheet = app.ActiveSheet
    view = int(app.ActiveWindow.Hwnd)
    if (
        not _belongs(view, win["hwnd"])
        or not _belongs(int(app.Hwnd), win["hwnd"])
        or not _title_matches(book.Name, win["title"])
        or sheet.Parent.FullName != book.FullName
        or not any(int(book.Windows.Item(i).Hwnd) == view for i in range(1, book.Windows.Count + 1))
    ):
        raise ValueError(_CHANGED)
    pid = win32process.GetWindowThreadProcessId(view)[1]
    if pid != win["pid"] and not launcher._running_image(launcher._spec(host), pid):
        raise ValueError(_CHANGED)
    if book.ReadOnly or sheet.ProtectContents or not app.ScreenUpdating:
        raise ValueError("当前工作表只读、受保护或未开启界面刷新，未开始上色")
    return SheetIdentity(
        win["hwnd"], win["pid"], host, view, book.FullName, sheet.Name, int(sheet.Index)
    )


@contextmanager
def _session(win):
    pythoncom.CoInitialize()
    try:
        host = _host(win)
        app = _running(win, host)
        identity = _identity(app, win, host)
        yield app, identity
    except (AttributeError, TypeError, pywintypes.com_error, pywintypes.error) as exc:
        raise ValueError("当前表格接口没有返回可靠结果，已停止，未另建文件") from exc
    finally:
        pythoncom.CoUninitialize()


def _inspect(win):
    with _session(win) as (_, identity):
        return identity


def _address(x, y, w, h):
    return f"{column(x)}{y}:{column(x + w - 1)}{y + h - 1}"


def _blank(app, area):
    if (
        area.MergeCells not in (False, 0)
        or area.Interior.ColorIndex != -4142
        or area.Interior.Pattern != -4142
        or app.WorksheetFunction.CountA(area) != 0
    ):
        raise ValueError(_NOT_BLANK)


def _layout(app, grid, check):
    sheet = app.ActiveSheet
    view = app.ActiveWindow.VisibleRange
    width, height = float(view.Width), float(view.Height)
    x0, y0 = int(view.Column), int(view.Row)
    w, h = grid.width, grid.height
    if sheet.Shapes.Count:
        raise ValueError(_NOT_BLANK)
    used = sheet.UsedRange
    empty = used.Address == "$A$1" and app.WorksheetFunction.CountA(used) == 0
    if empty:
        _blank(app, used)
        first = sheet.Range(_address(x0, y0, 1, 1))
        unit = min(31, width * 0.83 / w, height * 0.88 / h)
        if unit < 4 or first.Width <= 0 or first.Height <= 0:
            raise ValueError("当前窗口容纳不了指定画布，未修改表格")
        x = x0 + int((width - unit * w) / (2 * first.Width))
        y = y0 + int((height - unit * h) / (2 * first.Height))
    else:
        if w >= view.Columns.Count or h >= view.Rows.Count:
            raise ValueError(_NOT_BLANK)
        x, y = x0, y0
    area = sheet.Range(_address(x, y, w, h))
    _blank(app, area)
    check()
    if empty:
        area.ColumnWidth = max(0.5, round(unit * first.ColumnWidth / first.Width, 2))
        check()
        area.RowHeight = min(float(area.Width) / w, height * 0.91 / h)
    return x, y


def _runs(row, x, y):
    for ink, seq in groupby(row):
        count = sum(1 for _ in seq)
        yield _address(x, y, count, 1), _rgb(ink)
        x += count


def _paint(io, win, expected, grid, stopped, report):
    with _session(win) as (app, identity):
        if expected != identity:
            raise ValueError(_CHANGED)
        sheet = app.ActiveSheet

        def check():
            if stopped():
                raise InterruptedError
            current = io.window_info(identity.root)
            if (
                current.get("pid") != identity.pid
                or not _belongs(identity.view, identity.root)
                or int(app.ActiveWindow.Hwnd) != identity.view
                or app.ActiveWorkbook.FullName != identity.file
                or app.ActiveSheet.Name != identity.sheet
                or int(app.ActiveSheet.Index) != identity.index
            ):
                raise ValueError(_CHANGED)
            if not presentation.visibility(io, current):
                raise ValueError("原表格已被遮挡或最小化，剩余填色已停止")
            if stopped():
                raise InterruptedError

        check()
        start = time.perf_counter()
        x, y = _layout(app, grid, check)
        completed = 0
        # Do not spend five seconds animating already-verified rows. COM
        # write and readback latency still bounds how fast painting can run.
        tick = min(0.035, 0.55 / grid.height)
        for offset, row in enumerate(grid.pixels):
            row_at = time.perf_counter()
            check()
            _blank(app, sheet.Range(_address(x, y + offset, grid.width, 1)))
            for address, color in _runs(row, x, y + offset):
                fill = sheet.Range(address).Interior
                if stopped():
                    raise InterruptedError
                fill.Color = color
                if fill.Color != color or fill.Pattern != 1:
                    raise ValueError("工作表上色结果与预期不符，已保留原窗口停止后续操作")
            completed += 1
            report(completed, grid.height)
            while (remain := tick - (time.perf_counter() - row_at)) > 0:
                if stopped():
                    raise InterruptedError
                time.sleep(min(0.022, remain))
        check()
        return {
            "host": identity.host,
            "in_place": True,
            "saved": False,
            "verified_rows": completed,
            "columns": grid.width,
            "verified_cells": completed * grid.width,
            "colors": len({ink for row in grid.pixels for ink in row}),
            "area": _address(x, y, grid.width, grid.height),
            "painting_ms": round(1000 * (time.perf_counter() - start)),
        }


async def paint_current(turn, number, subject):
    r = turn.runtime
    turn.check()
    if not r.armed or r.screen.allowed is not None:
        raise ProtocolFailure("本轮没有开启真实工作簿操作")
    if getattr(turn, "art_done", False):
        raise ProtocolFailure("已下发绘图操作，不会重复执行")
    win = turn.windows.get(number)
    turn.identity(win, False)
    host = await asyncio.to_thread(_host, win)
    turn.check()
    await turn.confirm("在已打开的" + host + "中上色")
    turn.presentation_pending = True
    await turn.present_selected(win)
    turn.first_action = turn.first_action or time.perf_counter()
    identity = await asyncio.to_thread(_inspect, win)
    turn.check()
    turn.art_request = subject + "\n用户本轮原话优先：" + (turn.text or getattr(turn, "transcript", ""))
    grid, started = await art.design(turn, subject, live_cells=True)
    planned = time.perf_counter()
    turn.check()
    await r.before_action(turn)
    loop = asyncio.get_running_loop()
    abort = threading.Event()

    def stopped():
        return r.worker_stopped(turn, abort)

    def report(step, total):
        if not stopped() and not loop.is_closed():
            loop.call_soon_threadsafe(
                lambda: (
                    None
                    if abort.is_set() or turn.generation != r.generation or r.fence.is_set()
                    else r.notify("progress", f"正在原表上色 · {step}/{total}")
                )
            )

    turn.art_done = True
    try:
        receipt = await asyncio.to_thread(_paint, r.io, win, identity, grid, stopped, report)
    except ValueError as exc:
        raise ProtocolFailure(str(exc)) from exc
    finally:
        abort.set()
    turn.check()
    turn.verified = time.perf_counter()
    turn.paint_receipt = dict(receipt, design_ms=round(1000 * (planned - started)))
    turn.paint_target = (identity.root, identity.pid)
    turn.target = r.io.window_info(win["hwnd"])
    turn.result = {
        "mode": "desktop",
        "summary": f"已在当前 {host} 的 {receipt['area']} 逐行上色，核对了 {receipt['verified_cells']} 个单元格，尚未保存。",
    }
    return turn.result["summary"]
