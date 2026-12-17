"""Find approved shortcuts on Explorer's desktop and invoke their open action once.

The caller authorizes the target application through the launcher catalog. A name,
a screen coordinate or a matching icon in a regular Explorer folder is not authority.
"""

import hashlib
import re
import stat
from ctypes import wintypes as W
from pathlib import Path

import pywintypes
import win32con as C
import win32gui as gui
import win32process
from win32com.shell import shell, shellcon

from . import accessibility as a
from .background import _birth
from .launcher import _local
from .native import NativeDesktop, _at, _bind, _user

_shell = _bind(_user, "GetShellWindow", W.HWND)
_find = _bind(_user, "FindWindowExW", W.HWND, W.HWND, W.HWND, W.LPCWSTR, W.LPCWSTR)
_monitor = _bind(_user, "MonitorFromPoint", W.HANDLE, W.POINT, W.DWORD)
_CHANGED = "桌面应用图标已变化或被遮挡，未执行打开"
_UNSAFE_NAME = re.compile(r'[\\/:*?"<>|]|^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)', re.I)


def _name(raw):
    if type(raw) is not str or not raw.isprintable() or len(raw) > 240 or _UNSAFE_NAME.search(raw):
        return ""
    stem = raw[:-4] if raw.casefold().endswith(".lnk") else raw
    return stem if stem and stem.strip(" .") == stem and not stem.casefold().endswith(".lnk") else ""


def _files(names):
    """Stat only exact approved names, without enumerating other desktop contents."""
    candidates = {stem.casefold(): stem for text in names if (stem := _name(text))}
    if not candidates:
        return {}
    folders = set()
    for folder in (shellcon.CSIDL_DESKTOPDIRECTORY, shellcon.CSIDL_COMMON_DESKTOPDIRECTORY):
        path = Path(shell.SHGetFolderPath(0, folder, None, 0))
        if not _local(path):
            return {}
        folders.add(path)
    allowed = {}
    for key, stem in candidates.items():
        matches = []
        for folder in folders:
            link = folder / (stem + ".lnk")
            try:
                info = link.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            attrs = info.st_file_attributes
            if not stat.S_ISREG(info.st_mode) or attrs & (
                stat.FILE_ATTRIBUTE_REPARSE_POINT
                | stat.FILE_ATTRIBUTE_HIDDEN
                | stat.FILE_ATTRIBUTE_SYSTEM
                | stat.FILE_ATTRIBUTE_OFFLINE
            ):
                matches.append(None)
                continue
            matches.append((info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size))
        if len(matches) == 1 and matches[0]:
            allowed[key] = (stem, matches[0])
    return allowed


def _desktop():
    """Only a shell-owned Progman or WorkerW directly hosting the desktop view."""
    shell_hwnd = _shell()
    if not shell_hwnd:
        return None
    info = NativeDesktop.window_info(shell_hwnd)
    pid = info.get("pid")
    if not pid or info.get("exe", "").casefold() != "explorer.exe":
        return None
    roots = {shell_hwnd}
    worker = 0
    for _ in range(128):
        worker = _find(0, worker, "WorkerW", None)
        if not worker:
            break
        if win32process.GetWindowThreadProcessId(worker)[1] == pid:
            roots.add(worker)
    found = []
    for root in roots:
        if gui.GetClassName(root) not in ("Progman", "WorkerW"):
            continue
        view = _find(root, 0, "SHELLDLL_DefView", None)
        if not view:
            continue
        listing = _find(view, 0, "SysListView32", None)
        if not listing or gui.GetAncestor(listing, C.GA_ROOT) != root:
            continue
        if all(
            gui.IsWindowVisible(h)
            and gui.IsWindowEnabled(h)
            and win32process.GetWindowThreadProcessId(h)[1] == pid
            for h in (root, view, listing)
        ):
            found.append((root, listing, pid))
    if len(found) != 1:
        return None
    return (*found[0], _birth(pid).timestamp())


def _matches(api, lib, listing, names):
    """Ask UIA for *only* the named items, never for an inventory of personal files."""
    root = api.ElementFromHandle(listing)
    if (
        not root
        or root.CurrentNativeWindowHandle != listing
        or root.CurrentClassName != "SysListView32"
    ):
        raise ValueError(_CHANGED)
    terms = [
        api.CreatePropertyConditionEx(lib.UIA_NamePropertyId, label, 1)  # IgnoreCase
        for stem, _ in names.values()
        for label in (stem, stem + ".lnk")
    ]
    while len(terms) > 1:
        terms = [
            api.CreateOrCondition(terms[i], terms[i + 1]) if i + 1 < len(terms) else terms[i]
            for i in range(0, len(terms), 2)
        ]
    condition = api.CreateAndCondition(
        api.CreatePropertyCondition(lib.UIA_ControlTypePropertyId, lib.UIA_ListItemControlTypeId),
        terms[0],
    )
    matches = root.FindAll(lib.TreeScope_Children, condition)
    return [matches.GetElement(i) for i in range(matches.Length)]


