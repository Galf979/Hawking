"""HWND-scoped UIA hints and one-shot semantics for a dedicated worker thread.

Observation never requests field values. Optional post-write verification compares
the value in place and only signals a match, without returning or logging it.
"""

import ctypes
import os
import re
import threading
from ctypes import wintypes
from pathlib import Path

import comtypes
import comtypes.client

from .native import _physical

_module_lock = threading.Lock()
_module = None
# UIA controls whose visible names help identify clickable targets.
_LABELED = (
    "Button",
    "CheckBox",
    "Hyperlink",
    "ListItem",
    "MenuItem",
    "RadioButton",
    "TabItem",
    "TreeItem",
    "SplitButton",
    "HeaderItem",
)
_INPUTS = {
    "Edit": "输入框",
    "Document": "文档区",
    "ComboBox": "组合框",
    "Spinner": "数值框",
    "Slider": "滑块",
}
_MULTILINE_HEIGHT = 96  # physical pixels, about three lines; used when no aria hint exists
_LABELLED_FIELDS = {"ComboBox", "Spinner", "Slider", "DataItem"}  # never free-text Edit fields
# Standard UI field names (never personal data) that tell a native app's boxes apart.
_UI_FIELD = re.compile(
    r"^(?:Microsoft\s*)?(?:名称框|编辑栏|公式栏|地址栏|地址和搜索栏|搜索|搜索框|查找|查找内容|替换为|筛选|文件名|"
    r"Name Box|Formula Bar|Address|Address and search bar|Search|Search box|Find|Find what|Replace with|File name)"
    r"(?:\s*[:：].*)?$",
    re.I,
)
# A spreadsheet cell reports only its address ("D12"), never its contents.
_GRID_CELL_CLASSES = frozenset({"XLSpreadsheetCell"})
_CELL_ADDRESS = re.compile(r"^[A-Z]{1,3}[1-9][0-9]{0,6}$")
_PRIVATE_LABEL = re.compile(r"https?://|[\w.+-]+@[\w.-]+\.\w+|(?<!\d)1[3-9]\d{9}(?!\d)")
_SECRET = re.compile(r"\b(?:sk-|ark-|bearer\s+)\S{6,}|(?:token|password|api[_ -]?key)\s*[:=]", re.I)


def _type_library():
    global _module
    with _module_lock:
        if _module is None:
            # Generate wrappers in memory even with a read-only / long installation path.
            old = comtypes.client.gen_dir
            try:
                comtypes.client.gen_dir = None
                dll = Path(os.environ["SystemRoot"]) / "System32" / "UIAutomationCore.dll"
                _module = comtypes.client.GetModule(str(dll))
            finally:
                comtypes.client.gen_dir = old
    return _module


@_physical()
def _query(operation, *args):
    try:
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
    except OSError as ex:
        # The host may have initialized a dedicated worker as STA already.
        if ex.winerror != -2147417850:  # RPC_E_CHANGED_MODE
            raise
        initialized = False
    else:
        initialized = True
    try:
        library = _type_library()
        api = comtypes.client.CreateObject(library.CUIAutomation8, interface=library.IUIAutomation2)
        try:
            api.ConnectionTimeout = 400
            api.TransactionTimeout = 700
            return operation(api, library, *args)
        finally:
            del api
    finally:
        if initialized:
            comtypes.CoUninitialize()


def _center(bounds, rect):
    left, top, width, height = rect
    x1, y1 = max(bounds.left, left), max(bounds.top, top)
    x2, y2 = min(bounds.right, left + width), min(bounds.bottom, top + height)
    if x2 - x1 < 4 or y2 - y1 < 4:
        return None
    return (x1 + x2) // 2, (y1 + y2) // 2


def _hint(element, roles, rect):
    if element.CachedIsPassword or element.CachedIsOffscreen or not element.CachedIsEnabled:
        return None
    key = roles.get(element.CachedControlType)
    if not key:
        return None
    center = _center(element.CachedBoundingRectangle, rect)
    if center is None:
        return None
    if key in _INPUTS:
        label = _INPUTS[key]
    else:
        raw = element.CachedName or ""
        if _SECRET.search(raw):
            return None
        label = " ".join("".join(c for c in raw if c.isprintable() or c.isspace()).split())[:64]
        if not label:
            return None
    return {"role": key.lower(), "name": label, "x": center[0], "y": center[1]}


class NoTarget(ValueError):
    """No actionable control matched. Never raised after an action was attempted."""


class _Rejected(ValueError):
    """Unsafe or stale match. The caller must not try a different delivery mechanism."""


class UnresolvedTarget(_Rejected):
    """An incomplete or changed UIA path, rejected before any provider method ran."""


_MAX_DEPTH = 128
_MAX_NODES = 2500


_KINDS = (
    "Text",
    "Image",
    "Pane",
    "Custom",
    "Group",
    "DataItem",
    "Tab",
    "Menu",
    "ToolBar",
    "List",
    "Tree",
    "TitleBar",
    "Window",
    "DataGrid",
    "MenuBar",
)
_TYPES = (*_LABELED, *_INPUTS, *_KINDS)
_UI_ERROR = (comtypes.COMError, OSError, ValueError)
_RECHECK = "无法确认控件归属或状态，请重新定位"
_PROTECTED = "已阻止访问敏感控件"
_INPUT_CLASS = re.compile(
    r"^(?:edit|richedit.*|scintilla.*|qlineedit|qplaintextedit|qtextedit|textarea|textbox)$", re.I
)
_CANVAS = re.compile("canvas|drawing|paint|surface|画布|绘图", re.I)
_SENSITIVE = re.compile("password|passwd|credential|密码|验证码|密钥|一次性口令|one.time.code", re.I)


def _snapshot(api, lib, hwnd):
    """Fetch a scoped tree of metadata. No text or value data in the cache request."""
    if type(hwnd) is not int or hwnd <= 0:
        raise _Rejected(_RECHECK)
    req = api.CreateCacheRequest()
    req.TreeScope = lib.TreeScope_Subtree
    req.TreeFilter = api.RawViewCondition
    for key in (
        "RuntimeId",
        "ControlType",
        "BoundingRectangle",
        "IsPassword",
        "IsOffscreen",
        "IsEnabled",
        "ProcessId",
        "ClassName",
        "AriaRole",
        "HasKeyboardFocus",
    ):
        req.AddProperty(getattr(lib, "UIA_" + key + "PropertyId"))
    root = api.ElementFromHandleBuildCache(hwnd, req)
    if not root or root.CachedIsPassword or not root.CachedProcessId:
        raise _Rejected(_PROTECTED)
    kinds = {getattr(lib, "UIA_" + name + "ControlTypeId"): name for name in _TYPES}
    return root, kinds


def _kind(node, kinds):
    role = kinds.get(node.CachedControlType, "")
    if role in {"Custom", "Pane", "Group", "Text", "Image", ""}:
        klass = node.CachedClassName or ""
        aria = (node.CachedAriaRole or "").lower()
        if _INPUT_CLASS.match(klass) or aria in ("textbox", "searchbox"):
            return "Edit"
        if aria in ("button", "link", "tab", "menuitem", "checkbox", "radio"):
            return {
                "link": "Hyperlink",
                "tab": "TabItem",
                "radio": "RadioButton",
                "menuitem": "MenuItem",
                "button": "Button",
                "checkbox": "CheckBox",
            }[aria]
        if _CANVAS.search(klass) or aria == "canvas":
            return "Canvas"
    return role


