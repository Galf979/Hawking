"""Read-only UIA statistics for one existing Chrome or Edge window.

No startup, navigation, screenshot, model request, input or focus change.
Only aggregate counts and flags may reach stdout or the optional new JSON report.
"""

import argparse
import json
import sys
from pathlib import Path

import pywintypes
import win32con as C
import win32file
import win32gui as gui

from galfdesk import accessibility, system_browser
from galfdesk.native import NativeDesktop


def _frame(hwnd):
    # UIA is never queried on unverified, hidden, minimized or sensitive windows.
    win = NativeDesktop.window_info(hwnd)
    if not win or any(term in win["title"] for term in ("无痕", "隐私浏览", "访客模式")):
        return None
    identity = system_browser._identity(win)
    if not identity:
        return None
    return (win, identity)


def _first_browser():
    handles = []

    def candidate(hwnd, _):
        try:
            if gui.IsWindowVisible(hwnd) and gui.GetClassName(hwnd) == "Chrome_WidgetWin_1":
                handles.append(hwnd)
        except pywintypes.error:
            pass
        return True

    gui.EnumWindows(candidate, None)
    for hwnd in handles:
        try:
            frame = _frame(hwnd)
        except (pywintypes.error, OSError, ValueError):
            continue
        if frame:
            return frame
    return None


def _counts(api, library, hwnd, pid, rect):
    """Count the bounded UIA metadata tree without requesting names, values, or page text."""
    root, kinds = accessibility._snapshot(api, library, hwnd)
    if root.CachedProcessId != pid:
        raise ValueError("目标窗口已变化")
    counts = dict(controls=0, in_document=0, hyperlink=0, button=0, edit=0)
    roles = (*accessibility._LABELED, *accessibility._INPUTS, "Canvas", "DataItem")
    for path in accessibility._walk(root, kinds):
        node, role = path[-1]
        if role not in roles or accessibility._center(node.CachedBoundingRectangle, rect) is None:
            continue
        counts["controls"] += 1
        if any(kind == "Document" for _, kind in path[:-1]):
            counts["in_document"] += 1
        if role in ("Hyperlink", "Button", "Edit"):
            counts[role.lower()] += 1
    return counts


def audit():
    result = dict(
        ok=False,
        window_found=False,
        is_zoomed=False,
        controls=0,
        in_document=0,
        hyperlink=0,
        button=0,
        edit=0,
    )
    try:
        frame = _first_browser()
        if frame is None:
            return result
        result["window_found"] = True
        win, _ = frame
        hwnd = win["hwnd"]
        rect = NativeDesktop.window_rect(hwnd)
        zoomed = gui.GetWindowPlacement(hwnd)[1] == C.SW_SHOWMAXIMIZED
        counts = accessibility._query(_counts, hwnd, win["pid"], rect)
        # Reject a changed frame instead of inspecting another tab or window.
        if _frame(hwnd) != frame or NativeDesktop.window_rect(hwnd) != rect:
            return result
        result.update(counts, is_zoomed=zoomed, ok=counts["controls"] > 0)
    except Exception:
        # OS and provider exceptions may contain window titles, URLs or account information.
        return result
    return result


def _options(argv):
    parser = argparse.ArgumentParser(
        description="只读检查一个现有且可验证的 Chrome 或 Edge 普通窗口。"
        "不启动浏览器、不切换焦点、不截屏、不操作网页、不发送网络请求。",
        epilog="输出仅含数字与布尔值。in_document 表示网页正文中的可见控件数量。"
        "返回码 0 表示已读取控件，1 表示无合适窗口或读取失败，2 表示参数错误。",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--report", type=Path, metavar="FILE.json", help="将相同的统计结果写入一个新的本地 JSON 文件"
    )
    parser.add_argument("--click", action="store_true", help="已退役，使用此参数会直接退出")
    args = parser.parse_args(argv)
    if args.click:
        parser.error("--click 已退役。此工具只读，不会点击链接或打开网页。")
    if args.report:
        path = args.report.absolute()
        if (
            path.drive.startswith("\\")
            or ":" in str(path)[len(path.drive) :]
            or path.suffix.lower() != ".json"
            or win32file.GetDriveType(path.anchor) == C.DRIVE_REMOTE
            or path.exists()
        ):
            parser.error("请提供尚不存在的本地 .json 文件路径")
    return args


def main(argv=None):
    args = _options(argv)
    result = audit()
    payload = json.dumps(result, indent=2) + "\n"
    print(payload, end="")
    if not result["window_found"]:
        print("没有找到可检查的 Chrome 或 Edge 普通窗口。未启动浏览器。", file=sys.stderr)
    elif not result["ok"]:
        print("无法稳定读取控件。请检查窗口是否已关闭、切页或不支持辅助功能。", file=sys.stderr)
    elif not result["in_document"]:
        print("已获取窗口控件，当前没有可见的网页正文控件。", file=sys.stderr)
    if args.report:
        try:
            with args.report.open("x", encoding="utf8") as stream:
                stream.write(payload)
        except OSError:
            print("报告写入失败，未覆盖任何已有文件。", file=sys.stderr)
            return 1
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
