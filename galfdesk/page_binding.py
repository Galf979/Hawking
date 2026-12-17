"""Read-only attachment to a running presentation page. No activation or document creation."""

import hashlib
import math
import ntpath
import re
from contextlib import contextmanager
from dataclasses import dataclass, field

import pythoncom
import pywintypes
import win32con as C
import win32gui as gui
from win32com.client import dynamic

from . import launcher, window_ops
from . import presentation as visibility
from .native import NativeDesktop

_HOSTS = {
    "powerpnt.exe": ("PowerPoint", "PowerPoint.Application"),
    "wpp.exe": ("WPS演示", "KWPP.Application"),
    "wps.exe": ("WPS演示", "KWPP.Application"),
}
_CHANGED = "演示窗口、文稿或当前页已变化，已停止操作"
_UNAVAILABLE = "不能唯一核实正在编辑的演示页，未打开或切换文稿"
_ERRORS = (
    AttributeError,
    TypeError,
    KeyError,
    OSError,
    OverflowError,
    pywintypes.com_error,
    pywintypes.error,
)


@dataclass(frozen=True, slots=True)
class PageIdentity:
    root: int
    pid: int
    created: object
    host: str
    slide_id: int
    slide_index: int
    width: float
    height: float
    count: int
    blank: bool
    document: bytes = field(repr=False)
    view: int
    view_type: int
    tid: int


def supported(win) -> bool:
    """Cheap routing hint. The context manager independently authenticates this HWND."""
    if not isinstance(win, dict) or str(win.get("exe")).casefold() not in _HOSTS:
        return False
    try:
        return bool(re.fullmatch(r"PP(?:T|\d+)?FrameClass", gui.GetClassName(win["hwnd"]), re.I))
    except _ERRORS:
        return False


def _window(win, identity=None):
    if not supported(win):
        raise ValueError(_UNAVAILABLE)
    h = win["hwnd"]
    now = NativeDesktop.window_info(h)
    root = window_ops._identify(now)
    if root.hwnd != h or root.pid != win["pid"] or root.exe != win["exe"].casefold():
        raise ValueError(_CHANGED)
    if identity is None:
        if not launcher._matches(launcher._spec(_HOSTS[root.exe][0]), now):
            raise ValueError(_UNAVAILABLE)
    elif (root.hwnd, root.pid, root.created, root.exe, root.tid) != (
        identity.root,
        identity.pid,
        identity.created,
        identity.host,
        identity.tid,
    ):
        raise ValueError(_CHANGED)
    if NativeDesktop.foreground() != h or visibility._status(NativeDesktop, h) != "active":
        raise ValueError("指定演示页不在前台或被遮挡，未切换窗口")
    return root, now["title"]


def _same(a, b):
    return a._oleobj_.QueryInterface(pythoncom.IID_IUnknown) == b._oleobj_.QueryInterface(
        pythoncom.IID_IUnknown
    )


