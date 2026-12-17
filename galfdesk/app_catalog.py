"""An in-memory index of verified local GUI shortcuts, never a shell command parser."""

import asyncio
import ctypes
import os
import re
import threading
import time
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path
from xml.etree import ElementTree

import pythoncom
import pywintypes
import win32api as api
import win32con as C
import win32gui as gui
import win32process
from win32com.shell import shell, shellcon

from . import launcher
from .background import _birth
from .contract import contains_key
from .desktop_screen import SHELL, protected
from .native import _dwm

_FOLDERS = (
    (shellcon.CSIDL_DESKTOPDIRECTORY, True),
    (shellcon.CSIDL_COMMON_DESKTOPDIRECTORY, True),
    (shellcon.CSIDL_PROGRAMS, False),
    (shellcon.CSIDL_COMMON_PROGRAMS, False),
)
_ERRORS = (OSError, pywintypes.error, pywintypes.com_error, ValueError, RuntimeError)
_LABEL = re.compile(r"[\w][\w .()+（）·！!-]{0,71}")
_DENY = re.compile(
    r"终端|脚本|命令|管理工具|控制面板|系统工具|注册表|远程|提权|安装|卸载|更新器|升级器|"
    r"保密|密钥|密码|银行|钱包|支付|安全中心|身份验证|凭据|证书管理|"
    r"password|passkey|credential|authenticator|keychain|keepass|bitwarden|lastpass|"
    r"wallet|banking|remote.?desktop|anydesk|teamviewer|powershell|terminal|shell|"
    r"install|unins|setup|updat(?:e|er)|upgrade|bootstrap|elevat|script|"
    r"\b(?:cmd|pwsh|mshta|rundll32|regsvr32|runas|msiexec|mmc|wt|wsl|bash|"
    r"regedit|regedt32|taskmgr|control|explorer|conhost|systemsettings|certutil|"
    r"mstsc|netplwiz|schtasks|cscript|wscript|putty|pythonw?[\d.]*|node|javaw?|"
    r"rubyw?|perl|lua|php|git|ssh|sudo|autohotkey\w*|autoit\w*)\b",
    re.I,
)


def _safe(text):
    return not (contains_key(text) or _DENY.search(text) or launcher._PRIVATE.search(text))


def _name(value):
    if not isinstance(value, str) or not value.isprintable():
        return ""
    value = value.strip()
    if (
        not _LABEL.fullmatch(value)
        or not _safe(value)
        or re.search(r"\s-\S|[.](?:exe|com|cmd|bat|ps1|lnk|url|vbs|js|msi|hta)$", value, re.I)
    ):
        return ""
    return value.casefold()


def _regular(path):
    """Avoid UNC paths and reparse points, including redirected parent directories."""
    if not launcher._local(path) or ".." in path.parts:
        return False
    for part in reversed((path, *path.parents)):
        if api.GetFileAttributes(str(part)) & C.FILE_ATTRIBUTE_REPARSE_POINT:
            return False
    return True


def _links():
    for csidl, desktop in _FOLDERS:
        try:
            root = Path(shell.SHGetFolderPath(0, csidl, None, 0))
            if not _regular(root):
                continue
        except _ERRORS:
            continue
        pending = [root]
        while pending:
            try:
                with os.scandir(pending.pop()) as entries:
                    for entry in entries:
                        if entry.name.casefold().endswith(".lnk"):
                            yield Path(entry.path), desktop
                        elif not desktop and entry.is_dir(follow_symlinks=False):
                            child = Path(entry.path)
                            if _regular(child):
                                pending.append(child)
            except _ERRORS:
                continue


def _gui_header(stream):
    # Read just the DOS and PE headers. A GUI executable has subsystem 2 and is not a DLL.
    dos = stream.read(64)
    if len(dos) != 64 or dos[:2] != b"MZ":
        return False
    offset = int.from_bytes(dos[60:64], "little")
    if not 64 <= offset <= 1_048_576:
        return False
    stream.seek(offset)
    header = stream.read(94)
    return (
        len(header) == 94
        and header[:4] == b"PE\0\0"
        and int.from_bytes(header[20:22], "little") >= 70
        and int.from_bytes(header[22:24], "little") & 0x2002 == 2
        and header[24:26] in (b"\x0b\x01", b"\x0b\x02")
        and header[92:94] == b"\x02\0"
    )


def _ordinary_manifest(data):
    try:
        root = ElementTree.fromstring(data)
    except (ElementTree.ParseError, ValueError, LookupError):
        return False
    found = False
    for node in root.iter():
        tag = node.tag.rsplit("}", 1)[-1]
        if tag == "requestedExecutionLevel":
            if node.get("level") != "asInvoker" or node.get("uiAccess", "false").lower() != "false":
                return False
            found = True
        if tag == "autoElevate" and (node.text or "").strip().lower() != "false":
            return False
    return found


