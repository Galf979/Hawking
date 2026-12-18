"""Desktop bookkeeping for evaluations.

Every window that existed before a scenario, and every later window of a process that
owned one, belongs to the user and is kept out of the agent's reach. Only windows that a
scenario opens may receive input.
"""

import asyncio
import ctypes
import os
import subprocess
import time
from pathlib import Path

import win32con
import win32gui
import win32process

_k32 = ctypes.windll.kernel32
# Shared hosts own windows for many apps. Their old windows stay excluded by handle,
# but a new window they create for a scenario (an Explorer folder, a UWP frame) is allowed.
SHARED_HOSTS = {"explorer.exe", "applicationframehost.exe"}
# Apps that reopen the user's own earlier session (tabs, folders) in any new window.
SESSION_RESTORE = {"notepad.exe", "code.exe"}
EDGE = next(
    (
        p
        for p in (
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
            / "Microsoft/Edge/Application/msedge.exe",
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft/Edge/Application/msedge.exe",
        )
        if p.exists()
    ),
    None,
)


def exe_name(pid):
    handle = _k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = ctypes.c_ulong(len(buf))
        if _k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value).lower()
        return ""
    finally:
        _k32.CloseHandle(handle)


def top_windows(visible_only=False):
    """All top-level windows: hwnd -> (pid, title, class)."""
    found = {}

    def visit(hwnd, _):
        if not visible_only or win32gui.IsWindowVisible(hwnd):
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            found[hwnd] = (pid, win32gui.GetWindowText(hwnd), win32gui.GetClassName(hwnd))
        return True

    win32gui.EnumWindows(visit, None)
    return found


class Guard:
    """Keeps the user's windows in the runtime's live exclusion set."""

    def __init__(self):
        self.baseline = top_windows()
        self.protected = {
            pid for pid, _, _ in self.baseline.values() if exe_name(pid) not in SHARED_HOSTS
        }
        self.scenario_pids = set()
        self.excluded = None
        self._task = None
        self._names = {}
        self.session_windows = set()  # windows of session-restoring apps hidden from the model

    def attach(self, excluded):
        self.excluded = excluded
        excluded.update(self.baseline)
        self.sweep()
        self._task = asyncio.ensure_future(self._watch())

    def adopt(self, pid):
        """A process the scenario launched. Never protected, even if it reused a user PID."""
        self.scenario_pids.add(pid)
        self.protected.discard(pid)

    def sweep(self):
        if self.excluded is None:
            return
        for hwnd, (pid, _, _) in top_windows().items():
            if hwnd in self.excluded:
                continue
            if pid in self.protected:
                self.excluded.add(hwnd)
                continue
            if pid not in self.scenario_pids:
                name = self._names.get(pid)
                if name is None:
                    name = self._names[pid] = exe_name(pid)
                if name in SESSION_RESTORE:
                    # A stray double-click on a .txt starts Notepad with the user's own tabs:
                    # such a window is never observed, whoever started it.
                    self.excluded.add(hwnd)
                    self.session_windows.add(hwnd)

    async def _watch(self):
        while True:
            self.sweep()
            await asyncio.sleep(0.05)

    def close(self):
        if self._task:
            self._task.cancel()


def find_window(before, match, timeout=20.0):
    """Wait for a new visible top-level window that satisfies match(pid, title, cls, exe)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for hwnd, (pid, title, cls) in top_windows(visible_only=True).items():
            if hwnd in before or not title:
                continue
            if match(pid, title, cls, exe_name(pid)):
                return hwnd, pid
        time.sleep(0.15)
    raise TimeoutError("测试应用窗口没有出现")


def launch(argv, match, timeout=20.0):
    """Start a program and return (hwnd, pid, process) of its new window."""
    before = set(top_windows())
    proc = subprocess.Popen(argv, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
    hwnd, pid = find_window(before, match, timeout)
    return hwnd, pid, proc


def settle(hwnd, rect=None):
    """Place a scenario window without activating it, fully inside its display.

    Moving a window to a monitor with another DPI makes the app rescale itself
    (WM_DPICHANGED), which pushed Edge 370 px below the screen. Place it twice:
    the second move happens on the target monitor and keeps the size.
    """
    if rect:
        x, y, w, h = rect
        for _ in range(2):
            win32gui.SetWindowPos(
                hwnd, 0, x, y, w, h, win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE
            )
            time.sleep(0.4)


def kill(pid):
    subprocess.run(
        ["taskkill", "/F", "/T", "/PID", str(pid)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )


def close_window(hwnd):
    try:
        win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
    except Exception:
        pass


def pids_of(exe):
    exe = exe.lower()
    return {pid for pid in win32process.EnumProcesses() if pid and exe_name(pid) == exe}


_uia = None


def uia():
    global _uia
    if _uia is None:
        import comtypes.client

        lib = comtypes.client.GetModule("UIAutomationCore.dll")
        _uia = (
            lib,
            comtypes.client.CreateObject(
                "{ff48dba4-60ef-4201-aa87-54103eef594e}", interface=lib.IUIAutomation
            ),
        )
    return _uia


def uia_name(hwnd, automation_id):
    """Name of the first descendant with the given AutomationId, or None."""
    lib, auto = uia()
    root = auto.ElementFromHandle(hwnd)
    cond = auto.CreatePropertyCondition(lib.UIA_AutomationIdPropertyId, automation_id)
    found = root.FindFirst(lib.TreeScope_Descendants, cond)
    return found.CurrentName if found else None


_QUICK_ACCESS = "shell:::{679f85cb-0220-4080-b29b-5540cc05aab6}"
_REMOVE_VERBS = ("从列表中删除", "从“快速访问”中删除", "Remove from Quick access", "Remove from list")


def forget_quick_access(root):
    """Drop the Quick Access entries (recent files, frequent folders) that point into `root`.

    Test runs open files and folders there; Explorer then lists them in the user's Quick
    Access, and the model once double-clicked a stale "归档" shortcut there. Only entries
    under `root` are touched. Explorer refills the list, so it runs a few rounds.
    """
    import pythoncom
    import win32com.client

    prefix = str(root).rstrip("\\").casefold()
    pythoncom.CoInitialize()
    try:
        shell = win32com.client.Dispatch("Shell.Application")
        for _ in range(12):
            mine = [
                item
                for item in shell.Namespace(_QUICK_ACCESS).Items()
                if str(item.Path).casefold().startswith(prefix)
            ]
            if not mine:
                return
            for item in mine:
                for verb in item.Verbs():
                    if any(str(verb.Name).startswith(name) for name in _REMOVE_VERBS):
                        verb.DoIt()
                        break
            time.sleep(0.5)
    except Exception:  # noqa: BLE001 - housekeeping must never fail a run
        pass
    finally:
        pythoncom.CoUninitialize()
