"""Create one fresh local XLSX and verify its window in the requested signed host."""

import asyncio
import subprocess
import time
from pathlib import Path
from uuid import uuid4

import pywintypes
import win32gui as gui
import xlsxwriter

from . import diagnostics, launcher
from .desktop_screen import protected
from .runtime import ProtocolFailure

HOSTS = ("WPS表格", "Excel")


def available_hosts():
    """Positive hints for the model. Actual dispatch always resolves the executable again."""
    ready = []
    for host in HOSTS:
        try:
            launcher.resolve_application(host)
        except (OSError, ValueError):
            continue
        ready.append(host)
    return ready


def _blank(folder):
    folder = Path(folder)
    folder.mkdir(exist_ok=True, parents=True)
    if folder.is_symlink() or not launcher._local(folder.resolve()):
        raise ValueError("无法确认工作簿输出目录为本地文件夹")
    path = folder.resolve() / f"空白工作簿-{uuid4().hex[:10]}.xlsx"
    # The model cannot supply filenames, overwrite data or introduce macros/links.
    with path.open("xb") as fp, xlsxwriter.Workbook(fp, {"in_memory": True}) as book:
        book.add_worksheet("Sheet1")
    return path


def _document_window(io, host, path):
    spec = launcher._spec(host)
    for win in io.windows():
        if path.stem.casefold() not in win["title"].casefold():
            continue
        h = win["hwnd"]
        try:
            if (
                protected(win)
                or not launcher._matches(spec, win)
                or not gui.IsWindowEnabled(h)
                or not gui.IsWindowVisible(h)
                or gui.IsIconic(h)
                or gui.GetClassName(h) == "#32770"
            ):
                continue
            _, _, w, height = io.window_rect(h)
            if w >= 160 and height >= 100 and io.window_info(h) == win:
                return win
        except (pywintypes.error, OSError):
            continue
    return None


def _open_file(turn, exe, path):
    turn.check()
    if hasattr(turn, "outdated_action") and turn.outdated_action():
        raise InterruptedError("新要求已到达，停止原操作")
    if not turn.runtime.armed:
        raise InterruptedError("已解除桌面控制")
    # Use the exact signed executable. File associations may point at another suite.
    return subprocess.Popen(
        [str(exe), str(path)], executable=str(exe), cwd=str(exe.parent), shell=False
    )


async def _wait_window(turn, host, path):
    deadline = time.monotonic() + 10
    previous = None
    while time.monotonic() < deadline:
        turn.check()
        win = await asyncio.to_thread(_document_window, turn.runtime.io, host, path)
        turn.check()
        if win and previous == win:
            return win
        previous = win
        await asyncio.sleep(0.12)
    raise ProtocolFailure(f"已生成工作簿，尚未核实{host}打开了它，未重复新建。")


async def create(turn, host):
    r = turn.runtime
    if r.screen.allowed is not None or not r.armed:
        diagnostics.record_launch(host, "blocked")
        raise ProtocolFailure("本轮未开启外部应用操作")
    if host not in HOSTS:
        raise ValueError("请指定已支持的表格应用")
    if getattr(turn, "workbook_sent", False):
        raise ValueError("本轮已创建工作簿，不能重复新建，请核对现有窗口")
    turn.check()
    await turn.confirm("用" + host + "新建空白工作簿")
    try:
        exe = await asyncio.to_thread(launcher.resolve_application, host)
    except ValueError:
        diagnostics.record_launch(host, "unavailable")
        raise
    await r.before_action(turn)
    turn.check()
    if not r.armed:
        raise ProtocolFailure("桌面操作已停止")
    turn.first_action = turn.first_action or time.perf_counter()
    turn.workbook_sent = True
    try:
        path = await asyncio.to_thread(_blank, r.art_dir)
    except (OSError, ValueError, xlsxwriter.exceptions.XlsxWriterException) as exc:
        diagnostics.record_launch(host, "blocked")
        raise ProtocolFailure("新建本地工作簿失败，未打开其他文件。") from exc
    # No shell, file association, DDE commands or model-controlled switches.
    await r.before_action(turn)
    turn.check()
    if not r.armed:
        raise ProtocolFailure("桌面操作已停止")
    try:
        await asyncio.to_thread(_open_file, turn, exe, path)
    except InterruptedError:
        raise
    except OSError as exc:
        diagnostics.record_launch(host, "unavailable")
        raise ProtocolFailure(f"工作簿已生成，Windows 未能启动{host}。") from exc
    try:
        win = await _wait_window(turn, host, path)
    except (ProtocolFailure, asyncio.CancelledError):
        diagnostics.record_launch(host, "unverified")
        raise
    turn.check()
    diagnostics.record_launch(host, "workbook_ready")
    turn.app_receipt = host
    turn.launch_receipt = {"name": host, "via": "direct"}
    turn.workbook_receipt = {"app": host, "file": path.name, "hwnd": win["hwnd"], "pid": win["pid"]}
    r.last_artifact = {"path": str(path), "verified": True, "hwnd": win["hwnd"]}
    try:
        await r.focus(turn, win)
        turn.target = win
        turn.rectangle = r.screen.rect
    except (OSError, ValueError, ProtocolFailure):
        turn.event("notice", "新工作簿已打开，尚未绑定后台控件")
    turn.check()
    return f"已用 {host} 打开一个空白工作簿。"