def _point(node, pid):
    if (
        node.CurrentProcessId != pid
        or node.CurrentIsPassword
        or node.CurrentIsOffscreen
        or not node.CurrentIsEnabled
    ):
        return None
    b = node.CurrentBoundingRectangle
    w, h = b.right - b.left, b.bottom - b.top
    if w < 8 or h < 8:
        return None
    # Aim inside the image, away from the editable caption.
    return (b.left + w // 2, b.top + h // 3)


def _layers(xy):
    # Keep only an opaque fingerprint of the native hit window(s). Do not
    # inspect another app's UIA tree, caption or pixels when it covers an icon.
    x, y = xy
    if not _monitor(W.POINT(x, y), 0):  # MONITOR_DEFAULTTONULL, including gaps between displays
        return (None,)
    return tuple(
        _at(W.POINT(x + dx, y + dy)) for dx, dy in ((0, 0), (-3, -3), (3, -3), (-3, 3), (3, 3))
    )


def _hits_item(api, node, pid, point):
    # Desktop icons can overlap even inside the very same list view.
    hit = api.ElementFromPoint(W.POINT(*point))
    for _ in range(4):
        if not hit or hit.CurrentProcessId != pid or hit.CurrentIsPassword or hit.CurrentIsOffscreen:
            return False
        if api.CompareElements(hit, node):
            return True
        if hit.CurrentNativeWindowHandle:
            return False
        hit = api.RawViewWalker.GetParentElement(hit)
    return False


def _open_action(node, lib):
    # A SelectionItem pattern is insufficient: it merely selects the shortcut.
    invoke = a._pattern(node, lib, "Invoke")
    if invoke:
        return invoke.Invoke
    legacy = a._pattern(node, lib, "LegacyIAccessible")
    if legacy and (legacy.CurrentDefaultAction or "").casefold().strip() in {"open", "打开"}:
        return legacy.DoDefaultAction
    return None


def _check(cancelled):
    if cancelled():
        raise InterruptedError("已停止打开桌面应用")


def _open_shortcut(name, identity, cancelled):
    """Explorer may advertise Invoke for a covered item but return E_FAIL.

    Resolve only the already approved desktop .lnk and ask Windows to perform its
    Open verb. No shell text, model-selected arguments or click-through input.
    """
    from .app_catalog import _scan as catalog_scan

    key = name.casefold()
    row = catalog_scan(key).get(key)
    if not row or not row.desktop or _files([name]) != {key: (name, identity)}:
        raise ValueError(_CHANGED)
    for folder in (shellcon.CSIDL_DESKTOPDIRECTORY, shellcon.CSIDL_COMMON_DESKTOPDIRECTORY):
        link = Path(shell.SHGetFolderPath(0, folder, None, 0)) / (name + ".lnk")
        try:
            info = link.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        if (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size) != identity:
            raise ValueError(_CHANGED)
        _check(cancelled)
        try:
            shell.ShellExecuteEx(
                fMask=shellcon.SEE_MASK_FLAG_NO_UI | shellcon.SEE_MASK_NO_CONSOLE,
                lpVerb="open",
                lpFile=str(link),
                nShow=C.SW_SHOWNORMAL,
            )
        except (OSError, pywintypes.error) as exc:
            raise ValueError("Windows 没有接受这个桌面快捷方式") from exc
        return
    raise ValueError(_CHANGED)


def _scan(api, lib, names, expected, cancelled, include_covered):
    _check(cancelled)
    valid = _files(names)
    desktop = _desktop() if valid else None
    if not desktop:
        if expected is not None:
            raise ValueError(_CHANGED)
        return []
    root, listing, pid, _ = desktop
    items = {}
    for node in _matches(api, lib, listing, valid):
        if node.CurrentProcessId != pid or node.CurrentIsPassword:
            continue
        key = _name(node.CurrentName).casefold()
        if key in valid:
            items.setdefault(key, []).append(node)
    result = []
    for key, nodes in items.items():
        if len(nodes) != 1:
            continue
        node = nodes[0]
        point = _point(node, pid)
        runtime_id = tuple(node.GetRuntimeId() or ())
        if not point or not runtime_id:
            continue
        layers = _layers(point)
        covered = any(h != listing for h in layers)
        if not all(layers) or (covered and not include_covered):
            continue
        if not covered and not _hits_item(api, node, pid, point):
            continue
        name, identity = valid[key]
        evidence = (desktop, identity, key, runtime_id, layers)
        identifier = hashlib.blake2s(repr(evidence).encode(), digest_size=12).hexdigest()
        icon = dict(name=name, hwnd=root, x=point[0], y=point[1], id=identifier)
        if covered:
            icon["covered"] = True
        action = _open_action(node, lib)
        if not action:
            continue
        if expected is None:
            result.append(icon)
            continue
        if expected.get("covered", False) is not covered or any(
            expected.get(k) != v for k, v in icon.items()
        ):
            raise ValueError(_CHANGED)
        _check(cancelled)
        if (
            _files([name]) != valid
            or _desktop() != desktop
            or tuple(node.GetRuntimeId() or ()) != runtime_id
            or _name(node.CurrentName).casefold() != key
            or _point(node, pid) != point
            or _layers(point) != layers
            or (not covered and not _hits_item(api, node, pid, point))
        ):
            raise ValueError(_CHANGED)
        _check(cancelled)
        if covered:
            _open_shortcut(name, identity, cancelled)
        else:
            a._deliver(action)
        return None
    if expected is not None:
        raise ValueError(_CHANGED)
    return result


def find(names: list[str], *, include_covered=False) -> list[dict]:
    """Exact desktop shortcuts; covered semantic targets require explicit opt-in."""
    if not names:
        return []
    try:
        return a._query(_scan, names, None, lambda: False, include_covered is True)
    except (*a._UI_ERROR, pywintypes.error, pywintypes.com_error):
        return []


def invoke(icon, cancelled=lambda: False) -> None:
    """Re-resolve a previously returned icon and request its default open action once."""
    _check(cancelled)
    if not isinstance(icon, dict) or not _name(icon.get("name")):
        raise ValueError(_CHANGED)
    try:
        a._query(_scan, [icon["name"]], dict(icon), cancelled, icon.get("covered") is True)
    except InterruptedError:
        raise
    except (*a._UI_ERROR, pywintypes.error, pywintypes.com_error) as exc:
        raise ValueError(_CHANGED) from exc
