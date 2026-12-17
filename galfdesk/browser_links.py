"""Visible document context for a verified browser window. No address bar or form values.

Runtime IDs and exact public URLs stay local for the existing dispatch-time recheck.
Only short labels, selection state and public host/path hints go to the planner.
"""

import re
from dataclasses import dataclass, field, replace
from urllib.parse import unquote, urlsplit

from . import accessibility as a
from .contract import contains_key
from .system_browser import _destination, is_browser

_FIELDS = {"Edit", "ComboBox", "Spinner", "Slider", "ToolBar"}
_SELECTABLE = {"TabItem", "MenuItem", "RadioButton", "Button", "CheckBox", "ListItem", "TreeItem"}
_PRIVATE = re.compile(
    r"(?:^|[\s./_-])(?:account|accounts|auth|login|logout|sign[-_]?in|profile[-_]?menu|user[-_]?menu|"
    r"avatar[-_]?menu|settings|private|wallet|billing|checkout|orders|inbox|messages|history|password|"
    r"credential|personal|address[-_]?bar|omnibox|autofill|form)(?:$|[\s./_-])",
    re.I,
)
_PARAM = re.compile(
    r"(?:[?&#;]|^)(?:[\w.-]*[_-])?(?:token|key|secret|signature|sig|session(?:id)?|sid|auth|password|"
    r"passcode|code|cookie|ticket|credential|account|uid|user[_-]?id|phone|email)\s*=",
    re.I,
)
_PRIVATE_TEXT = re.compile(
    r"https?://|[\w.+-]+@[\w.-]+\.\w+|\b1[3-9]\d{9}\b|账号|账户|验证码|个人中心|我的订单|我的消息|登录|手机号",
    re.I,
)
_ACTIVE = re.compile(r"(?:^|[-_])(?:active|selected|checked|current)$", re.I)
_NEGATIVE = re.compile(r"(?:^|[-_])(?:not|no|un|non)[-_]", re.I)
_ARIA = re.compile(
    r"(?:^|[\s;,])(?:aria-)?(selected|checked|pressed|current)\s*[:=]\s*['\"]?([\w-]+)", re.I
)


@dataclass(frozen=True)
class Link:
    href: str
    name: str
    box: tuple
    key: tuple
    parent: str = ""
    nearby: tuple = ()
    selected: bool = False

    @property
    def xy(self):
        x, y, w, h = self.box
        return x + w // 2, y + h // 2

    def hint(self, document):
        x, y = self.xy
        return dict(
            x=x,
            y=y,
            role="hyperlink",
            name=self.name,
            in_document=True,
            runtime_id=self.key,
            expected_href=self.href,
            expected_document=document,
        )


@dataclass(frozen=True)
class Document:
    url: str
    links: tuple
    headings: tuple = ()
    selected: tuple = ()
    marked: tuple = field(default=(), repr=False)


@dataclass
class _Group:
    # Hold the UIA object while its Python identity indexes this one cached walk.
    node: object
    labels: dict = field(default_factory=dict)
    targets: set = field(default_factory=set)


def _url(node, lib, hosts):
    """Only called for the document itself and actual links, never for edit controls."""
    try:
        pattern = a._pattern(node, lib, "Value")
        raw = pattern.CurrentValue if pattern else ""
        if not raw or len(raw) > 4096:
            return ""
        url = urlsplit(raw)
        if hosts is not None and url.netloc.lower() not in hosts:
            return ""
        if (
            _PRIVATE.search(url.hostname or "")
            or _PRIVATE.search(unquote(unquote(url.path)))
            or _PARAM.search(unquote(unquote(raw)))
        ):
            return ""
        # Validation is entirely local. Keep the original spelling for dispatch.
        if _destination("", raw):
            return raw
    except (*a._UI_ERROR, UnicodeError, TypeError):
        pass
    return ""


def _caption(node):
    try:
        name = a._label(node)
        if not (contains_key(name) or _PRIVATE_TEXT.search(name) or _PARAM.search(name)):
            return name
    except a._UI_ERROR:
        pass
    return ""


def _selected(node, role):
    """Explicit accessibility state wins over generic CSS class modifiers."""
    if role in _SELECTABLE or role == "Hyperlink" or getattr(node, "CachedAriaRole", ""):
        try:
            attrs = _ARIA.findall(getattr(node, "CurrentAriaProperties", "") or "")
            if attrs:
                return any(
                    value.lower() in {"true", "1", "page", "step", "location", "date", "time"}
                    for _, value in attrs
                )
        except a._UI_ERROR:
            pass
    return any(
        _ACTIVE.search(c) and not _NEGATIVE.search(c) for c in (node.CachedClassName or "").split()
    )


