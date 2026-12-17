"""Resolve application names to installed GUI entry points and verify the resulting windows."""

import asyncio
import ctypes as ct
import os
import re
import subprocess
import time
import uuid
import winreg
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

import pythoncom
import pywintypes
import win32api as api
import win32con
import win32con as C
import win32file
import win32gui as gui
import win32process
from win32com.shell import shell, shellcon

from .contract import contains_key
from .desktop_screen import protected
from .native import _query_exe, _restore


@dataclass(frozen=True)
class _App:
    name: str
    images: tuple[str, ...]
    aliases: tuple[str, ...] = ()
    vendor: str = "Microsoft"
    system: str = ""
    tray: bool = False


_APPS = (
    _App(
        "微信",
        ("Weixin.exe", "WeChat.exe"),
        ("WeChat", "Weixin", "We Chat", "Wei Xin", "腾讯微信", "电脑版微信", "微信电脑版", "微信PC版"),
        "Tencent",
        tray=True,
    ),
    _App("企业微信", ("WXWork.exe",), ("WeCom", "WXWork"), "Tencent", tray=True),
    _App("记事本", ("notepad.exe",), ("Notepad", "Windows 记事本"), system="System32/notepad.exe"),
    _App(
        "计算器",
        ("CalculatorApp.exe", "Calculator.exe", "calc.exe"),
        ("Calculator", "Calc"),
        system="System32/calc.exe",
    ),
    _App(
        "画图",
        ("mspaint.exe", "PaintApp.exe"),
        ("Paint", "MSPaint", "画图工具", "画图软件", "系统画图", "Windows画图", "Windows 画图"),
        system="System32/mspaint.exe",
    ),
    _App(
        "截图工具",
        ("SnippingTool.exe",),
        ("Snipping Tool", "截图", "系统截图"),
        system="System32/SnippingTool.exe",
    ),
    _App(
        "文件资源管理器",
        ("explorer.exe",),
        ("文件管理器", "资源管理器", "Explorer", "File Explorer"),
        system="explorer.exe",
    ),
    _App("Word", ("WINWORD.EXE",), ("Microsoft Word", "微软Word", "WinWord", "Word文档")),
    _App("Excel", ("EXCEL.EXE",), ("Microsoft Excel", "微软Excel", "Excel表格")),
    _App("PowerPoint", ("POWERPNT.EXE",), ("Microsoft PowerPoint", "PPT", "幻灯片")),
    _App(
        "WPS",
        ("wps.exe", "wpscenter.exe"),
        ("WPS Office", "WPS文字", "金山文档", "WPS文档"),
        "Kingsoft",
    ),
    _App("WPS表格", ("et.exe",), ("金山表格",), "Kingsoft"),
    _App("WPS演示", ("wpp.exe",), ("金山演示",), "Kingsoft"),
    _App("QQ", ("QQ.exe",), ("腾讯QQ",), "Tencent", tray=True),
    _App("飞书", ("Feishu.exe", "Lark.exe"), ("Feishu", "Lark"), "Feishu", tray=True),
    _App("钉钉", ("DingTalk.exe",), ("DingTalk",), "DingTalk", tray=True),
)
_ALIASES = {s.casefold(): app for app in _APPS for s in (app.name, *app.aliases)}
_PRIVATE = re.compile(
    r"登录|登陆|扫码|二维码|验证|密码|授权|账号安全|凭证|密钥|安装向导|卸载|"
    r"sign[ -]?in|log[ -]?in|password|credential|authentication|security check|unlock|verification",
    re.I,
)
_VENDORS = {
    "Tencent": ("tencent", "腾讯"),
    "Kingsoft": ("kingsoft", "金山"),
    "Microsoft": ("microsoft", "微软"),
    "Feishu": ("bytedance", "lark", "feishu", "字节跳动", "飞书"),
    "DingTalk": ("dingtalk", "alibaba", "钉钉", "阿里巴巴"),
}
_LOCKS = {}
_RECENT = {}
_STORE_PACKAGES = {
    "记事本": "Microsoft.WindowsNotepad",
    "计算器": "Microsoft.WindowsCalculator",
    "画图": "Microsoft.Paint",
    "截图工具": "Microsoft.ScreenSketch",
}
# WPS retains this registry namespace across releases. InstallRoot already
# contains the active build number, even when old builds remain on disk.
_WPS_COMMON = r"Software\Kingsoft\Office\6.0\Common"
_WPS_COMPONENTS = {"WPS表格", "WPS演示"}