_TEXT_FIELDS = {"Edit", "Document", "ComboBox", "Spinner"}


_FRAME_CLASS = "ApplicationFrameWindow"
_GUEST_CLASS = "Windows.UI.Core.CoreWindow"
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
_user32.FindWindowExW.argtypes = (wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR)
_user32.FindWindowExW.restype = wintypes.HWND
_user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))


def _app_pids(hwnd, pid):
    """Processes that make up one app window.

    A UWP frame (ApplicationFrameHost) shows exactly one app's CoreWindow, which runs in the
    app's own process. Both belong to that app. Any other foreign process stays private.
    """
    pids = {pid}
    if not hwnd:
        return frozenset(pids)
    name = ctypes.create_unicode_buffer(64)
    if _user32.GetClassNameW(hwnd, name, 64) and name.value == _FRAME_CLASS:
        child = _user32.FindWindowExW(hwnd, None, _GUEST_CLASS, None)
        while child:
            owner = wintypes.DWORD()
            _user32.GetWindowThreadProcessId(child, ctypes.byref(owner))
            if owner.value:
                pids.add(owner.value)
            child = _user32.FindWindowExW(hwnd, child, _GUEST_CLASS, None)
    return frozenset(pids)


def _element_pids(element):
    try:
        hwnd = element.CurrentNativeWindowHandle
    except (*_UI_ERROR, AttributeError):
        hwnd = 0
    return _app_pids(hwnd, element.CachedProcessId)


_REACHABLE = {
    "Button", "Hyperlink", "Edit", "ComboBox", "CheckBox", "RadioButton", "ListItem",
    "MenuItem", "TabItem", "Spinner",
}


def _walk(root, kinds, *, point=None, masked=None, offscreen=None):
    """Iterate the explicitly selected HWND's cached subtree, retaining each ancestor path.

    With an `offscreen` list (observation only), interactive page controls scrolled out of
    the viewport are collected there instead of being dropped, so a step can name them.
    """
    stack = [(root, ())]
    pids = _element_pids(root)
    budget = _MAX_NODES
    while stack:
        node, parents = stack.pop()
        bounds = node.CachedBoundingRectangle
        hit = point is not None and _contains(bounds, *point)
        # A XAML Popup host (menus, flyouts, dropdown lists) reports itself offscreen while its
        # content is shown; its children carry their own state.
        if node.CachedIsOffscreen and not (parents and node.CachedClassName == "Popup"):
            if not parents and (masked is not None or point is not None):
                raise _Rejected(_RECHECK)
            if (
                offscreen is not None
                and point is None
                and masked is None
                and any(role == "Document" for _, role in parents)
                and _kind(node, kinds) in _REACHABLE
                and node.CachedIsEnabled
                and not node.CachedIsPassword
                and node.CachedProcessId in pids
                and not _SENSITIVE.search(node.CachedClassName or "")
            ):
                offscreen.append((*parents, (node, _kind(node, kinds))))
            continue
        # Chromium's disabled GPU composition plane covers the whole client area
        # but is a sibling of the document, never its interaction target.
        if (
            parents
            and not node.CachedIsEnabled
            and not node.CachedIsPassword
            and node.CachedProcessId not in pids
            and (root.CachedClassName or "").startswith("Chrome_WidgetWin_")
            and node.CachedClassName == "Intermediate D3D Window"
            and kinds.get(node.CachedControlType) == "Pane"
        ):
            continue
        private = (
            node.CachedProcessId not in pids
            or node.CachedIsPassword
            or _SENSITIVE.search(node.CachedClassName or "")
        )
        kind = _kind(node, kinds)
        if masked is not None and (private or kind in _TEXT_FIELDS):
            if bounds.right <= bounds.left or bounds.bottom <= bounds.top:
                raise _Rejected(_RECHECK)
            masked.append((bounds.left, bounds.top, bounds.right, bounds.bottom))
            continue
        if private:
            if hit or not parents and point is not None:
                raise _Rejected(_PROTECTED)
            continue
        # An occluded Chromium window can retain an enabled, live document in
        # a disabled native bridge. Descend through that bridge only. The UIA
        # action still checks the target, PID and parent path to the actual root.
        if (
            not node.CachedIsEnabled
            and kind == "Pane"
            and node.CachedClassName == "Chrome_RenderWidgetHostHWND"
            and (root.CachedClassName or "").startswith("Chrome_WidgetWin_")
            and (
                len(parents) == 1
                or (
                    len(parents) >= 2
                    and (
                        (parents[-1][0].CachedClassName or "")
                        in ("BrowserView", "ContentsWebView", "WebContentsViewWin", "RootView")
                        or (
                            parents[-1][0].CachedClassName == root.CachedClassName
                            and any(parent.CachedClassName == "BrowserView" for parent, _ in parents)
                        )
                        # Edge's split-view layout: MultiContentsView / View / render widget.
                        # After some navigations the widget reads disabled with a stale box
                        # while its document is live; the page vanished from every view.
                        or (
                            parents[-1][0].CachedClassName == "View"
                            and any(parent.CachedClassName == "MultiContentsView" for parent, _ in parents)
                        )
                    )
                )
            )
            and len(parents) < _MAX_DEPTH - 2
            and budget > 0
        ):
            children = node.GetCachedChildren()
            if children and children.Length == 1:
                document = children.GetElement(0)
                if (
                    kinds.get(document.CachedControlType) == "Document"
                    and document.CachedProcessId in pids
                    and document.CachedIsEnabled
                    and not document.CachedIsPassword
                    and not document.CachedIsOffscreen
                ):
                    budget -= 1
                    stack.append((document, parents + ((node, kind),)))
                    continue
        if not node.CachedIsEnabled and (masked is None or hit):
            if hit:
                raise _Rejected("目标控件不可用")
            continue
        path = parents + ((node, kind),)
        if hit or point is None:
            yield path
        children = node.GetCachedChildren()
        if not children or not children.Length:
            continue
        # A leaf at the depth boundary is already fully inspected. Refuse
        # incomplete subtrees rather than letting them hide a protected hit.
        if len(path) >= _MAX_DEPTH:
            if point is not None or masked is not None:
                raise UnresolvedTarget(_RECHECK)
            continue
        count = children.Length
        if (point is not None or masked is not None) and count > budget:
            raise UnresolvedTarget("窗口控件过多，无法安全定位")
        count = min(count, budget)
        budget -= count
        for index in reversed(range(count)):
            stack.append((children.GetElement(index), path))


def _contains(box, x, y):
    return box.left <= x < box.right and box.top <= y < box.bottom


def _label(node):
    # Called only after the entire path has passed password and input filtering.
    raw = node.CurrentName or ""
    if _SECRET.search(raw) or _SENSITIVE.search(raw):
        return ""
    return " ".join("".join(c for c in raw if c.isprintable() or c.isspace()).split())[:64]


