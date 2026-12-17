"""A bounded Windows workspace operation. Never send a key chord or toggle windows."""

import asyncio
import ctypes
import time
from ctypes import wintypes as W
from dataclasses import dataclass

import pywintypes
import win32api
import win32con as C
import win32gui as gui
import win32process

from . import window_ops
from .native import _bind, _dwm, _physical, _user

_minimize = _bind(_user, "ShowWindowAsync", W.BOOL, W.HWND, ctypes.c_int)
_shell = _bind(_user, "GetShellWindow", W.HWND)
_ERRORS = (ValueError, pywintypes.error, OSError, RuntimeError)
_SHELL_CLASSES = {"WorkerW", "Progman", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}

_SCOPE = """只根据用户最新原话判断窗口操作的范围。不会实际控制电脑。仅返回 JSON {"scope":"all_only|all_then_more|subset|other"}。
all_only 表示用户明确要求露出整个桌面或最小化所有应用窗口，没有要求保留任何特定可见窗口，不关闭软件，无其他操作。
all_then_more 表示要求同样的全局收起，之后还要做别的任务。限定窗口、排除部分应用、保留某窗口显示都选 subset。
说明、提问、假设、否定指令、要求关闭或还原、证据不足均选 other。绝不能从过去的指令扩大本轮权限。"""


async def authorize(turn):
    """Check a broad voice request independently of any stale window names or earlier replies."""
    from .planner import request_json

    turn.check()
    request = turn.text or getattr(turn, "transcript", "")
    if not request:
        raise ValueError("缺少本轮操作范围，未收起任何窗口。")
    if turn.runtime.screen.allowed is not None or (
        not turn.runtime.enhance and not getattr(turn, "qwen_only", False)
    ):
        # In isolated runs only the pre-authorized HWND/PID set can be touched.
        # With enhancement off, the realtime tool choice remains the only model call.
        return False
    data = await request_json(_SCOPE, {"latest": request}, None, limit=36, seconds=3)
    turn.check()
    if data.get("scope") not in ("all_only", "all_then_more"):
        turn.control.rejected.add("show_desktop")
        raise ValueError("没有确认本轮要求收起全部窗口，请只操作用户指定的窗口编号。")
    return data["scope"] == "all_only"


@dataclass(frozen=True)
class Report:
    total: int
    minimized: int
    remaining: int
    missing: int
    desktop_visible: bool
    scoped: bool

    @property
    def verified(self):
        return (
            self.total == self.minimized
            and not self.remaining
            and not self.missing
            and self.desktop_visible
            and not self.scoped
        )

    def facts(self):
        return dict(
            total=self.total,
            minimized=self.minimized,
            remaining=self.remaining,
            missing=self.missing,
            desktop_visible=self.desktop_visible,
            scoped=self.scoped,
        )

    def summary(self):
        if self.verified:
            if not self.total:
                return "桌面已经可见，没有需要收起的窗口。"
            return f"已显示桌面，{self.minimized} 个窗口已最小化，仍保持打开。"
        if self.scoped:
            return f"已最小化测试范围内 {self.minimized}/{self.total} 个窗口，未操作其他窗口。"
        details = []
        if self.remaining:
            details.append(f"还有 {self.remaining} 个窗口未收起")
        if self.missing:
            details.append(f"{self.missing} 个原窗口无法核对")
        if not self.desktop_visible:
            details.append("桌面仍有遮挡")
        return f"已核实 {self.minimized}/{self.total} 个窗口最小化。" + "，".join(details) + "。"


def _handles(allowed):
    if allowed is not None:
        return list(allowed)
    handles = []
    gui.EnumWindows(lambda h, _: handles.append(h) or True, None)
    return handles