def app_aliases():
    return tuple(s for app in _APPS for s in (app.name, *app.aliases))


def _spec(name):
    if not isinstance(name, str) or not name.isprintable() or len(name) > 72:
        raise ValueError("请使用不含路径、参数或命令的应用名称")
    app = _ALIASES.get(" ".join(name.split()).casefold())
    if not app:
        raise ValueError("未识别受支持的应用名，请先手动打开，再按窗口选择")
    return app


def canonical_name(name):
    return _spec(name).name


def _reg(key, value=""):
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | view) as h:
                    raw, kind = winreg.QueryValueEx(h, value)
            except OSError:
                continue
            if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) and raw:
                yield Path(api.ExpandEnvironmentStrings(raw.strip().strip('"')))


def _shortcut(link):
    """Read existing .lnk metadata only, without resolving or executing shell content."""
    initialized = False
    try:
        pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
        initialized = True
    except pywintypes.com_error as exc:
        if exc.hresult != -2147417850:  # RPC_E_CHANGED_MODE: use the current COM apartment.
            return None
    try:
        obj = pythoncom.CoCreateInstance(
            shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLink
        )
        obj.QueryInterface(pythoncom.IID_IPersistFile).Load(str(link), 0)
        flags = obj.QueryInterface(shell.IID_IShellLinkDataList).GetFlags()
        if (
            flags & (shellcon.SLDF_RUNAS_USER | shellcon.SLDF_RUN_WITH_SHIMLAYER)
            or obj.GetArguments().strip()
        ):
            return None
        target = obj.GetPath(shell.SLGP_RAWPATH)[0]
        return Path(api.ExpandEnvironmentStrings(target)) if target else None
    except (OSError, pywintypes.com_error):
        return None
    finally:
        if initialized:
            pythoncom.CoUninitialize()


def _links(app):
    names = {s.casefold() for s in (app.name, *app.aliases)}
    for directory, recursive in (
        (shellcon.CSIDL_COMMON_PROGRAMS, True),
        (shellcon.CSIDL_PROGRAMS, True),
        (shellcon.CSIDL_COMMON_DESKTOPDIRECTORY, False),
        (shellcon.CSIDL_DESKTOPDIRECTORY, False),
    ):
        try:
            folder = Path(shell.SHGetFolderPath(0, directory, None, 0))
            if not _local(folder):
                continue
            links = folder.rglob("*.lnk") if recursive else folder.glob("*.lnk")
            for link in links:
                if link.stem.casefold() in names and not link.is_symlink():
                    if target := _shortcut(link):
                        yield target
        except (OSError, pywintypes.com_error):
            continue