def _rank(box, depth, role):
    """Use the same ordering for observation and dispatch, independent of focus."""
    area = (box.right - box.left) * (box.bottom - box.top)
    # Prefer the actual link / button over a coincident static label or a
    # document wrapper. A document can expose ValuePattern while being read-only.
    direct = role in _LABELED or role in ("Edit", "ComboBox", "Spinner", "Slider", "DataItem")
    return (not direct, area, -depth)


def _priority(node, role, parents):
    if role in ("Hyperlink", "Button") and "Document" in parents:
        return 0
    if node.CachedHasKeyboardFocus:
        return 1
    if role in ("Edit", "ComboBox") or ("Document" in parents and role in _LABELED):
        return 2
    if role in _LABELED or role == "Document":
        return 3
    return 4 if role == "Canvas" else 5


def _runtime_id(node, library):
    # Keep this identity local for the existing pre-dispatch equality check. It is
    # part of the bulk cache, never an extra cross-process call for each element.
    try:
        value = node.GetCachedPropertyValue(library.UIA_RuntimeIdPropertyId)
        if isinstance(value, (list, tuple)) and value and all(type(i) is int for i in value):
            return tuple(value)
    except (*_UI_ERROR, AttributeError, TypeError):
        pass
    return None


def _row_cell(role, parent_roles, node):
    """A native list row's cell (file name, date, size): the row itself is the target.

    Explorer exposes each column of a row as an Edit. Listing them hides the row (its center
    lands on a cell) and shows a dozen identical "输入框". An in-place rename box has the
    focus and stays listed; inputs inside a web page's list items are real inputs.
    """
    return (
        role == "Edit"
        and bool(parent_roles)
        and parent_roles[-1] in ("ListItem", "TreeItem", "DataItem")
        and "Document" not in parent_roles
        and not node.CachedHasKeyboardFocus
    )


def _inspect(api, library, hwnd, rect, limit, *, tree=None):
    root, kinds = tree if tree is not None else _snapshot(api, library, hwnd)
    candidates = []
    targets = []
    hidden = []
    for order, path in enumerate(_walk(root, kinds, offscreen=hidden)):
        node, role = path[-1]
        if role not in (*_LABELED, *_INPUTS, "Text", "Canvas", "Custom", "Pane", "DataItem"):
            continue
        box = node.CachedBoundingRectangle
        center = _center(box, rect)
        if center is None:
            continue
        parent_roles = [r for _, r in path[:-1]]
        if any(r in ("Edit", "ComboBox", "Spinner") for r in parent_roles):
            continue
        if _row_cell(role, parent_roles, node):
            continue
        if role == "Text" and any(
            r in ("Document", "DataItem", "Canvas", *_LABELED) for r in parent_roles
        ):
            continue
        if role in ("Pane", "Custom"):
            if box.right - box.left < 165 or box.bottom - box.top < 110 or node.GetCachedChildren():
                continue
            role = "Canvas"
        # _path_at resolves ties in traversal order, not keyboard-focus order.
        rank = (*_rank(box, len(path), role), order)
        if role != "Text":
            targets.append((rank, box.left, box.top, box.right, box.bottom))
        priority = _priority(node, role, parent_roles)
        candidates.append((priority, center[1], center[0], rank, role, node, parent_roles))
    candidates.sort(key=lambda row: row[:4])
    result = []
    seen = set()
    for _, y, x, rank, role, node, parent_roles in candidates[: limit * 3]:
        if (x, y) in seen:
            continue
        # A document's center often lands on a button or a link. Advertising the
        # document at that point would dispatch the button's action instead.
        if any(
            other < rank and lft <= x < right and top <= y < bottom
            for other, lft, top, right, bottom in targets
        ):
            continue
        name = _INPUTS.get(role) or {"Canvas": "画布", "DataItem": "表格项"}.get(role)
        label = ""
        if not name:
            try:
                name = _label(node)
            except _UI_ERROR:
                continue
            if not name or (role == "Text" and len(name) > 32):
                continue
        elif role in ("Edit", "ComboBox") and "Document" not in parent_roles:
            try:
                ui_name = _label(node)
            except _UI_ERROR:
                ui_name = ""
            if _UI_FIELD.match(ui_name):
                label = re.sub(r"^Microsoft\s*", "", ui_name.split(":")[0].split("：")[0].strip(), flags=re.I)
        elif role in _LABELLED_FIELDS and "Document" in parent_roles:
            # A web dropdown's own label ("城市", "场次") or a table cell's text, as printed on
            # the page. Free-text fields and native app inputs stay generic. `name` stays generic:
            # dispatch compares it. Passwords never reach here.
            try:
                label = _label(node)
            except _UI_ERROR:
                label = ""
            if _PRIVATE_LABEL.search(label):
                label = ""
        if role == "Edit" and "Document" in parent_roles and not label:
            # A web text box's own name is never shown (a page may put private text there),
            # but the <label> element the page ties to it is page text: "姓名", "日期", "备注".
            # Without it every text box read "输入框" and the model told them apart by place.
            try:
                tied = node.CurrentLabeledBy
                label = _label(tied) if tied else ""
            except (*_UI_ERROR, AttributeError):
                label = ""
            if _PRIVATE_LABEL.search(label):
                label = ""
        hint = {"role": role.lower(), "name": name, "x": x, "y": y}
        if role == "Edit" and _multiline(node, box):
            hint["multiline"] = True  # a textarea: an editor, like a document
        if role in _INPUTS and node.CachedHasKeyboardFocus:
            hint["focused"] = True  # where typing lands now (e.g. an in-place rename box)
        if role in ("CheckBox", "RadioButton") and (state := _checked(node, library)) is not None:
            hint["checked"] = state  # a tiny tick is often invisible in a frame diff
        if role in ("ListItem", "TreeItem", "TabItem") and "Document" not in parent_roles:
            try:
                item = _pattern(node, library, "SelectionItem")
                if item is not None and item.CurrentIsSelected:
                    hint["selected"] = True  # multi-select: ctrl+click on it would unselect it
            except (*_UI_ERROR, AttributeError):
                pass
        if label and label != name and len(label) <= 48:
            hint["label"] = label
        if "Document" in parent_roles:
            hint["in_document"] = True
        identity = _runtime_id(node, library)
        if identity:
            hint["runtime_id"] = identity
        if parent_roles:
            hint["parent"] = parent_roles[-1].lower()
        result.append(hint)
        seen.add((x, y))
        if len(result) >= limit:
            break
    result.extend(_offscreen_hints(hidden, library, rect, max(0, min(_OFFSCREEN, limit - len(result)))))
    return result


_OFFSCREEN = 24