@lru_cache(maxsize=384)
def _trusted(path, fingerprint):
    if not launcher._vendor(path, *fingerprint):
        return False
    with path.open("rb") as stream:
        if not _gui_header(stream):
            return False
    # LOAD_LIBRARY_AS_DATAFILE_EXCLUSIVE | LOAD_LIBRARY_AS_IMAGE_RESOURCE.
    # Access the process manifest as data only, without executing any code.
    handle = api.LoadLibraryEx(str(path), 0, 0x40 | 0x20)
    try:
        return _ordinary_manifest(api.LoadResource(handle, 24, 1))
    finally:
        api.FreeLibrary(handle)


def _fingerprint(path):
    info = path.stat()
    return info.st_size, info.st_mtime_ns, info.st_ino


def _shortcut(link):
    """Inspect raw metadata only, without Resolve, shell execution or argument expansion."""
    initialized = False
    try:
        pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
        initialized = True
    except pywintypes.com_error as exc:
        if exc.hresult != -2147417850:
            raise
    try:
        obj = pythoncom.CoCreateInstance(
            shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLink
        )
        obj.QueryInterface(pythoncom.IID_IPersistFile).Load(str(link), 0)
        flags = obj.QueryInterface(shell.IID_IShellLinkDataList).GetFlags()
        if flags & (
            shellcon.SLDF_RUNAS_USER
            | shellcon.SLDF_RUN_WITH_SHIMLAYER
            | shellcon.SLDF_HAS_DARWINID
            | shellcon.SLDF_RUN_IN_SEPARATE
        ):
            return None
        raw = obj.GetPath(shell.SLGP_RAWPATH)[0]
        args = obj.GetArguments()
        if not raw or (not args and flags & shellcon.SLDF_HAS_ARGS):
            return None
        return Path(api.ExpandEnvironmentStrings(raw)), args
    finally:
        if initialized:
            pythoncom.CoUninitialize()


def _icon_target(path, args, fingerprint):
    """Only recognize exact vendor desktop markers. Never forward arguments."""
    image = path.name.casefold()
    if image in {"chrome.exe", "msedge.exe"} and args == "--source-shortcut-location=desktop":
        from . import system_browser

        return system_browser._verified(path, image)
    if (
        image == "ksolaunch.exe"
        and args == "/prometheus /fromksolaunch /from=desktop_shortcut"
        and launcher._vendor(path, *fingerprint) == "zhuhai kingsoft office software co.,ltd"
    ):
        target = launcher.resolve_application("WPS")
        if (
            target.name.casefold() == "wps.exe"
            and path.parent in target.parents
            and _regular(target)
            and _trusted(target, _fingerprint(target))
        ):
            return target
    return None


@dataclass(frozen=True, slots=True)
class _Entry:
    name: str
    desktop: bool
    target: Path
    fingerprint: tuple
    direct: bool = True
    icon: tuple = ()


def _read(link, desktop):
    if not _regular(link) or not link.is_file():
        return None
    shortcut = _shortcut(link)
    if not shortcut:
        return None
    path, args = shortcut
    if (
        (args and not desktop)
        or path.suffix.casefold() != ".exe"
        or not _regular(path)
        or not path.is_file()
        or SHELL.fullmatch(path.name)
        or not _safe(path.stem)
        or protected({"exe": path.name})
    ):
        return None
    fingerprint = _fingerprint(path)
    if not _trusted(path, fingerprint):
        return None
    if args:
        target = _icon_target(path, args, fingerprint)
        if target is None:
            return None
        return _Entry(link.stem, desktop, target, _fingerprint(target), False, (path, fingerprint))
    return _Entry(link.stem, desktop, path, fingerprint)


def _scan(only=""):
    index = {}
    for link, desktop in _links():
        key = _name(link.stem)
        if not key or (only and key != only):
            continue
        try:
            row = _read(link, desktop)
        except _ERRORS:
            row = None
        if not row and not desktop:
            continue
        # A rejected or different same-name shortcut must not silently redirect a click.
        if key in index:
            old = index[key]
            if not old or not row or (row.target, row.fingerprint) != (old.target, old.fingerprint):
                index[key] = None
                continue
            row = replace(old if old.desktop else row, direct=old.direct or row.direct)
        index[key] = row
    return {key: row for key, row in index.items() if row}


