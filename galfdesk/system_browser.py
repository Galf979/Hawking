"""Open a regular, installed Windows browser and verify its actual top-level window.

No automation profile, browser debugging, simulated desktop input, or shell.
A Chromium stub can hand off to an existing process or window. Check the
receiving frame, process birth time and navigation evidence before returning.
"""

import asyncio
import ctypes
import ipaddress
import os
import re
import socket
import subprocess
import time
import unicodedata
import winreg
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, urlunsplit
from weakref import WeakKeyDictionary

import pywintypes
import win32api
import win32con as C
import win32gui as gui
import win32process

from . import launcher
from .background import _birth
from .contract import contains_key
from .desktop_screen import protected
from .native import _dwm

# Executable names, expected signed version resources, and ordinary install paths.
_BROWSERS = {
    "chrome.exe": ({"google llc", "google inc.", "google inc"}, Path("Google/Chrome/Application")),
    "msedge.exe": ({"microsoft corporation"}, Path("Microsoft/Edge/Application")),
}
_LABEL = {"chrome.exe": "Google Chrome", "msedge.exe": "Microsoft Edge"}
_SPEC = {
    "chrome.exe": {
        "chrome",
        "googlechrome",
        "谷歌浏览器",
        "chrome浏览器",
        "googlechrome浏览器",
        "谷歌chrome",
        "谷歌chrome浏览器",
        "谷歌",
    },
    "msedge.exe": {
        "msedge",
        "edge",
        "microsoftedge",
        "微软浏览器",
        "edge浏览器",
        "microsoftedge浏览器",
        "微软edge",
        "微软edge浏览器",
    },
}
_DEFAULTS = {
    "",
    "默认",
    "系统",
    "浏览器",
    "系统浏览器",
    "默认浏览器",
    "系统默认浏览器",
    "网页",
    "browser",
    "default",
}
_SENSITIVE = re.compile(
    r"登录|验证码|密码|账号安全|密钥|付款|授权|选择个人资料|谁在使用|"
    r"\b(?:sign[ -]?in|login|log[ -]?in|password|passcode|credential|verification|choose a profile|inprivate|incognito)\b",
    re.I,
)
_INVALID_URL = re.compile(
    r"(?:^|[./_-])(?:local|localhost|localdomain|corp|lan|intranet|home|internal|onion|invalid|test|"
    r"metadata|signin|login|password|admin|oauth|oauth2|account|accounts|auth|sso|checkout|pay|payment)(?:[./_-]|$)",
    re.I,
)
_PRIVATE_VALUE = re.compile(
    r"(?:^|[?#&\s])(?:token|access_token|sessionid|auth|secret|api[_-]?key|password)\s*=", re.I
)
_SEARCH = "https://www.so.com/s?q="
_LOCKS = WeakKeyDictionary()
_UNCONFIRMED = WeakKeyDictionary()


def browser_hint(command):
    """Return an explicitly requested browser, never a URL or user-supplied argument."""
    if not isinstance(command, str):
        return ""
    # Only the part specifying the browser matters, not the topic being searched.
    prefix = re.split(r"搜索|查一下|搜一下|查询|https?://", command, maxsplit=1, flags=re.I)[0]
    chrome = bool(re.search(r"(?<![a-z])chrome(?![a-z])|谷歌浏览器", prefix, re.I))
    edge = bool(re.search(r"(?<![a-z])(?:ms)?edge(?![a-z])|微软浏览器", prefix, re.I))
    if chrome == edge:
        return ""
    return "chrome" if chrome else "edge"


def _choice(name):
    if not isinstance(name, str) or (name and not name.isprintable()):
        raise ValueError("仅支持 Chrome 或 Edge")
    label = name.replace(" ", "").casefold()
    if label in _DEFAULTS:
        return ""
    for image, aliases in _SPEC.items():
        if label in aliases:
            return image
    raise ValueError("请只指定 Chrome 或 Edge 浏览器名")


def _https_default():
    key = r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as h:
            name = winreg.QueryValueEx(h, "ProgId")[0].casefold()
    except (AttributeError, OSError):
        name = ""
    return "msedge.exe" if name.startswith("msedgehtm") else "chrome.exe"