def _offscreen_hints(paths, library, rect, limit):
    """Page controls outside the viewport, with their unclipped centers. A step that names
    one scrolls it into view first (screen_input._into_view) and re-checks its identity."""
    out = []
    top = rect[1]
    for path in paths:
        if len(out) >= limit:
            break
        node, role = path[-1]
        try:
            name = _INPUTS.get(role) or _label(node)
        except _UI_ERROR:
            continue
        identity = _runtime_id(node, library)
        if not name or not identity:
            continue
        box = node.CachedBoundingRectangle
        hint = {
            "role": role.lower(),
            "name": name,
            "x": (box.left + box.right) // 2,
            "y": (box.top + box.bottom) // 2,
            "in_document": True,
            "runtime_id": identity,
            "offscreen": "above" if box.bottom <= top else "below",
        }
        if role in _LABELLED_FIELDS:
            try:
                label = _label(node)
            except _UI_ERROR:
                label = ""
            if label and label != name and len(label) <= 48 and not _PRIVATE_LABEL.search(label):
                hint["label"] = label
        out.append(hint)
    return out


def _multiline(node, box):
    """Chromium states it (aria multiline=true); native boxes fall back to ~3 lines of height."""
    try:
        aria = (getattr(node, "CurrentAriaProperties", "") or "").lower()
    except _UI_ERROR:
        aria = ""
    if "multiline=" in aria:
        return "multiline=true" in aria
    return box.bottom - box.top >= _MULTILINE_HEIGHT


def _checked(node, lib):
    try:
        toggle = _pattern(node, lib, "Toggle")
        if toggle is not None:
            return toggle.CurrentToggleState == lib.ToggleState_On
        item = _pattern(node, lib, "SelectionItem")
        if item is not None:
            return bool(item.CurrentIsSelected)
    except _UI_ERROR:
        pass
    return None


_SECONDARY = {"Text", "Group", "Pane"}


def _secondary_path(path):
    # Never let an inner label displace a real button, link, selected item or editor.
    return (
        len(path) > 1
        and path[-1][1] in _SECONDARY
        and all(role in _SECONDARY or role == "Window" for _, role in path)
    )


def _path_at(api, lib, hwnd, x, y):
    base, kinds = _snapshot(api, lib, hwnd)
    if not _contains(base.CachedBoundingRectangle, x, y):
        raise _Rejected("坐标不在目标窗口内")
    hits = []
    for path in _walk(base, kinds, point=(x, y)):
        node, role = path[-1]
        hits.append((_rank(node.CachedBoundingRectangle, len(path), role), path))
    if not hits:
        raise _Rejected(_RECHECK)
    chosen = min(hits, key=lambda item: item[0])[1]
    if _secondary_path(chosen):
        # UIA does not provide a trustworthy stacking order for overlapping
        # siblings. Ancestors of the hit are safe, unrelated branches are not.
        for _, other in hits:
            overlap = min(len(chosen), len(other)) - 1
            if chosen[overlap][0] is not other[overlap][0]:
                raise _Rejected("控件区域重叠，无法安全定位")
    return chosen


def _patterns(role):
    if role in ("Edit", "Document"):
        return ("Value",)
    if role in ("RadioButton", "TabItem", "TreeItem", "ListItem", "DataItem"):
        return ("SelectionItem", "Invoke", "ExpandCollapse")
    if role == "CheckBox":
        return ("Toggle", "Invoke")
    if role == "ComboBox":
        return ("ExpandCollapse", "Value")
    if role in ("MenuItem", "SplitButton"):
        return ("ExpandCollapse", "Invoke", "Toggle")
    if role in ("Button", "Hyperlink", "HeaderItem", "Custom"):
        return ("Invoke", "Toggle", "ExpandCollapse", "SelectionItem")
    return ()


def _pattern(node, lib, kind):
    raw = node.GetCurrentPattern(getattr(lib, "UIA_" + kind + "PatternId"))
    if raw:
        return raw.QueryInterface(getattr(lib, "IUIAutomation" + kind + "Pattern"))
    return None


def _validate_node(api, base, node, x, y):
    if (
        node.CurrentIsOffscreen
        or not node.CurrentIsEnabled
        or not _contains(node.CurrentBoundingRectangle, x, y)
    ):
        raise _Rejected(_RECHECK)
    walker = api.RawViewWalker
    cursor = node
    pids = _element_pids(base)
    for _ in range(_MAX_DEPTH):
        if not cursor or cursor.CurrentProcessId not in pids or cursor.CurrentIsPassword:
            raise _Rejected(_PROTECTED)
        if not cursor.CurrentIsEnabled and not (
            cursor.CurrentClassName == "Chrome_RenderWidgetHostHWND"
            and base.CachedClassName == "Chrome_WidgetWin_1"
        ):
            raise _Rejected("目标控件不可用")
        if api.CompareElements(cursor, base):
            return
        cursor = walker.GetParentElement(cursor)
    raise _Rejected(_RECHECK)


def control_box(hwnd: int, hint: dict):
    """The live bounds (left, top, right, bottom) of an observed control, found by identity."""
    if not hint or not hint.get("runtime_id"):
        return None
    return _query(_control_box, hwnd, tuple(hint["runtime_id"]), False)


def scroll_into_view(hwnd: int, hint: dict):
    """Ask the provider to scroll a control into view. Returns its new bounds or None."""
    if not hint or not hint.get("runtime_id"):
        return None
    return _query(_control_box, hwnd, tuple(hint["runtime_id"]), True)


def _control_box(api, lib, hwnd, identity, scroll):
    root, kinds = _snapshot(api, lib, hwnd)
    node = next(
        (path[-1][0] for path in _walk(root, kinds) if _runtime_id(path[-1][0], lib) == identity),
        None,
    )
    if node is None:
        return None
    if scroll:
        item = _pattern(node, lib, "ScrollItem")
        if item is None:
            return None
        _deliver(item.ScrollIntoView)
        threading.Event().wait(0.25)
    box = node.CurrentBoundingRectangle
    return box.left, box.top, box.right, box.bottom


_SHEET_LIMIT = 2400  # characters of cell text in one observation


def sheet_cells(hwnd: int):
    """The visible cells of the spreadsheet whose cell has the focus: address -> displayed text,
    non-empty cells only, row by row. Read from the grid's own automation values, so counting
    rows or reading numbers no longer depends on the picture. None outside a grid."""
    return _query(_sheet_cells, hwnd)


def _sheet_cells(api, lib, hwnd):
    node = api.GetFocusedElement()
    if not node or (node.CurrentClassName or "") not in _GRID_CELL_CLASSES:
        return None
    root = api.ElementFromHandle(hwnd)
    if not root or node.CurrentProcessId not in _app_pids(hwnd, root.CurrentProcessId):
        return None
    grid = api.RawViewWalker.GetParentElement(node)
    if not grid:
        return None
    request = api.CreateCacheRequest()
    for prop in ("Name", "ValueValue", "ClassName"):
        request.AddProperty(getattr(lib, f"UIA_{prop}PropertyId"))
    items = grid.FindAllBuildCache(lib.TreeScope_Children, api.CreateTrueCondition(), request)
    rows, used, last = {}, 0, (0, "")
    for i in range(min(items.Length, 4000)):
        item = items.GetElement(i)
        if (item.CachedClassName or "") not in _GRID_CELL_CLASSES:
            continue
        address = (item.CachedName or "").strip()
        match = re.match(r"^([A-Z]{1,3})([1-9][0-9]{0,6})$", address)
        value = item.GetCachedPropertyValue(lib.UIA_ValueValuePropertyId)
        if not match or not isinstance(value, str) or not value.strip():
            continue
        if _SENSITIVE.search(value):
            return None  # never pass on a sheet that shows a password or a key
        column, row = match.group(1), int(match.group(2))
        text = value.strip()[:40]
        used += len(text) + len(address) + 4
        if used > _SHEET_LIMIT:
            break
        rows.setdefault(row, {})[column] = text
        if (row, column) > last:
            last = (row, column)
    return {
        "active": (node.CurrentName or "").strip(),
        "rows": {str(r): rows[r] for r in sorted(rows)},
        "last_filled_row": last[0] or None,
        "truncated": used > _SHEET_LIMIT,
    }