def _find(entry, io):
    """Read window details only after matching the installed process image."""
    target = entry.target
    try:
        same_file = _fingerprint(target) == entry.fingerprint
    except OSError:
        same_file = False
    if not same_file:
        raise ValueError("应用文件已变更，请刷新程序目录")
    candidates = []
    images = {}

    def collect(hwnd, _):
        try:
            if not gui.IsWindowVisible(hwnd) or gui.GetAncestor(hwnd, C.GA_ROOT) != hwnd:
                return True
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if pid not in images:
                images[pid] = launcher._image(pid)
            if images[pid] == target:
                candidates.append((hwnd, pid))
        except _ERRORS:
            pass
        return True

    gui.EnumWindows(collect, None)
    candidates.sort(key=lambda pair: pair[0] != getattr(io, "target", 0))
    minimized = None
    for h, pid in candidates:
        try:
            born = _birth(pid)
            cloaked = ctypes.c_ulong()
            if _dwm(h, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0 and cloaked.value:
                continue
            if gui.GetWindow(h, C.GW_OWNER) or gui.GetWindowLong(h, C.GWL_EXSTYLE) & (
                C.WS_EX_TOOLWINDOW | C.WS_EX_NOACTIVATE
            ):
                continue
            if "splash" in gui.GetClassName(h).casefold():
                continue
            win = io.window_info(h)
            if (
                win.get("hwnd") != h
                or win.get("pid") != pid
                or win.get("exe", "").casefold() != target.name.casefold()
                or win32process.GetWindowThreadProcessId(h)[1] != pid
                or _birth(pid) != born
                or launcher._image(pid) != target
            ):
                continue
            title = win.get("title", "")
            if (
                not gui.IsWindowEnabled(h)
                or protected(win)
                or contains_key(title)
                or launcher._PRIVATE.search(title)
            ):
                raise launcher.OpenedLimited("目标应用正在等待验证或对话框处理，请手动确认")
            if gui.IsIconic(h):
                minimized = minimized or win
            elif title and gui.IsWindowVisible(h):
                _, _, width, height = io.window_rect(h)
                if width >= 140 and height >= 80 and io.window_info(h) == win:
                    return win, False
        except (OSError, pywintypes.error):
            continue
    return minimized, bool(minimized)


def _score(label, term):
    if not term or label == term:
        return 4
    compact = re.sub(r"[\W_]", "", label)
    words = re.sub(r"[\W_]", "", term)
    if not compact or not words:
        return 0
    if compact == words:
        return 3
    if words in compact or (len(compact) >= 2 and compact in words):
        return 2
    ratio = SequenceMatcher(None, compact, words).ratio()
    return ratio if ratio >= 0.72 else 0


class Catalog:
    """Thread-safe snapshots. Never persist paths, names or window contents."""

    def __init__(self):
        self._lock = threading.Lock()
        self._loading = threading.Lock()
        self._entries = None
        self._refreshed = 0.0
        self._recent = {}

    def refresh(self):
        self._snapshot(force=True)

    def _snapshot(self, force=False):
        if not force and self._entries is not None and time.monotonic() - self._refreshed < 300:
            return self._entries
        with self._loading:
            if force or self._entries is None or time.monotonic() - self._refreshed >= 300:
                self._entries = _scan()
                self._refreshed = time.monotonic()
            return self._entries

    def _search(self, query, limit, desktop):
        if (
            not isinstance(query, str)
            or len(query) > 160
            or not query.isprintable()
            or contains_key(query)
            or type(limit) is not int
            or limit < 1
        ):
            return []
        term = query.strip().casefold()
        if not term and not desktop:
            return []
        scores = [
            (-score, key, row.name)
            for key, row in self._snapshot().items()
            if (row.desktop if desktop else row.direct) and (score := _score(key, term))
        ]
        return [name for _, _, name in sorted(scores)[: min(limit, 32)]]

    def search(self, query, limit=8):
        return self._search(query, limit, False)

    def desktop_names(self, query="", limit=24):
        return self._search(query, limit, True)

    def _resolve(self, key, desktop):
        row = self._snapshot().get(key)
        if not row or not (row.desktop if desktop else row.direct):
            raise ValueError("未找到唯一且已验证的应用，请使用完整的应用名")
        return row

    @staticmethod
    def _recheck(key, row):
        if _scan(key).get(key) != row:
            raise ValueError("快捷方式或程序已变化，请刷新后重新选择")

    async def open(self, name, io, cancelled=lambda: False, *, click=None):
        """Only a unique exact label can authorize a launch. Never retry a dispatch."""

        def check():
            if cancelled():
                raise InterruptedError("启动已取消")

        check()
        key = _name(name)
        if not key:
            raise ValueError("请只提供完整的应用名称")
        row = await asyncio.to_thread(self._resolve, key, click is not None)
        check()
        try:
            await asyncio.to_thread(self._recheck, key, row)
        except ValueError:
            await asyncio.to_thread(self.refresh)
            raise ValueError("应用入口已变化，已刷新本机目录，请重新核对目标") from None
        check()
        win, minimized = await asyncio.to_thread(_find, row, io)
        check()
        if win and not minimized:
            return win
        if minimized:
            if io.window_info(win["hwnd"]) != win:
                raise ValueError("应用窗口已变化，未还原")
            check()
            launcher._restore(win["hwnd"], C.SW_SHOWNOACTIVATE)
        else:
            with self._lock:
                now = time.monotonic()
                dispatch = now - self._recent.get(row.target, -100) > 10
                if dispatch:
                    self._recent[row.target] = now
            if dispatch:
                try:
                    if click is not None:
                        await click()
                    else:
                        launcher._launch(row.target)
                except ValueError:
                    # Icon validation and CreateProcess rejection precede delivery.
                    # An uncertain receipt (InterruptedError) keeps the fence.
                    with self._lock:
                        if self._recent.get(row.target) == now:
                            self._recent.pop(row.target)
                    raise
        deadline = time.monotonic() + 6
        while True:
            check()
            win, minimized = await asyncio.to_thread(_find, row, io)
            check()
            if win and not minimized:
                return win
            if time.monotonic() >= deadline:
                raise ValueError("尚未核实应用主窗口，未重复启动")
            await asyncio.sleep(0.12)