def inventory(io, excluded, allowed):
    """Freeze ordinary visible main windows, independent of the model's truncated display list."""
    targets = {}
    skipped = 0
    for h in _handles(allowed):
        try:
            if (
                h in excluded
                or not gui.IsWindowVisible(h)
                or gui.IsIconic(h)
                or gui.GetAncestor(h, C.GA_ROOT) != h
                or gui.GetWindow(h, C.GW_OWNER)
                or gui.GetClassName(h) in _SHELL_CLASSES
                or gui.GetWindowLong(h, C.GWL_EXSTYLE) & (C.WS_EX_TOOLWINDOW | C.WS_EX_NOACTIVATE)
            ):
                continue
            cloaked = ctypes.c_ulong()
            if _dwm(h, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0 and cloaked.value:
                continue
            w = io.window_info(h)
            if not w or not w.get("title") or (allowed is not None and allowed.get(h) != w.get("pid")):
                continue
            _, _, width, height = io.window_rect(h)
            if width < 48 or height < 24:
                continue
            if not gui.GetWindowLong(h, C.GWL_STYLE) & C.WS_MINIMIZEBOX:
                skipped += 1
                continue
            targets[h] = window_ops._identify(w)
        except _ERRORS:
            skipped += 1
    return targets, skipped


@_physical()
def desktop_visible(io, excluded):
    """Check ownership of work-area sample points without capturing or storing any pixels."""
    try:
        shell = _shell()
        if not shell:
            return False
        pid = win32process.GetWindowThreadProcessId(shell)[1]
        monitors = win32api.EnumDisplayMonitors()
        if not monitors:
            return False
        for monitor, _, _ in monitors:
            x, y, right, bottom = win32api.GetMonitorInfo(monitor)["Work"]
            hits = 0
            for i in (1, 3, 5):
                for j in (1, 3, 5):
                    h = io.window_at(x + (right - x) * i // 6, y + (bottom - y) * j // 6)
                    if h in excluded:
                        continue
                    if (
                        not h
                        or gui.GetClassName(h) not in ("WorkerW", "Progman")
                        or win32process.GetWindowThreadProcessId(h)[1] != pid
                    ):
                        return False
                    hits += 1
            if hits < 7:
                return False
        return True
    except _ERRORS:
        return False


def _same(io, ident):
    try:
        return window_ops._identify(io.window_info(ident.hwnd)) == ident
    except _ERRORS:
        return False


def _read(io, targets, excluded, allowed):
    current, skipped = inventory(io, excluded, allowed)
    minimized = missing = 0
    for h, ident in targets.items():
        if not _same(io, ident):
            missing += 1
        elif gui.IsIconic(h):
            minimized += 1
    visible = allowed is None and desktop_visible(io, excluded)
    return Report(
        len(targets), minimized, len(current) + skipped, missing, visible, allowed is not None
    )


def _send_once(io, targets, stale):
    for h, ident in targets.items():
        if stale():
            raise InterruptedError("用户已打断")
        try:
            if _same(io, ident) and not gui.IsIconic(h) and not stale():
                _minimize(h, C.SW_MINIMIZE)
        except _ERRORS:
            continue


async def reveal(turn):
    """Bind a single target set. Verify twice. Never sweep up a new window on retry."""
    r = turn.runtime
    excluded = set(r.screen.excluded)
    allowed = r.screen.allowed
    if allowed is not None:
        allowed = dict(allowed)

    def stale():
        return (
            not r.armed
            or r.generation != turn.generation
            or (hasattr(turn, "outdated_action") and turn.outdated_action())
            or r.fence.is_set()
            or r.hold_until > time.monotonic()
        )

    turn.check()
    targets, _ = await asyncio.to_thread(inventory, r.io, excluded, allowed)
    await r.before_action(turn)
    turn.check()
    turn.first_action = turn.first_action or time.perf_counter()
    await asyncio.to_thread(_send_once, r.io, targets, stale)
    turn.check()
    deadline = time.monotonic() + 1.65
    previous = None
    while True:
        turn.check()
        report = await asyncio.to_thread(_read, r.io, targets, excluded, allowed)
        turn.check()
        settled = report.minimized + report.missing == report.total
        if report == previous and (
            report.verified or (settled and (report.scoped or report.remaining))
        ):
            return report
        if time.monotonic() >= deadline:
            return report
        previous = report
        await asyncio.sleep(0.065)