def focused_field(hwnd: int):
    """Where typing would land now: the focused text field of this window, if any.

    Only its role and its parent's role, never its name or contents. Lets a step type into
    an in-place editor (Explorer rename box, a cell being edited) that the control list misses.
    """
    return _query(_focused_field, hwnd)


def _focused_field(api, lib, hwnd):
    node = api.GetFocusedElement()
    if not node or node.CurrentIsPassword or not node.CurrentIsEnabled:
        return None
    root = api.ElementFromHandle(hwnd)
    if not root or node.CurrentProcessId not in _app_pids(hwnd, root.CurrentProcessId):
        return None
    names = {getattr(lib, "UIA_" + n + "ControlTypeId"): n for n in _TYPES}
    role = names.get(node.CurrentControlType, "")
    klass = node.CurrentClassName or ""
    if klass in _GRID_CELL_CLASSES:
        address = (node.CurrentName or "").strip()
        if _CELL_ADDRESS.match(address):
            return {"role": "cell", "address": address, "runtime_id": list(node.GetRuntimeId() or ())}
        return None
    if role not in ("Edit", "Document", "ComboBox") or _SENSITIVE.search(klass):
        return None
    walker = api.RawViewWalker
    parent = walker.GetParentElement(node)
    cursor, inside = parent, False
    for _ in range(_MAX_DEPTH):
        if not cursor:
            break
        if api.CompareElements(cursor, root):
            inside = True
            break
        cursor = walker.GetParentElement(cursor)
    if not inside:
        return None
    return {
        "role": role.lower(),
        "parent": names.get(parent.CurrentControlType, "").lower() if parent else "",
        "runtime_id": list(node.GetRuntimeId() or ()),  # identity only; never shown to the model
    }


def invoke_item(hwnd: int, hint: dict) -> str:
    """Invoke one item of a menu or dropdown window, bound by identity, role and exact name.

    The item is found by walking down from that window itself: a XAML popup's items report a
    parent chain that skips their host window, so the usual upward check cannot prove it.
    """
    if not hint or not hint.get("runtime_id") or not hint.get("role"):
        raise ValueError("目标不是可核实的标准控件")
    return _query(_invoke_item, hwnd, tuple(hint["runtime_id"]), hint["role"], hint.get("name", ""))


def _invoke_item(api, lib, hwnd, identity, role, name):
    root, kinds = _snapshot(api, lib, hwnd)
    found = [
        path[-1][0]
        for path in _walk(root, kinds)
        if path[-1][1].lower() == role and _runtime_id(path[-1][0], lib) == identity
    ]
    if len(found) != 1:
        raise UnresolvedTarget("原控件已移动或消失，未操作")
    node = found[0]
    if not node.CurrentIsEnabled or node.CurrentIsOffscreen or node.CurrentIsPassword:
        raise _Rejected("目标控件不可用")
    if _label(node) != name:
        raise UnresolvedTarget("原控件已移动或消失，未操作")
    for kind, action in (
        ("Invoke", "Invoke"),
        ("Toggle", "Toggle"),
        ("SelectionItem", "Select"),
        ("ExpandCollapse", "Expand"),
    ):
        pattern = _pattern(node, lib, kind)
        if pattern is not None:
            _deliver(getattr(pattern, action))
            return kind
    raise _Rejected("指定控件不支持所需操作")


def toggle_control(hwnd: int, hint: dict) -> bool:
    """Tick/untick an observed checkbox or select a radio button through UI Automation.

    Same effect as a click, without depending on where a small box or its label sits.
    Returns the state read back afterwards.
    """
    if not hint or hint.get("role") not in ("checkbox", "radiobutton") or not hint.get("runtime_id"):
        raise ValueError("目标不是可核实的复选框或单选框")
    return _query(_toggle_control, hwnd, tuple(hint["runtime_id"]), hint["role"])


def _toggle_control(api, lib, hwnd, identity, role):
    root, kinds = _snapshot(api, lib, hwnd)
    found = [
        path[-1][0]
        for path in _walk(root, kinds)
        if _runtime_id(path[-1][0], lib) == identity and path[-1][1] in ("CheckBox", "RadioButton")
    ]
    if len(found) != 1:
        raise UnresolvedTarget("原控件已移动或消失，未操作")
    node = found[0]
    if not node.CurrentIsEnabled or node.CurrentIsPassword:
        raise _Rejected("目标控件不可用")
    if role == "radiobutton":
        item = _pattern(node, lib, "SelectionItem")
        if item is None:
            raise _Rejected("指定控件不支持所需操作")
        if not item.CurrentIsSelected:
            _deliver(item.Select)
    else:
        toggle = _pattern(node, lib, "Toggle")
        if toggle is None:
            raise _Rejected("指定控件不支持所需操作")
        _deliver(toggle.Toggle)
    for _ in range(4):
        threading.Event().wait(0.06)
        state = _checked(node, lib)
        if state is not None:
            return state
    return False


class EditableField(ValueError):
    """An editable combobox (search box, autocomplete). Type into it instead of selecting."""


def select_option(hwnd: int, x: int, y: int, hint: dict, option: str) -> bool:
    """Choose one option of an observed dropdown by its exact visible name.

    Works without seeing the popup list: expand, Select() the matching item, collapse.
    Returns True when the dropdown reads back the chosen option.
    """
    option = " ".join(option.split()) if isinstance(option, str) else ""
    if not option or len(option) > 200 or not option.isprintable():
        raise ValueError("请给出下拉框里可见的选项文字")
    if not hint or hint.get("role") != "combobox" or not hint.get("runtime_id"):
        raise ValueError("目标不是可核实的下拉框")
    return _query(_select_option, hwnd, x, y, tuple(hint["runtime_id"]), option)


def _flat(text):
    return " ".join((text or "").split())


def _option_named(api, lib, box, option):
    items = box.FindAll(lib.TreeScope_Descendants, api.CreateTrueCondition())
    for i in range(items.Length if items else 0):
        node = items.GetElement(i)
        if (
            not node.CurrentIsPassword
            and _flat(node.CurrentName) == option
            and _pattern(node, lib, "SelectionItem") is not None
        ):
            return node
    return None


def _editable_box(api, lib, box):
    """A search or autocomplete box takes typed text: it is a text field itself or holds one.

    Chromium reports a writable Value even for a plain <select>, so Value is not a signal.
    """
    if _pattern(box, lib, "Text") is not None:
        return True
    edit = api.CreatePropertyCondition(lib.UIA_ControlTypePropertyId, lib.UIA_EditControlTypeId)
    return bool(box.FindFirst(lib.TreeScope_Children, edit))  # a NULL COM pointer is falsy, not None


