"""Best-effort recovery if a supported app activates itself during a background action.

This never focuses the target, types into another window or changes Windows policy.
A fresh user input, a different foreground, or an identity mismatch wins immediately.
"""

import time
from dataclasses import dataclass

import pywintypes
import win32api
import win32gui

from .desktop_screen import SHELL, protected
from .native import _foreground

_ERRORS = (ValueError, OSError, pywintypes.error)


@dataclass(frozen=True)
class Previous:
    hwnd: int
    pid: int
    exe: str
    target: int
    target_pid: int
    stamp: int
    started: float


def valid(win):
    return bool(
        win
        and win.get("exe")
        and not protected(win)
        and not SHELL.fullmatch(win["exe"])
        and win32gui.IsWindowVisible(win["hwnd"])
        and win32gui.IsWindowEnabled(win["hwnd"])
        and not win32gui.IsIconic(win["hwnd"])
    )


def remember(io, target, excluded):
    try:
        prior = io.foreground()
        if not prior or not target or prior == target or prior in excluded:
            return None
        app = io.window_info(target)
        if app.get("exe", "").casefold() not in ("chrome.exe", "msedge.exe", "wxwork.exe"):
            return None
        win = io.window_info(prior)
        if not valid(win):
            return None
        return Previous(
            prior,
            win["pid"],
            win["exe"],
            target,
            app["pid"],
            win32api.GetLastInputInfo(),
            time.monotonic(),
        )
    except _ERRORS:
        return None


def give_back(io, prior, stale):
    """At most one standard Windows request. Never retry if Windows declines it."""
    if not prior or stale():
        return None
    try:
        current = io.foreground()
        # The provider can post its activation just after returning. Wait only
        # on the operator thread, and abandon this if a real input intervenes.
        for _ in range(5):
            if current != prior.hwnd or stale() or win32api.GetLastInputInfo() != prior.stamp:
                break
            time.sleep(0.008)
            current = io.foreground()
        if current == prior.hwnd:
            return None
        if current != prior.target or io.target != current or time.monotonic() - prior.started > 0.7:
            return "changed"
        old = io.window_info(prior.hwnd)
        if (
            not valid(old)
            or old.get("pid") != prior.pid
            or old.get("exe") != prior.exe
            or io.window_info(current).get("pid") != prior.target_pid
            or io.foreground() != prior.target
            or win32api.GetLastInputInfo() != prior.stamp
            or stale()
        ):
            return "changed"
        if _foreground(prior.hwnd) and io.foreground() == prior.hwnd:
            return "restored"
        return "declined"
    except _ERRORS:
        return "declined"