def _candidates(image):
    yield from launcher._reg(rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{image}")
    for var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        if folder := os.environ.get(var):
            yield Path(folder) / _BROWSERS[image][1] / image


def _verified(path, image):
    try:
        if not path or not launcher._local(path) or path.name.casefold() != image:
            return None
        path = path.resolve(strict=True)
        if not launcher._local(path) or not path.is_file() or path.name.casefold() != image:
            return None
        info = path.stat()
        # launcher._vendor checks OriginalFilename and Authenticode, keyed by file identity.
        if launcher._vendor(path, info.st_size, info.st_mtime_ns, info.st_ino) in _BROWSERS[image][0]:
            return path
    except (OSError, pywintypes.error, ValueError, RuntimeError):
        pass
    return None


def resolve_browser(browser=""):
    """Read App Paths and standard install locations. Never execute registry command strings."""
    explicit = _choice(browser)
    order = [explicit] if explicit else list(dict.fromkeys([_https_default(), *_BROWSERS]))
    for image in order:
        for candidate in dict.fromkeys(_candidates(image)):
            if checked := _verified(candidate, image):
                return checked
    raise ValueError(f"没有找到可验证的 {_LABEL.get(explicit, 'Chrome 或 Edge')} 安装程序")


def _destination(query, url):
    if not isinstance(query, str) or not isinstance(url, str) or (query and url):
        raise ValueError("搜索词和网址请只提供一项")
    if not query and not url:
        return ""
    text = query or url
    if (
        not text.isprintable()
        or not text.strip()
        or text.startswith(("-", "/", "\\\\"))
        or contains_key(text)
        or _PRIVATE_VALUE.search(text)
    ):
        raise ValueError("请勿传入命令、路径或敏感信息")
    if query:
        term = query.strip()
        if (
            len(term) > 500
            or term.startswith(("-", "/", "\\"))
            or re.match(r"(?i)^[a-z][a-z0-9.+-]*:", term)
        ):
            raise ValueError("请只提供普通搜索词")
        return _SEARCH + quote(term, safe="")
    if len(url) > 4096 or " " in url or "\\" in url or '"' in url:
        raise ValueError("网址格式无效")
    parts = urlsplit(url)
    host = (parts.hostname or "").encode("idna").decode("ascii")
    decoded = unquote(url)
    if (
        parts.scheme != "https"
        or parts.port not in (None, 443)
        or "@" in parts.netloc
        or not re.fullmatch(r"(?:[a-z0-9][a-z0-9-]{0,62}\.)+[a-z][a-z0-9-]{1,62}", host)
        or _INVALID_URL.search(host)
        or _INVALID_URL.search(unquote(parts.path))
        or _PRIVATE_VALUE.search(decoded)
        or contains_key(decoded)
        or not decoded.isprintable()
        or "\\" in decoded
    ):
        raise ValueError("只允许公开 HTTPS 网页，不支持本地、内部或敏感地址")
    return urlunsplit(
        (
            "https",
            host,
            quote(parts.path, safe="/:%-._~!$&'()*+,;=@"),
            quote(parts.query, safe="/?:%-._~!$&'()*+,;=@"),
            quote(parts.fragment, safe="/?:%-._~!$&'()*+,;=@"),
        )
    )


async def _public(url):
    # The system proxy uses 198.18/15 for DNS aliases. Literal IP URLs never pass _destination.
    host = urlsplit(url).hostname
    try:
        async with asyncio.timeout(3):
            rows = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except (OSError, TimeoutError) as ex:
        raise ValueError("无法确认网址的公网地址") from ex
    if not rows:
        raise ValueError("网址未解析")
    for *_, endpoint in rows:
        ip = ipaddress.ip_address(endpoint[0])
        if ip in ipaddress.ip_network("198.18.0.0/15"):
            continue
        if (
            not ip.is_global
            or ip.is_reserved
            or ip.is_multicast
            or (ip.version == 6 and (ip.ipv4_mapped or ip.teredo or ip.sixtofour))
        ):
            raise ValueError("拒绝访问非公开网络地址")


def _identity(win, *, allow_minimized=False):
    """Check a real, visible browser frame, not an arbitrary window with a matching title."""
    if not isinstance(win, dict):
        return None
    h, pid = win.get("hwnd"), win.get("pid")
    image = str(win.get("exe", "")).casefold()
    title = win.get("title", "")
    if (
        image not in _BROWSERS
        or type(h) is not int
        or type(pid) is not int
        or h <= 0
        or pid <= 0
        or not isinstance(title, str)
        or not title.strip()
        or protected(win)
        or contains_key(title)
        or _SENSITIVE.search(title)
    ):
        return None
    try:
        if (
            not gui.IsWindowVisible(h)
            or (not allow_minimized and gui.IsIconic(h))
            or not gui.IsWindowEnabled(h)
            or gui.GetAncestor(h, C.GA_ROOT) != h
            or gui.GetWindow(h, C.GW_OWNER)
            or gui.GetClassName(h) != "Chrome_WidgetWin_1"
            or gui.GetWindowLong(h, C.GWL_EXSTYLE) & (C.WS_EX_TOOLWINDOW | C.WS_EX_NOACTIVATE)
            or win32process.GetWindowThreadProcessId(h)[1] != pid
        ):
            return None
        cloaked = ctypes.c_ulong()
        if _dwm(h, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0 and cloaked.value:
            return None
        if not gui.IsIconic(h):
            rect = gui.GetWindowRect(h)
            if (
                rect[2] - rect[0] < 180
                or rect[3] - rect[1] < 90
                or not win32api.MonitorFromRect(rect, C.MONITOR_DEFAULTTONULL)
            ):
                return None
        born = _birth(pid)
        path = _verified(launcher._image(pid), image)
        if path and win32process.GetWindowThreadProcessId(h)[1] == pid and _birth(pid) == born:
            return path, born
    except (ValueError, OSError, pywintypes.error):
        pass
    return None


def is_browser(win: dict) -> bool:
    return _identity(win) is not None


def _launch(path, destination, *, fresh=False):
    # Only this fixed switch is allowed. A supplied string is never a command line.
    argv = [str(path)]
    if fresh:
        argv.append("--new-window")
    if destination:
        argv.append(destination)
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = C.SW_SHOWNOACTIVATE
    try:
        return subprocess.Popen(
            argv, executable=str(path), cwd=str(path.parent), shell=False, startupinfo=startup
        )
    except OSError as ex:
        raise RuntimeError("Windows 未能启动浏览器，请检查安装状态") from ex


@dataclass(frozen=True)
class _Frame:
    win: dict
    path: Path
    birth: object
    minimized: bool

    def same_as(self, other):
        return bool(
            other
            and self.win["hwnd"] == other.win["hwnd"]
            and self.win["pid"] == other.win["pid"]
            and self.path == other.path
            and self.birth == other.birth
        )


def _read(io, win):
    identity = _identity(win, allow_minimized=True)
    if not identity:
        return None
    try:
        h = win["hwnd"]
        if h == getattr(io, "target", None) and getattr(io, "__dict__", {}).get("_created") not in (
            None,
            identity[1],
        ):
            return None
        current = io.window_info(h)
        if (
            not current
            or current.get("hwnd") != h
            or current.get("pid") != win["pid"]
            or _identity(current, allow_minimized=True) != identity
        ):
            return None
        return _Frame(dict(current), *identity, bool(gui.IsIconic(h)))
    except (ValueError, OSError, pywintypes.error):
        return None


def _snapshot(io, explicit):
    # Keep invalid handles as tombstones. A rejected or replaced HWND cannot
    # subsequently masquerade as a new, eligible window in the same launch.
    result = {}
    for win in io.windows():
        h = win.get("hwnd")
        if not h or h in result:
            continue
        exe = str(win.get("exe", "")).casefold()
        result[h] = _read(io, win) if exe in _BROWSERS and (not explicit or exe == explicit) else None
    # NativeDesktop.windows bounds its enumeration. A task may already own a
    # verified frame below that cutoff. Do not silently duplicate this window.
    bound = getattr(io, "target", 0)
    if type(bound) is int and bound > 0 and bound not in result:
        try:
            win = io.window_info(bound)
            if win.get("hwnd") == bound and (
                not explicit or str(win.get("exe")).casefold() == explicit
            ):
                result[bound] = _read(io, win)
        except (ValueError, OSError, pywintypes.error):
            result[bound] = None
    return result


def _choose(io, frames):
    bound = getattr(io, "target", None)
    if type(bound) is int and frames.get(bound):
        return frames[bound]
    active = getattr(io, "foreground", lambda: 0)()
    if type(active) is int and frames.get(active) and not frames[active].minimized:
        return frames[active]
    # EnumWindows is in Z order. Do not restore a minimized frame if a
    # non-minimized one is already available (unless it is the bound target).
    candidates = [f for f in frames.values() if f]
    return next((f for f in candidates if not f.minimized), candidates[0] if candidates else None)


async def _restore(io, frame, cancelled):
    from .window_ops import set_window_state

    await set_window_state(io, frame.win, "restore", cancelled=cancelled)
    current = await asyncio.to_thread(_read, io, frame.win)
    if not frame.same_as(current) or current.minimized:
        raise RuntimeError("未核验到原浏览器窗口恢复，未启动其他窗口")
    return current


def _normal(text):
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def _search_match(query, title):
    page = re.sub(r"\s*[-–—|]\s*(?:Google Chrome|Microsoft Edge)\s*$", "", title, flags=re.I)
    return _normal(query) in _normal(page)


def _receivers(prior, now, path, *, fresh, destination, query):
    found = []
    for h, frame in now.items():
        if not frame or frame.minimized or frame.path != path:
            continue
        title = frame.win["title"]
        if h in prior:
            if (
                fresh
                or not destination
                or not frame.same_as(prior[h])
                or title == prior[h].win["title"]
            ):
                continue
        if query and not _search_match(query, title):
            continue
        if destination == "about:blank" and not re.search(
            r"about:blank|空白页|空白页面|blank page", title, re.I
        ):
            continue
        if (
            destination.startswith("https:")
            and not query
            and re.search(
                r"^(?:新建?标签页|新标签|new tab|about:blank|空白页|正在加载|loading)(?:\s|[-–—|.]|$)",
                title,
                re.I,
            )
        ):
            continue
        found.append(frame.win)
    return found


async def open_browser(
    io,
    *,
    query="",
    url="",
    fresh=False,
    new_tab=False,
    present=False,
    browser="",
    cancelled=lambda: False,
    timeout=8.0,  # noqa: ASYNC109
):
    """Open once, then poll for evidence; never infer success from the launcher PID.

    A URL is passed to the installed browser as a single argument. Chromium
    chooses the receiving window. A changed tab title is a navigation signal,
    not proof that the browser ended on a specific URL.
    """

    def check():
        if cancelled():
            raise asyncio.CancelledError

    check()
    destination = _destination(query, url)
    if new_tab and not destination:
        destination = "about:blank"
    explicit = _choice(browser)
    loop = asyncio.get_running_loop()
    async with _LOCKS.setdefault(loop, asyncio.Lock()):
        check()
        if url:
            await _public(destination)
            check()
        prior = await asyncio.to_thread(_snapshot, io, explicit)
        check()
        selected = _choose(io, prior)
        if selected and not fresh:
            if selected.minimized:
                selected = await _restore(io, selected, cancelled)
                check()
                prior[selected.win["hwnd"]] = selected
            if not destination and present:
                # Only an explicit request to show/open the existing browser.
                # A background page task must never raise its target here.
                frame = await asyncio.to_thread(_read, io, selected.win)
                if not selected.same_as(frame) or frame.minimized:
                    raise RuntimeError("窗口已变化，没有切换到其他浏览器")
                check()
                h = frame.win["hwnd"]
                if h != io.foreground():
                    try:
                        gui.SetWindowPos(
                            h,
                            C.HWND_TOP,
                            0,
                            0,
                            0,
                            0,
                            C.SWP_NOACTIVATE | C.SWP_NOMOVE | C.SWP_NOSIZE | C.SWP_NOOWNERZORDER,
                        )
                    except pywintypes.error as error:
                        raise RuntimeError("浏览器已打开，暂时无法显示到上层") from error
                return frame.win
            if not destination:
                return selected.win
            if (
                query
                and not new_tab
                and _normal(selected.win["title"]).startswith(_normal(query) + "_360搜索")
            ):
                return selected.win
        brand = explicit or (selected.path.name.casefold() if selected else "")
        path = await asyncio.to_thread(resolve_browser, brand.removesuffix(".exe"))
        check()
        if selected and not fresh and path != selected.path:
            raise RuntimeError("已选浏览器与注册的安装路径不一致，未启动其他窗口")
        # Never replay a timed-out request merely because the model asks again.
        token = hash((path, destination, fresh))
        pending = _UNCONFIRMED.setdefault(loop, {})
        now = time.monotonic()
        for expired in [k for k, stamp in pending.items() if now - stamp > 5.0]:
            del pending[expired]
        if token in pending:
            raise RuntimeError("上一请求尚未核验，未重复打开")
        check()
        _launch(path, destination, fresh=fresh)
        pending[token] = time.monotonic()
        deadline = time.monotonic() + max(0, timeout)
        try:
            while True:
                check()
                current = await asyncio.to_thread(_snapshot, io, path.name.casefold())
                check()
                found = _receivers(
                    prior, current, path, fresh=fresh, destination=destination, query=query
                )
                if len(found) > 1:
                    raise RuntimeError("检测到多个可能的浏览器窗口，请明确选择目标窗口")
                if found:
                    pending.pop(token, None)
                    return found[0]
                if time.monotonic() >= deadline:
                    raise RuntimeError("暂未确认浏览器窗口或页面变化，未重复发起启动")
                await asyncio.sleep(0.075)
        finally:
            if token in pending:
                pending[token] = time.monotonic()