def _candidates(app):
    if app.system:
        yield Path(os.environ["SystemRoot"]) / app.system
    if app.name in _STORE_PACKAGES and os.environ.get("LOCALAPPDATA"):
        win_apps = Path(os.environ["LOCALAPPDATA"]) / "Microsoft" / "WindowsApps"
        for image in app.images:
            yield win_apps / image
    if app.vendor == "Kingsoft":
        for root in _reg(_WPS_COMMON, "InstallRoot"):
            folder = root if root.name.casefold() == "office6" else root / "office6"
            yield folder / app.images[0]
        # Unified WPS registers all three App Paths as wps.exe. Resolve the
        # requested component beside the host, never launch the host as et.exe.
        if app.name in _WPS_COMPONENTS:
            for image in (*app.images, "wps.exe"):
                for host in _reg(rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{image}"):
                    if host.name.casefold() == "wps.exe" and host.parent.name.casefold() == "office6":
                        yield host.with_name(app.images[0])
    for image in app.images:
        if app.vendor == "Tencent":
            for folder in _reg(rf"Software\Tencent\{Path(image).stem}", "InstallPath"):
                yield folder / image
        yield from _reg(rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{image}")
        for folder in _reg(
            rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{Path(image).stem}",
            "InstallLocation",
        ):
            yield folder / image
    yield from _links(app)
    for var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        if not os.environ.get(var):
            continue
        folder = Path(os.environ[var])
        for image in app.images:
            if app.vendor == "Tencent":
                for parent in (folder / "Tencent", folder):
                    yield parent / Path(image).stem / image
            elif app.vendor == "Microsoft" and not app.system:
                yield folder / "Microsoft Office" / "root" / "Office16" / image
            elif app.vendor == "Kingsoft":
                yield folder / "Kingsoft" / "WPS Office" / "office6" / image


def _local(path):
    return (
        path.is_absolute()
        and len(path.drive) == 2
        and ":" not in str(path)[2:]
        and win32file.GetDriveType(path.anchor) == C.DRIVE_FIXED
    )


class _File(ct.Structure):
    _fields_ = [
        ("size", ct.c_uint32),
        ("path", ct.c_wchar_p),
        ("file", ct.c_void_p),
        ("subject", ct.c_void_p),
    ]


class _Trust(ct.Structure):
    _fields_ = [
        ("size", ct.c_uint32),
        ("policy", ct.c_void_p),
        ("sip", ct.c_void_p),
        ("ui", ct.c_uint32),
        ("revocation", ct.c_uint32),
        ("choice", ct.c_uint32),
        ("info", ct.c_void_p),
        ("action", ct.c_uint32),
        ("state", ct.c_void_p),
        ("url", ct.c_wchar_p),
        ("flags", ct.c_uint32),
        ("context", ct.c_uint32),
        ("settings", ct.c_void_p),
    ]


def _signed(path):
    # Authenticode, local cache only. No revocation download or trust decision UI.
    action = ct.create_string_buffer(uuid.UUID("00aac56b-cd44-11d0-8cc2-00c04fc295ee").bytes_le)
    info = _File(ct.sizeof(_File), str(path))
    request = _Trust(size=ct.sizeof(_Trust), ui=2, choice=1, info=ct.addressof(info), flags=0x1010)
    verify = ct.WinDLL("wintrust").WinVerifyTrust
    verify.argtypes = [ct.c_void_p, ct.c_void_p, ct.c_void_p]
    verify.restype = ct.c_long
    return verify(-1, ct.byref(action), ct.byref(request)) == 0


@lru_cache(maxsize=80)
def _vendor(path, size, mtime, file_id):
    translations = api.GetFileVersionInfo(str(path), r"\VarFileInfo\Translation")
    for lang, charset in translations:
        base = rf"\StringFileInfo\{lang:04x}{charset:04x}"
        original = api.GetFileVersionInfo(str(path), base + r"\OriginalFilename")
        if (
            original
            and original.lower().endswith(".exe")
            and Path(original).name.casefold() != path.name.casefold()
        ):
            # Kingsoft ships the signed WPS Office host under this public name.
            # Do not relax the renamed-executable check for any other binary.
            if not (
                path.name.casefold() == "wps.exe"
                and original.casefold() == "wps_host.exe"
                and api.GetFileVersionInfo(str(path), base + r"\ProductName") == "WPS Office"
                and api.GetFileVersionInfo(str(path), base + r"\InternalName") == "wps_host"
            ):
                return ""
        name = api.GetFileVersionInfo(str(path), base + r"\CompanyName")
        if name and _signed(path):
            return name.casefold()
    return ""


def _verified_store_alias(path, app):
    """Authenticate a Windows 11 AppExecutionAlias (IO_REPARSE_TAG_APPEXECLINK) without resolving."""
    package = _STORE_PACKAGES.get(app.name)
    local_app = os.environ.get("LOCALAPPDATA")
    prog_files = os.environ.get("ProgramFiles")
    if not package or not local_app or not prog_files:
        return None
    alias_dir = Path(local_app) / "Microsoft" / "WindowsApps"
    if path.parent != alias_dir or path.name.casefold() not in {n.casefold() for n in app.images}:
        return None
    attrs = api.GetFileAttributes(str(path))
    if attrs == -1 or not (attrs & C.FILE_ATTRIBUTE_REPARSE_POINT):
        return None
    handle = win32file.CreateFile(
        str(path),
        0,
        win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE,
        None,
        win32con.OPEN_EXISTING,
        win32file.FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    try:
        raw = win32file.DeviceIoControl(handle, 0x000900A8, None, 4096)  # FSCTL_GET_REPARSE_POINT
    finally:
        handle.Close()
    if len(raw) < 16 or int.from_bytes(raw[:4], "little") != 0x8000001B:
        return None
    fields = [s for s in raw[12:].decode("utf-16-le", errors="ignore").split("\x00") if s]
    if len(fields) < 3:
        return None
    family, _, target_str = fields[0], fields[1], fields[2]
    if family.casefold() != f"{package}_8wekyb3d8bbwe".casefold():
        return None
    target = Path(target_str)
    windows_apps = Path(prog_files) / "WindowsApps"
    if not target.is_relative_to(windows_apps) or target.name.casefold() not in {
        n.casefold() for n in app.images
    }:
        return None
    return path


def _verified(path, app):
    """Require a local executable of the right family. Never launch an arbitrary shortcut."""
    try:
        if not _local(path):
            return None
        if app.name in _STORE_PACKAGES:
            with_alias = _verified_store_alias(path, app)
            if with_alias is not None:
                return with_alias
        path = path.resolve(strict=True)
        if (
            not _local(path)
            or not path.is_file()
            or path.name.casefold() not in {n.casefold() for n in app.images}
        ):
            return None
        if app.system and path == Path(os.environ["SystemRoot"]) / app.system:
            return path
        info = path.stat()
        vendor = _vendor(path, info.st_size, info.st_mtime_ns, info.st_ino)
        if not any(v in vendor for v in _VENDORS[app.vendor]):
            return None
        return path
    except (OSError, pywintypes.error, ValueError, RuntimeError):
        return None


class Unavailable(ValueError):
    """No program has been handed a launch request yet."""


def resolve_application(name):
    app = _spec(name)
    checked = set()
    for path in _candidates(app):
        if path not in checked:
            checked.add(path)
            if found := _verified(path, app):
                return found
    raise Unavailable(f"未找到{app.name}的直接入口，可用 find_app 查询其他入口")


def _image(pid):
    try:
        process = api.OpenProcess(C.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        try:
            length = ct.c_ulong(32768)
            buf = ct.create_unicode_buffer(length.value)
            if _query_exe(int(process), 0, buf, ct.byref(length)):
                return Path(buf.value)
        finally:
            process.Close()
    except pywintypes.error:
        pass
    return None


def _running_image(app, pid):
    path = _image(pid)
    if not path:
        return False
    # The Windows 11 launcher and the running packaged application can differ.
    # Check the protected package path for identity only, never execute it directly.
    package = _STORE_PACKAGES.get(app.name)
    if (
        package
        and os.environ.get("ProgramFiles")
        and path.name.casefold() in {n.casefold() for n in app.images}
    ):
        parts = Path(os.environ["ProgramFiles"]) / "WindowsApps"
        if path.is_relative_to(parts):
            folder = path.relative_to(parts).parts[0]
            if re.fullmatch(
                re.escape(package) + r"_[\d.]+_(?:x64|x86|arm64)__8wekyb3d8bbwe", folder, re.I
            ):
                return True
    return bool(_verified(path, app))


def _matches(app, win):
    image = win.get("exe", "").casefold()
    if image == "wps.exe" and app.name in _WPS_COMPONENTS:
        # et.exe / wpp.exe can hand the window to the multi-tab WPS host.
        # Authenticate the actual PID as that host; never expand launchable images.
        title = win.get("title", "")
        other = (
            r"WPS\s*演示|\.pptx?\b|\.dps\b" if app.name == "WPS表格" else r"WPS\s*表格|\.xlsx?\b|\.et\b"
        )
        if re.search(r"WPS\s*文字|\.docx?\b|\.wps\b|\.pdf\b|" + other, title, re.I):
            return False
        app = replace(app, images=("wps.exe",))
    if image == "applicationframehost.exe" and app.name == "计算器":
        pids = set()
        gui.EnumChildWindows(
            win["hwnd"],
            lambda h, _: pids.add(win32process.GetWindowThreadProcessId(h)[1]) or True,
            None,
        )
        return any(_running_image(app, p) for p in pids)
    if image not in {s.casefold() for s in app.images}:
        return False
    if not _running_image(app, win["pid"]):
        return False
    if app.name == "文件资源管理器":
        return gui.GetClassName(win["hwnd"]) in ("CabinetWClass", "ExploreWClass")
    return True


class OpenedLimited(ValueError):
    """The application is visible, but the signed-in workspace is not verified."""


def _find(app, io):
    minimized = None
    for win in io.windows():
        h = win["hwnd"]
        try:
            if not _matches(app, win):
                continue
            if not gui.IsWindowVisible(h) or gui.GetAncestor(h, C.GA_ROOT) != h:
                continue
            kind = gui.GetClassName(h)
            title = win["title"]
            if protected(win) or contains_key(title) or _PRIVATE.search(title + " " + kind):
                raise ValueError(f"{app.name}需要登录或安全验证，请手动处理")
            if not gui.IsWindowEnabled(h):
                raise ValueError(f"{app.name}已打开，正在等待对话框处理")
            if "splash" in kind.casefold():
                continue
            if gui.IsIconic(h):
                minimized = win
                continue
            _, _, width, height = io.window_rect(h)
            if width < 140 or height < 80:
                continue
            if (
                app.name in ("微信", "企业微信")
                and width < 420 * ct.windll.user32.GetDpiForWindow(ct.c_void_p(h)) / 96
            ):
                raise OpenedLimited(f"{app.name}窗口已打开，尚未确认登录。请在应用内查看。")
            current = io.window_info(h)
            if current == win:
                return win, False
        except (OSError, pywintypes.error):
            continue
    return minimized, bool(minimized)


def _launch(path):
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = C.SW_SHOWNOACTIVATE
    is_alias = bool(
        os.environ.get("LOCALAPPDATA")
        and path.parent == Path(os.environ["LOCALAPPDATA"]) / "Microsoft" / "WindowsApps"
    )
    workdir = os.environ.get("SystemRoot") if is_alias else str(path.parent)
    try:
        return subprocess.Popen(
            [str(path)], executable=str(path), startupinfo=startup, cwd=workdir, shell=False
        )
    except OSError as exc:
        raise ValueError("Windows 未能直接启动应用，未尝试提权或运行脚本") from exc


async def open_application(name, io, cancelled=lambda: False, *, timeout=6.0):  # noqa: ASYNC109
    """Use the existing window, restore it without activation, or ask its installed EXE once."""
    app = _spec(name)

    def check():
        if cancelled():
            raise InterruptedError("启动已取消")

    check()
    async with _LOCKS.setdefault(app.name, asyncio.Lock()):
        check()
        win, iconic = await asyncio.to_thread(_find, app, io)
        check()
        if not win and time.monotonic() - _RECENT.get(app.name, -100) > 10:
            path = await asyncio.to_thread(resolve_application, name)
            check()
            # A window may have appeared while we were inspecting the Start menu.
            win, iconic = await asyncio.to_thread(_find, app, io)
            check()
            if not win:
                _launch(path)
                _RECENT[app.name] = time.monotonic()
        if win and not iconic:
            return win
        if iconic:
            if io.window_info(win["hwnd"]) != win:
                raise ValueError("窗口发生变化，已取消还原")
            check()
            _restore(win["hwnd"], C.SW_SHOWNOACTIVATE)
        deadline = time.monotonic() + timeout
        while True:
            check()
            win, iconic = await asyncio.to_thread(_find, app, io)
            check()
            if win and not iconic:
                return win
            if time.monotonic() >= deadline:
                reason = "，可能仍在托盘，请手动展开" if app.tray else "，请先检查应用窗口"
                raise ValueError(f"暂未确认{app.name}显示主窗口{reason}，未重复启动")
            await asyncio.sleep(0.12)