def _blocked(node, role):
    return (
        role in _FIELDS
        or getattr(node, "CachedIsPassword", False)
        or (getattr(node, "CachedAriaRole", "") or "").lower()
        in {"form", "textbox", "searchbox", "combobox", "spinbutton"}
        or _PRIVATE.search(node.CachedClassName or "")
    )


def _read(api, lib, hwnd, pid, rect, hosts, *, tree=None):
    base, kinds = tree if tree is not None else a._snapshot(api, lib, hwnd)
    if base.CachedProcessId != pid:
        raise ValueError("目标浏览器已更换")
    doc = None
    url = ""
    rows, headings, selected, marked = [], {}, {}, []
    groups = {}
    inspected = {}

    def blocked(node, role):
        # Descendants share the same cached UIA wrappers. Read each ancestor's
        # metadata once, keeping it alive until the end of the snapshot.
        ident = id(node)
        if ident not in inspected:
            inspected[ident] = (node, _blocked(node, role))
        return inspected[ident][1]

    left, top, width, height = rect
    for path in a._walk(base, kinds):
        node, role = path[-1]
        if role not in {"Document", "Hyperlink", "Text", *_SELECTABLE}:
            continue
        if role == "Document":
            if doc is None and a._center(node.CachedBoundingRectangle, rect):
                # Occluded Chromium can expose an empty WebView wrapper beside
                # the real document. Never treat a rejected actual URL as empty.
                if (
                    node.CachedClassName == "WebView"
                    and base.CachedClassName == "Chrome_WidgetWin_1"
                    and a._pattern(node, lib, "Value") is None
                ):
                    continue
                if any(r == "Document" or blocked(n, r) for n, r in path[:-1]):
                    continue
                if blocked(node, role) or not (url := _url(node, lib, hosts)):
                    return Document("", ())
                doc = node
            continue
        if doc is None:
            continue
        start = next((i for i, (n, _) in enumerate(path) if n is doc), None)
        if start is None:
            continue
        branch = path[start + 1 :]
        if any(r == "Document" or blocked(n, r) for n, r in branch):
            continue
        bounds = node.CachedBoundingRectangle
        center = a._center(bounds, rect)
        if not center:
            continue
        parents = branch[:-1]
        if role == "Text" and any(r == "Hyperlink" for _, r in parents):
            continue
        ancestry = []
        if role in ("Text", "Hyperlink"):
            for parent, kind in reversed(parents[-6:]):
                if kind in ("List", "Tree", "DataGrid", "Menu", "Tab"):
                    break
                ident = id(parent)
                if ident not in groups:
                    groups[ident] = _Group(parent)
                ancestry.append(groups[ident])
        if role == "Hyperlink":
            link = _url(node, lib, hosts)
            for group in ancestry:
                group.targets.add(link or id(node))
            if not link:
                continue
        state = _selected(node, role)
        if role in _SELECTABLE and not state:
            continue
        label = _caption(node)
        if not label:
            continue
        if role == "Text" and not state:
            # A static label can be the sole child of a selected, non-interactive wrapper.
            state = any(
                _selected(n, r) for n, r in parents[-2:] if r in ("Group", "Pane", "Custom", "")
            )
        if state:
            selected.setdefault(label, None)
        if role in _SELECTABLE:
            if key := a._runtime_id(node, lib):
                marked.append((key, role.lower(), label, *center))
            continue
        if role == "Text":
            if len(label) <= 45 and len(headings) < 100:
                headings.setdefault(label, None)
            for group in ancestry:
                group.labels.setdefault(label, None)
            continue
        key = a._runtime_id(node, lib)
        if key:
            trail = " ".join(n.CachedClassName or "" for n, _ in path[-6:])
            x, y = max(left, bounds.left), max(top, bounds.top)
            w, h = min(left + width, bounds.right) - x, min(top + height, bounds.bottom) - y
            rows.append((Link(link, label, (x, y, w, h), key, trail, selected=state), ancestry))
    links = []
    for row, ancestry in rows:
        # Walk nearest parents only, never borrowing text across sibling cards.
        nearby = {}
        for group in ancestry:
            if len(group.targets) != 1:
                break
            nearby.update(group.labels)
        nearby.pop(row.name, None)
        links.append(replace(row, nearby=tuple(nearby)[:6]))
    return Document(url, tuple(links), tuple(headings), tuple(selected)[:16], tuple(marked))