def _path(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(_UNAVAILABLE)
    return ntpath.normcase(ntpath.normpath(value))


def _matches(name, caption):
    text = caption.strip(" *").casefold()
    name = name.strip().casefold()
    if not name:
        return False
    candidates = [name]
    for ext in (".pptx", ".ppt", ".pptm", ".dps"):
        if name.endswith(ext) and len(name) > len(ext):
            candidates.append(name[: -len(ext)])
            break
    return any(
        text == c or text.startswith((c + " -", c + "* -", c + " * -", c + " [", c + "* ["))
        for c in candidates
    )


def _unique_unsaved(app, doc, root):
    """Verify an unsaved presentation (e.g. '演示文稿1') belongs uniquely to root.hwnd."""
    target_name = doc.Name.strip().casefold()
    if not target_name:
        raise ValueError(_UNAVAILABLE)
    presentations = getattr(app, "Presentations", None)
    if presentations is not None:
        same_named = 0
        for idx in range(1, int(presentations.Count) + 1):
            item = presentations.Item(idx)
            if item.Name.strip().casefold() == target_name:
                same_named += 1
                if not _same(item, doc):
                    raise ValueError(_UNAVAILABLE)
        if same_named != 1:
            raise ValueError(_UNAVAILABLE)
    list_windows = getattr(NativeDesktop, "windows", None)
    if callable(list_windows):
        try:
            wins = (
                list_windows()
                if isinstance(NativeDesktop, type) and False
                else NativeDesktop().windows()
            )
        except TypeError:
            try:
                wins = list_windows()
            except Exception:
                wins = ()
        except Exception:
            wins = ()
        for w in wins:
            if (
                w.get("hwnd") != root.hwnd
                and str(w.get("exe", "")).casefold() in _HOSTS
                and _matches(doc.Name, w.get("title", ""))
            ):
                raise ValueError(_UNAVAILABLE)


def _unique_rot(app, doc, root=None):
    """KWPP and modern 64-bit PowerPoint may omit DocumentWindow.HWND.

    A ROT presentation proxy can have a different IUnknown from the active
    presentation. Require the same owning application AND an exact full path.
    """
    path = _path(doc.FullName)
    name = doc.Name.casefold()
    if not ntpath.isabs(path) or ntpath.basename(path) != name:
        raise ValueError(_UNAVAILABLE)
    rot = pythoncom.GetRunningObjectTable()
    ctx = pythoncom.CreateBindCtx(0)
    matches = []
    for moniker in rot.EnumRunning():
        try:
            candidate = _path(moniker.GetDisplayName(ctx, None))
        except (pywintypes.com_error, ValueError):
            continue
        if ntpath.basename(candidate) == name:
            matches.append((candidate, moniker))
    if not matches and root is not None and root.exe == "powerpnt.exe":
        _unique_unsaved(app, doc, root)
        return
    if len(matches) != 1 or matches[0][0] != path:
        raise ValueError(_UNAVAILABLE)
    item = dynamic.Dispatch(rot.GetObject(matches[0][1]).QueryInterface(pythoncom.IID_IDispatch))
    if _path(item.FullName) != path or not _same(item.Application, app):
        raise ValueError(_UNAVAILABLE)


def _handle(obj):
    try:
        value = obj.HWND
    except AttributeError:
        return None
    except pywintypes.com_error as exc:
        if exc.hresult not in (-2147352573, -2147352570):
            raise
        return None
    # pywin32 returns a late-bound method when a property getter is absent.
    if callable(value):
        return None
    if type(value) is not int or not value:
        raise ValueError(_CHANGED)
    return value & 0xFFFFFFFF


def _view(app, doc, window, root, title, prior):
    name = doc.Name
    if (
        not _matches(name, title)
        or not _matches(name, window.Caption)
        or not _same(doc, app.ActivePresentation)
        or not _same(doc, window.Presentation)
        or doc.ReadOnly
        or window.ViewType not in (1, 9)
    ):
        raise ValueError(_CHANGED)
    handle = _handle(window)
    for h in (handle, _handle(app) if prior is None else None):
        if h is not None and (not gui.IsWindow(h) or gui.GetAncestor(h, C.GA_ROOT) != root.hwnd):
            raise ValueError(_CHANGED)
    if handle is None:
        if (
            app.Windows.Count != 1
            or doc.Windows.Count != 1
            or not _same(app.Windows.Item(1), window)
            or not _same(doc.Windows.Item(1), window)
        ):
            raise ValueError(_UNAVAILABLE)
        if prior is None:
            path = _path(doc.FullName)
            if ntpath.isabs(path):
                _unique_rot(app, doc, root)
            else:
                _unique_unsaved(app, doc, root)
    return handle or 0


def _blank(shapes, count):
    """Empty text placeholders are layout metadata. Never read any text."""
    if count > 32:
        return False
    for i in range(1, count + 1):
        item = shapes.Item(i)
        if (
            item.Type != 14
            or not item.HasTextFrame
            or item.TextFrame.HasText != 0
            or item.PlaceholderFormat.ContainedType not in (1, 14, 17)
        ):
            return False
    return True


def _probe(win, app, doc, slide, root, title, prior=None):
    window = app.ActiveWindow
    handle = _view(app, doc, window, root, title, prior)
    if not _matches(doc.Name, win["title"]):
        raise ValueError(_CHANGED)
    current = window.View.Slide
    number, index = int(current.SlideID), int(current.SlideIndex)
    if (
        number <= 0
        or index <= 0
        or number != slide.SlideID
        or index != slide.SlideIndex
        or not _same(slide.Parent, doc)
        or not _same(current.Parent, doc)
        or doc.Slides.Item(index).SlideID != number
    ):
        raise ValueError(_CHANGED)
    page = doc.PageSetup
    width, height = float(page.SlideWidth), float(page.SlideHeight)
    if not all(math.isfinite(n) and n > 0 for n in (width, height)):
        raise ValueError(_UNAVAILABLE)
    if prior is None:
        shapes = slide.Shapes
        count = int(shapes.Count)
        if count < 0:
            raise ValueError(_UNAVAILABLE)
        blank = _blank(shapes, count)
    else:
        # New shapes are expected during painting. The caller owns their count.
        count, blank = prior.count, prior.blank
    return PageIdentity(
        root.hwnd,
        root.pid,
        root.created,
        root.exe,
        number,
        index,
        width,
        height,
        count,
        blank,
        hashlib.sha256(_path(doc.FullName).encode()).digest(),
        handle,
        int(window.ViewType),
        root.tid,
    )


def check_page(win, app, presentation, slide, identity):
    """Revalidate the active document and slide, never changing focus or selection."""
    try:
        root, title = _window(win, identity)
        if (
            _probe(win, app, presentation, slide, root, title, identity) != identity
            or NativeDesktop.foreground() != identity.root
        ):
            raise ValueError(_CHANGED)
    except _ERRORS:
        raise ValueError(_CHANGED) from None


def _attach(win):
    root, title = _window(win)
    raw = pythoncom.GetActiveObject(_HOSTS[root.exe][1]).QueryInterface(pythoncom.IID_IDispatch)
    app = dynamic.Dispatch(raw)
    window = app.ActiveWindow
    doc = window.Presentation
    if not _matches(doc.Name, title) or not _matches(doc.Name, win["title"]):
        raise ValueError(_CHANGED)
    slide = window.View.Slide
    identity = _probe(win, app, doc, slide, root, title)
    check_page(win, app, doc, slide, identity)
    return app, doc, slide, identity


@contextmanager
def active_page(win):
    """Yield existing thread-local COM objects and a portable immutable identity."""
    initialized = False
    try:
        try:
            pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
            initialized = True
        except pywintypes.com_error as exc:
            if exc.hresult != -2147417850:
                raise ValueError(_UNAVAILABLE) from None
        try:
            objects = _attach(win)
        except _ERRORS:
            raise ValueError(_UNAVAILABLE) from None
        yield objects
    finally:
        if initialized:
            pythoncom.CoUninitialize()