def _chosen(lib, box):
    value = _pattern(box, lib, "Value")
    if value is not None and value.CurrentValue:
        return _flat(value.CurrentValue)
    selection = _pattern(box, lib, "Selection")
    if selection is not None:
        current = selection.GetCurrentSelection()
        if current and current.Length:
            return _flat(current.GetElement(0).CurrentName)
    return _flat(box.CurrentName)


def _select_option(api, lib, hwnd, x, y, identity, option):
    path = _path_at(api, lib, hwnd, x, y)
    base = path[0][0]
    boxes = [n for n, role in path if role == "ComboBox" and _runtime_id(n, lib) == identity]
    if len(boxes) != 1:
        raise UnresolvedTarget("原控件已移动或消失，未操作")
    box = boxes[0]
    _validate_node(api, base, box, x, y)
    if _editable_box(api, lib, box):
        raise EditableField("可编辑组合框，按文字输入")
    if _chosen(lib, box) == option:
        return True
    expand = _pattern(box, lib, "ExpandCollapse")
    try:
        if expand is not None and expand.CurrentExpandCollapseState == lib.ExpandCollapseState_Collapsed:
            _deliver(expand.Expand)
        item = None
        for _ in range(4):  # virtualized lists create their items when opened
            item = _option_named(api, lib, box, option)
            if item is not None:
                break
            threading.Event().wait(0.12)
        if item is None:
            raise _Rejected(f"下拉框中没有“{option[:24]}”这一项，未选择")
        _deliver(_pattern(item, lib, "SelectionItem").Select)
    finally:
        # The popup list covers the controls below it; wait until it is really closed.
        for _ in range(6):
            try:
                if (
                    expand is None
                    or expand.CurrentExpandCollapseState != lib.ExpandCollapseState_Expanded
                ):
                    break
                expand.Collapse()
            except _UI_ERROR:
                break
            threading.Event().wait(0.06)
    for _ in range(4):
        if _chosen(lib, box) == option:
            threading.Event().wait(0.12)  # let the page settle before the next action
            return True
        threading.Event().wait(0.08)
    return False


def _deliver(action, *args):
    # Once a provider method has been called, even a timeout may mean it succeeded.
    try:
        action(*args)
    except Exception as exc:
        raise InterruptedError("后台操作未获确认，已停止且不会自动重发") from exc


def _matches_write(api, base, node, pattern, x, y, expected, text, check):
    """Compare only the just-written editor. A failed receipt never replays a write."""
    if not expected or _SECRET.search(text) or _SENSITIVE.search(text):
        return False
    try:
        if check:
            check()
        _validate_node(api, base, node, x, y)
        if (
            tuple(node.GetRuntimeId() or ()) != tuple(expected)
            or _SENSITIVE.search(node.CurrentClassName or "")
            or pattern.CurrentIsReadOnly
            or node.CurrentIsPassword
        ):
            return False
        return pattern.CurrentValue == text
    except InterruptedError:
        raise
    except Exception:
        # Changes to the view, access failures, or unreadable fields are unverified.
        return False


def _invoke_secondary(api, lib, path, x, y, check):
    """Small labelled controls with a real Invoke pattern but no declared button role."""
    base = path[0][0]
    # A stale or protected leaf must not be converted to a NoTarget fallback
    # even if the ancestor that exposes Invoke still appears actionable.
    leaf = path[-1][0]
    _validate_node(api, base, leaf, x, y)
    leaf_class = leaf.CurrentClassName or ""
    if _SENSITIVE.search(leaf_class) or _INPUT_CLASS.match(leaf_class):
        raise _Rejected(_PROTECTED)
    caption = (leaf.CurrentName or "") if path[-1][1] == "Text" else None
    if caption and (_SECRET.search(caption) or _SENSITIVE.search(caption)):
        raise _Rejected(_PROTECTED)
    bounds = base.CachedBoundingRectangle
    window_area = (bounds.right - bounds.left) * (bounds.bottom - bounds.top)
    # Prefer a named owner of a caption over the caption itself. Never probe
    # beyond the nearest three levels, the root, or any editable subtree.
    candidates = sorted(reversed(path[1:][-3:]), key=lambda part: part[1] == "Text")
    for node, role in candidates:
        if role not in _SECONDARY:
            continue
        box = node.CachedBoundingRectangle
        width, height = box.right - box.left, box.bottom - box.top
        if (
            not _contains(box, x, y)
            or not 4 <= width <= 640
            or not 4 <= height <= 160
            or width * height * 2 >= window_area
        ):
            continue
        if node is not leaf:
            _validate_node(api, base, node, x, y)
            current_class = node.CurrentClassName or ""
            if _SENSITIVE.search(current_class) or _INPUT_CLASS.match(current_class):
                raise _Rejected(_PROTECTED)
        raw = caption if node is leaf and caption is not None else (node.CurrentName or "")
        if _SECRET.search(raw) or _SENSITIVE.search(raw):
            raise _Rejected(_PROTECTED)
        if not raw.strip() or len(raw) > 64:
            continue
        pattern = _pattern(node, lib, "Invoke")
        if pattern is None:
            continue
        if check:
            check()
        _deliver(pattern.Invoke)
        return True
    return False


def _legacy_click(api, lib, base, node, role, x, y, check):
    """Use a labelled button's own MSAA default action when no UIA action was sent."""
    if role not in ("Button", "Hyperlink", "MenuItem", "SplitButton") or not hasattr(
        lib, "UIA_LegacyIAccessiblePatternId"
    ):
        return False
    pattern = _pattern(node, lib, "LegacyIAccessible")
    if not pattern or not _label(node):
        return False
    action = (pattern.CurrentDefaultAction or "").strip().casefold()
    if action not in {"按下", "点击", "单击", "打开", "展开", "press", "click", "open", "expand"}:
        return False
    _validate_node(api, base, node, x, y)
    if _SENSITIVE.search(node.CurrentClassName or "") or not _label(node):
        raise _Rejected(_PROTECTED)
    if check:
        check()
    _deliver(pattern.DoDefaultAction)
    return True