def _public_target(href):
    """Show only an origin and a short public path. Never expose a query or fragment."""
    parsed = urlsplit(href)
    path = unquote(unquote(parsed.path))
    if (
        not path.isprintable()
        or contains_key(path)
        or _PRIVATE.search(path)
        or _PRIVATE_TEXT.search(path)
        or re.search(r"[%@;?=&:#\\]|[a-zA-Z0-9_-]{28,}|(?:^|/)\d{11,}(?:/|$)", path)
    ):
        return ""
    return parsed.hostname + path[:100]


class PageRows(list):
    """Local immutable-by-convention hint batch; never pass raw nodes across COM apartments."""

    def __init__(self, items, page):
        super().__init__(items)
        self.page = page


def _visible_quantities(tree, rect):
    # Only static labels from the same visible web document. No form, account
    # fields, raw text dumps, passwords, URLs or identifiers.
    output = []
    for path in a._walk(*tree):
        node, role = path[-1]
        if role != "Text" or not any(k == "Document" for _, k in path):
            continue
        if not a._center(node.CachedBoundingRectangle, rect) or any(_blocked(n, k) for n, k in path):
            continue
        value = _caption(node)
        if (
            value
            and len(value) <= 55
            and re.search(r"[0-9]", value)
            and not re.search(
                r"[0-9]{5,}|[_@=:]|(?:电话|地址|账号|余额|密码|财务|卡号|证件|身份证|认证|订单|验证)",
                value,
            )
            and value not in output
        ):
            output.append(value)
        if len(output) >= 12:
            break
    return output


def _combined(api, lib, hwnd, pid, rect, limit, quantities=False):
    tree = a._snapshot(api, lib, hwnd)
    if tree[0].CachedProcessId != pid:
        raise ValueError("目标浏览器已更换")
    rows = a._inspect(api, lib, hwnd, rect, limit, tree=tree)
    try:
        doc = _read(api, lib, hwnd, pid, rect, None, tree=tree)
        joined, page = _join(doc, rows)
        if quantities:
            page["visible_numbers"] = _visible_quantities(tree, rect)
        return PageRows(joined, page)
    except a._UI_ERROR:
        return PageRows(rows, {})


def inspect_window(info, rect, limit, quantities=False):
    if not is_browser(info):
        return PageRows(a.controls(info["hwnd"], rect, limit), {})
    try:
        return a._query(_combined, info["hwnd"], info["pid"], rect, min(limit, 128), quantities)
    except a._UI_ERROR:
        return PageRows([], {})


def enrich(hwnd, pid, rect, items):
    """Join to a verified browser's existing controls without adding or re-targeting any."""
    try:
        doc = a._query(_read, hwnd, pid, rect, None)
    except a._UI_ERROR as error:
        raise ValueError("页面控件正在更新，需重新读取") from error
    return _join(doc, items)


def _join(doc, items):
    links = {}
    for row in doc.links:
        # Duplicated IDs do not identify a unique target.
        links[row.key] = row if row.key not in links else None
    marked = set(doc.marked)
    result = []
    for original in items:
        item = original.copy()
        result.append(item)
        if not item.get("in_document") or not item.get("runtime_id"):
            continue
        for field_name in ("expected_href", "expected_document", "nearby", "public_target", "selected"):
            item.pop(field_name, None)
        key = tuple(item["runtime_id"])
        role, name, xy = item.get("role"), item.get("name"), (item.get("x"), item.get("y"))
        if (key, role, name, *xy) in marked:
            item["selected"] = True
        row = links.get(key)
        if role == "hyperlink" and row and (row.name, row.xy) == (name, xy):
            item.update(expected_href=row.href, expected_document=doc.url)
            if target := _public_target(row.href):
                item["public_target"] = target
            if row.nearby:
                item["nearby"] = list(row.nearby)
            if row.selected:
                item["selected"] = True
    return result, {"selected": list(doc.selected), "headings": list(doc.headings[:32])}


def read(io, win, hosts):
    current = io.window_info(win["hwnd"])
    if current.get("pid") != win["pid"] or not is_browser(current):
        raise ValueError("无法核实原浏览器窗口")
    rect = io.window_rect(win["hwnd"])
    try:
        result = a._query(_read, win["hwnd"], win["pid"], rect, hosts)
    except a._UI_ERROR as error:
        raise ValueError("页面控件正在更新，需重新读取") from error
    if io.window_info(win["hwnd"]).get("pid") != win["pid"] or io.window_rect(win["hwnd"]) != rect:
        raise ValueError("读取链接时窗口已变化")
    return result