def _dispatch(
    api, lib, hwnd, x, y, expected, text, check, verified=None, hint=None, previous=None, semantic=None
):
    path = _path_at(api, lib, hwnd, x, y)
    base = path[0][0]
    if semantic:
        # Bind to the original runtime object, not a label or a nearby sibling.
        matches = [
            i
            for i, (n, role) in enumerate(path)
            if role.lower() == semantic["role"] and _runtime_id(n, lib) == semantic["runtime_id"]
        ]
        if len(matches) != 1:
            raise UnresolvedTarget("原控件已移动或消失，未操作")
        i = matches[0]
        node = path[i][0]
        if (
            not semantic.get("runtime_id")
            or _label(node) != semantic["name"]
            or tuple(node.GetRuntimeId() or ()) != tuple(semantic["runtime_id"])
            or any(_patterns(k) for _, k in path[i + 1 :])
            or bool(semantic.get("in_document")) != any(k == "Document" for _, k in path[:i])
        ):
            raise UnresolvedTarget("原控件已移动或消失，未操作")
        path = path[i : i + 1]
    if hint:
        # Revalidate the actual live provider, not an ordinal from an older frame.
        # Never fall through to a sibling, toolbar or parent action after a miss.
        match = next(
            (
                i
                for i, (n, role) in enumerate(path)
                if role.lower() == hint["role"] and _runtime_id(n, lib) == hint["runtime_id"]
            ),
            None,
        )
        if (
            match is None
            or not any(role == "Document" for _, role in path[:match])
            or not hint.get("in_document")
            or not hint.get("runtime_id")
            or (hint["role"] != "edit" and _label(path[match][0]) != hint["name"])
            or any(_patterns(role) for _, role in path[match + 1 :])
        ):
            raise _Rejected("原控件已移动或消失，未操作")
        if hint.get("expected_href"):
            element = path[match][0]
            value = _pattern(element, lib, "Value")
            parents = [n for n, role in path[:match] if role == "Document"]
            document = _pattern(parents[-1], lib, "Value") if parents else None
            if (
                not value
                or value.CurrentValue != hint["expected_href"]
                or not document
                or document.CurrentValue != hint.get("expected_document")
            ):
                raise _Rejected("网页或链接刚刚变化，未点击")
        path = path[match : match + 1]
    editing = expected is not None or text is not None
    for node, role in reversed(path):
        if not _contains(node.CachedBoundingRectangle, x, y):
            continue
        kinds = _patterns(role)
        if editing:
            if role not in ("Edit", "Document", "ComboBox"):
                continue
            kinds = ("Value",)
        for kind in kinds:
            pattern = _pattern(node, lib, kind)
            if pattern is None:
                continue
            args = ()
            if kind == "Value":
                if pattern.CurrentIsReadOnly:
                    raise _Rejected("只读编辑器无法写入")
                identity = tuple(node.GetRuntimeId() or ())
                if not identity or expected is not None and tuple(expected) != identity:
                    raise _Rejected(_RECHECK)
                if text is None:
                    _validate_node(api, base, node, x, y)
                    if check:
                        check()
                    return identity
                method = pattern.SetValue
                args = (text,)
            elif kind == "SelectionItem":
                method = pattern.Select
            elif kind == "ExpandCollapse":
                state = pattern.CurrentExpandCollapseState
                if state == lib.ExpandCollapseState_LeafNode:
                    continue
                method = (
                    pattern.Collapse if state == lib.ExpandCollapseState_Expanded else pattern.Expand
                )
            elif kind == "Toggle":
                method = pattern.Toggle
            else:
                method = pattern.Invoke
            _validate_node(api, base, node, x, y)
            if check:
                check()
            if previous is not None:
                if kind != "Value" or not _matches_write(
                    api, base, node, pattern, x, y, expected, previous, check
                ):
                    raise _Rejected("输入框已变化，已取消纠正，保留现有内容")
                if check:
                    check()
            _deliver(method, *args)
            if (
                kind == "Value"
                and verified
                and _matches_write(api, base, node, pattern, x, y, expected, text, check)
            ):
                verified()
            return None
        if not editing and _legacy_click(api, lib, base, node, role, x, y, check):
            return None
        if role in ("Edit", "Document", "ComboBox"):
            raise _Rejected("此编辑器不支持后台写入")
        if role == "Hyperlink":
            raise _Rejected("链接没有可用的后台操作模式")
    if editing:
        raise _Rejected(_RECHECK)
    if hint or semantic:
        raise _Rejected("指定控件不支持所需操作")
    if _secondary_path(path) and _invoke_secondary(api, lib, path, x, y, check):
        return None
    raise NoTarget("该位置无可用的后台控件模式")


def dispatch_at(
    hwnd: int,
    x: int,
    y: int,
    *,
    expected=None,
    text=None,
    check=None,
    verified=None,
    hint=None,
    previous=None,
    semantic=None,
):
    """Dispatch once, or return a writable editor RuntimeId without requesting focus."""
    if text is not None and (
        not isinstance(text, str) or not text or not text.isprintable() or len(text) > 4096
    ):
        raise ValueError("请输入可见单行文字，最多 4096 字")
    try:
        if semantic is not None:
            if hint or previous is not None or expected is not None or text is not None:
                raise _Rejected("不能混用控件点击和输入")
            return _query(_dispatch, hwnd, x, y, None, None, check, None, None, None, semantic)
        if previous is not None:
            if not expected or not text or not isinstance(previous, str) or not previous:
                raise ValueError("缺少可核对的原始回读，未执行纠正")
            return _query(_dispatch, hwnd, x, y, expected, text, check, verified, hint, previous)
        return _query(_dispatch, hwnd, x, y, expected, text, check, verified, hint)
    except InterruptedError:
        raise
    except (comtypes.COMError, OSError) as exc:
        raise UnresolvedTarget(_RECHECK) from exc


def _empty_surface(api, lib, hwnd, x, y):
    path = _path_at(api, lib, hwnd, x, y)
    if not path or any(role not in {"Window", "Pane", "Group"} for _, role in path):
        return False
    for node, _ in path:
        _validate_node(api, path[0][0], node, x, y)
        if (
            _SENSITIVE.search(node.CurrentClassName or "")
            or node.CurrentIsPassword
            or any(
                _pattern(node, lib, k) is not None
                for k in ("Value", "Invoke", "Toggle", "SelectionItem")
            )
        ):
            return False
    return True


def empty_surface(hwnd, x, y):
    """Only an enabled, content-free accessibility path can be a painted surface."""
    try:
        return _query(_empty_surface, hwnd, x, y)
    except (*_UI_ERROR, AttributeError, TypeError):
        return False


def _protected_point(api, lib, hwnd, x, y):
    path = _path_at(api, lib, hwnd, x, y)
    return any(kind in _TEXT_FIELDS for _, kind in path)


def password_at(hwnd: int, x: int, y: int) -> bool:
    """Fail closed on missing, cross-process, sensitive, or unknown input targets."""
    try:
        return _query(_protected_point, hwnd, x, y)
    except Exception:
        return True


def _wheel_position(api, lib, hwnd, x, y, horizontal):
    """Read only the innermost scroll provider under this point on the foreground surface."""
    base = api.ElementFromHandle(hwnd)
    node = api.ElementFromPoint(wintypes.POINT(x, y))
    walker = api.RawViewWalker
    position = None
    pids = _app_pids(hwnd, base.CurrentProcessId)
    for _ in range(_MAX_DEPTH):
        if not node or node.CurrentIsPassword or node.CurrentIsOffscreen:
            return None
        if node.CurrentProcessId not in pids:
            return None
        if position is None and _contains(node.CurrentBoundingRectangle, x, y):
            provider = _pattern(node, lib, "Scroll")
            if provider and (
                provider.CurrentHorizontallyScrollable
                if horizontal
                else provider.CurrentVerticallyScrollable
            ):
                value = float(
                    provider.CurrentHorizontalScrollPercent
                    if horizontal
                    else provider.CurrentVerticalScrollPercent
                )
                key = tuple(node.GetRuntimeId() or ())
                if not key or not 0 <= value <= 100:
                    return None
                position = key, value
        if api.CompareElements(node, base):
            return position
        node = walker.GetParentElement(node)
    return None


def wheel_position(hwnd, x, y, horizontal=False):
    try:
        return _query(_wheel_position, hwnd, x, y, horizontal)
    except (*_UI_ERROR, AttributeError, TypeError, OverflowError):
        return None


def _scroll_at(api, lib, hwnd, x, y, steps, check, receipt=None):
    if type(steps) is not int or not 1 <= abs(steps) <= 20:
        raise ValueError("滚动范围为 1 至 20 格")
    path = _path_at(api, lib, hwnd, x, y)
    base = path[0][0]
    # The pointer may be over an edit control in a scrollable page. Do not
    # alter that control or its children, and never fall through to a sibling.
    fields = [
        (i, node) for i, (node, role) in enumerate(path) if role in {"Edit", "ComboBox", "Spinner"}
    ]
    ancestors = path[: fields[0][0]] if fields else path
    for elem, _ in reversed(ancestors):
        if not _contains(elem.CachedBoundingRectangle, x, y):
            continue
        p = _pattern(elem, lib, "Scroll")
        if not p or not p.CurrentVerticallyScrollable:
            continue
        _validate_node(api, base, elem, x, y)
        for _, field in fields:
            _validate_node(api, base, field, x, y)
            if _SENSITIVE.search(field.CurrentClassName or ""):
                raise _Rejected(_PROTECTED)
        if steps > 0:
            amount = lib.ScrollAmount_SmallIncrement if steps < 3 else lib.ScrollAmount_LargeIncrement
        else:
            amount = lib.ScrollAmount_SmallDecrement if steps > -3 else lib.ScrollAmount_LargeDecrement
        if check:
            check()
        # Read progress from the exact scroll provider. A provider may
        # accept a command at the end of the page without moving at all.
        if receipt is not None:
            try:
                old = float(p.CurrentVerticalScrollPercent)
            except (*_UI_ERROR, AttributeError, TypeError):
                old = -1.0
            if old >= 0 and ((old >= 100 and steps > 0) or (old <= 0 and steps < 0)):
                receipt("edge", old, old)
                return True
            if check:
                check()
        _deliver(p.Scroll, lib.ScrollAmount_NoAmount, amount)
        if receipt is not None and 0 <= old <= 100:
            import time

            for wait in (0, 0.045, 0.08, 0.12):
                if wait:
                    time.sleep(wait)
                try:
                    new = float(p.CurrentVerticalScrollPercent)
                except (*_UI_ERROR, AttributeError, TypeError):
                    break
                if check:
                    check()
                if 0 <= new <= 100 and abs(new - old) > 0.000001:
                    receipt("position", old, new)
                    break
        return True
    if fields:
        raise _Rejected("输入框上方没有可滚动的容器")
    # A script-driven feed can handle WheelEvent without exposing ScrollPattern.
    # Only report a possible target when no provider was called, never on rejection.
    if receipt is not None and any(role == "Document" for _, role in path):
        node, role = path[-1]
        if role not in {"Slider", "ScrollBar", "Spinner"}:
            _validate_node(api, base, node, x, y)
            if check:
                check()
            receipt("document", 0, 0)
    return False


def scroll_at(hwnd, x, y, steps, check=None, *, receipt=None):
    try:
        if receipt is not None:
            return _query(_scroll_at, hwnd, x, y, steps, check, receipt)
        return _query(_scroll_at, hwnd, x, y, steps, check)
    except InterruptedError:
        raise
    except (comtypes.COMError, OSError) as exc:
        raise ValueError(_RECHECK) from exc


def _regions(api, lib, hwnd, start=None):
    root, kinds = _snapshot(api, lib, hwnd)
    if start is not None and not _contains(root.CachedBoundingRectangle, *start):
        raise _Rejected(_RECHECK)
    masked = []
    for _ in _walk(root, kinds, masked=masked, point=start):
        pass
    if start is not None and any(
        left <= start[0] < r and t <= start[1] < b for left, t, r, b in masked
    ):
        raise _Rejected(_PROTECTED)
    return masked


def _private_scene(api, lib, hwnd):
    """Check the visible protection flags without reading text or edit values.

    The drawing guard also excludes every document. That is not suitable
    for deciding whether a browser has a visible password field.
    """
    base, _ = _snapshot(api, lib, hwnd)
    stack = [base]
    limit = 3000
    while stack:
        n = stack.pop()
        if n.CachedIsOffscreen:
            continue
        if n.CachedIsPassword or _SENSITIVE.search(n.CachedClassName or ""):
            return True
        children = n.GetCachedChildren()
        if not children:
            continue
        amount = children.Length
        if amount > limit:
            return True
        limit -= amount
        stack.extend(children.GetElement(i) for i in range(amount))
    return False


def private_scene(hwnd):
    try:
        return _query(_private_scene, hwnd)
    except (*_UI_ERROR, AttributeError, TypeError):
        return True


def password_regions(hwnd: int, start=None) -> list[tuple[int, int, int, int]]:
    """Verify an optional start and collect excluded physical LTRB regions in one scan."""
    try:
        return _query(_regions, hwnd, start)
    except Exception as exc:
        raise ValueError("无法核实受保护输入区域，未授权绘图") from exc


def controls(hwnd: int, rect: tuple[int, int, int, int], limit: int = 48) -> list[dict]:
    """Return candidate click points in physical desktop pixels for an explicit window."""
    if not hwnd or limit <= 0 or rect[2] <= 0 or rect[3] <= 0:
        return []
    try:
        return _query(_inspect, hwnd, rect, min(limit, 128))
    except (comtypes.COMError, OSError, ValueError):
        return []


class _ThreadInfo(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("active", wintypes.HWND),
        ("focus", wintypes.HWND),
        ("capture", wintypes.HWND),
        ("menu", wintypes.HWND),
        ("move", wintypes.HWND),
        ("caret", wintypes.HWND),
        ("caret_rect", wintypes.RECT),
    ]


def _native_password():
    user = ctypes.windll.user32
    info = _ThreadInfo()
    info.size = ctypes.sizeof(info)
    if not user.GetGUIThreadInfo(0, ctypes.byref(info)) or not info.focus:
        return False
    handle = wintypes.HWND(info.focus)
    klass = ctypes.create_unicode_buffer(128)
    user.GetClassNameW(handle, klass, len(klass))
    if klass.value.lower() == "edit" or klass.value.lower().startswith("richedit"):
        return bool(user.GetWindowLongW(handle, -16) & 0x20)  # GWL_STYLE, ES_PASSWORD
    return False


def _focused(api, library):
    request = api.CreateCacheRequest()
    request.AddProperty(library.UIA_IsPasswordPropertyId)
    element = api.GetFocusedElementBuildCache(request)
    if not element:
        raise RuntimeError("无法确认焦点控件是否为密码框")
    return bool(element.CachedIsPassword)


def password_focused() -> bool:
    """Return True for a protected field. Treat exceptions/timeouts as unsafe to type."""
    return _native_password() or _query(_focused)
