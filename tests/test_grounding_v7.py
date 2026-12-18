"""Pure fake trees and mocked HWND metadata: no real window, input or COM activation."""

from types import SimpleNamespace as NS

import pytest

from galfdesk import accessibility as a
from galfdesk import background as bg


def node(role, box, name="", children=(), *, key=1, pid=100, klass="", focus=False):
    bounds = NS(left=box[0], top=box[1], right=box[2], bottom=box[3])
    return NS(
        CachedControlType=role,
        CachedClassName=klass,
        CachedAriaRole="",
        CachedBoundingRectangle=bounds,
        CachedProcessId=pid,
        CachedIsPassword=False,
        CachedIsEnabled=True,
        CachedIsOffscreen=False,
        CachedHasKeyboardFocus=focus,
        CurrentName=name,
        CurrentClassName=klass,
        CurrentIsEnabled=True,
        CurrentProcessId=pid,
        CurrentIsPassword=False,
        CurrentIsOffscreen=False,
        CurrentBoundingRectangle=bounds,
        GetRuntimeId=lambda: (42, key),
        GetCachedPropertyValue=lambda prop: (42, key),
        GetCachedChildren=lambda: (
            NS(Length=len(children), GetElement=children.__getitem__) if children else None
        ),
    )


def tree(monkeypatch, children):
    root = node("Window", (0, 0, 1200, 800), children=children, klass="Chrome_WidgetWin_1", key=0)
    kinds = {role: role for role in a._TYPES}
    lib = NS(UIA_RuntimeIdPropertyId=30000)
    caches = []

    def capture(api, lib, hwnd):
        caches.append(hwnd)
        return root, kinds

    monkeypatch.setattr(a, "_snapshot", capture)
    api = NS(RawViewWalker=NS(GetParentElement=lambda _: root), CompareElements=lambda x, y: x is y)
    return api, lib, caches


@pytest.mark.parametrize("role", ["Button", "Hyperlink", "TabItem"])
def test_center_prefers_semantic_child_over_focused_document(monkeypatch, role):
    child = node(role, (500, 350, 700, 450), "打开", key=7)
    doc = node("Document", (0, 0, 1200, 800), children=(child,), focus=True)
    api, lib, caches = tree(monkeypatch, (doc,))
    hints = a._inspect(api, lib, 1, (0, 0, 1200, 800), 48)
    assert len(hints) == 1
    hint = hints[0]
    assert (hint["role"], hint["x"], hint["y"]) == (role.lower(), 600, 400)
    assert hint["runtime_id"] == (42, 7)
    assert hint["in_document"] is True and hint["parent"] == "document"
    hit = a._path_at(api, lib, 1, hint["x"], hint["y"])
    assert hit[-1][0] is child
    assert len(caches) == 2


def test_document_links_survive_crowded_chrome_and_readonly_document(monkeypatch):
    tabs = [node("TabItem", (i * 12, 0, i * 12 + 10, 30), f"tab {i}") for i in range(80)]
    address = node("Edit", (50, 34, 940, 72), "private-address", focus=True, key=11)
    search = node("Edit", (60, 108, 700, 146), "private-search", key=12)
    title = node("Text", (320, 397, 610, 420), "readable")
    link = node("Hyperlink", (315, 391, 712, 440), "查询结果", children=(title,), key=13)
    document = node("Document", (0, 77, 1200, 800), children=(link, search))
    api, lib, caches = tree(monkeypatch, (*tabs, address, document))
    items = a._inspect(api, lib, 1, (0, 0, 1200, 800), 48)
    assert len(items) == 48 and items[0]["name"] == "查询结果"
    assert "private" not in repr(items)
    editors = [h for h in items if h["role"] == "edit"]
    assert [h.get("in_document", False) for h in editors] == [False, True]
    delivered = []

    def pattern(target, _, kind):
        if target is link and kind == "Invoke":
            return NS(Invoke=lambda: delivered.append("link"))
        pytest.fail("read-only document or address bar received a click")

    monkeypatch.setattr(a, "_pattern", pattern)
    a._dispatch(api, lib, 1, items[0]["x"], items[0]["y"], None, None, None)
    assert delivered == ["link"] and len(caches) == 2


def test_overlapping_password_always_blocks(monkeypatch):
    blocked = node("Edit", (0, 0, 600, 400), key=9)
    blocked.CachedIsPassword = True
    link = node("Hyperlink", (25, 30, 85, 62), "链接")
    api, lib, _ = tree(monkeypatch, (link, blocked))
    with pytest.raises(ValueError, match="敏感"):
        a._dispatch(api, lib, 1, 55, 46, None, None, None)


@pytest.mark.parametrize(
    "mode", ["exact", "different", "unreadable", "sensitive", "changed", "password"]
)
def test_editor_receipt_only_after_safe_exact_match(monkeypatch, mode):
    editor = node("Edit", (0, 0, 500, 100), key=4)
    api, lib, caches = tree(monkeypatch, (editor,))
    writes = []
    reads = []

    class Pattern:
        CurrentIsReadOnly = False

        def SetValue(self, text):
            writes.append(text)
            if mode == "password":
                editor.CurrentIsPassword = True
            if mode == "changed":
                editor.GetRuntimeId = lambda: (1, 5)
            if mode == "sensitive":
                editor.CurrentClassName = "CredentialField"

        @property
        def CurrentValue(self):
            reads.append(1)
            if mode == "unreadable":
                raise OSError
            return "other" if mode == "different" else "new"

    monkeypatch.setattr(a, "_pattern", lambda *_: Pattern())
    monkeypatch.setattr(a, "_query", lambda fn, *args: fn(api, lib, *args))
    io = bg.BackgroundDesktop()
    root = bg._Window(1, 100, 20, "chrome_widgetwin_1", 0)
    monkeypatch.setattr(io, "_validate", lambda item: root)
    monkeypatch.setattr(io, "_at_point", lambda x, y: (root, (x, y)))
    monkeypatch.setattr(io, "_invoke", bg.BackgroundDesktop._invoke.__wrapped__.__get__(io))
    io._invoke(root, 20, 40)
    assert io._semantic[-1] == (42, 4) and not reads
    io.press("ctrl+a")
    io.type_text("new")
    assert io.last_value_verified is (mode == "exact")
    assert writes == ["new"]
    assert bool(reads) is (mode in ("exact", "different", "unreadable"))
    assert len(caches) == 2
    io.reset_input()
    assert not io.last_value_verified


@pytest.mark.parametrize(
    "case", ["valid", "foreign", "enabled", "non_chromium", "password", "reparented", "nested"]
)
def test_disabled_chromium_gpu_host_is_never_sent_input(monkeypatch, case):
    io = bg.BackgroundDesktop()
    cls = "chrome_widgetwin_1" if case != "non_chromium" else "other"
    root = bg._Window(1, 100, 50, cls, 0)
    monkeypatch.setattr(io, "_validate", lambda item=None: root)
    monkeypatch.setattr(bg, "_local", lambda *args: (11, 13))
    monkeypatch.setattr(bg.gui, "ChildWindowFromPointEx", lambda *args: 2)
    monkeypatch.setattr(bg.gui, "IsWindow", lambda h: True)
    monkeypatch.setattr(bg.gui, "IsWindowVisible", lambda h: True)
    monkeypatch.setattr(bg.gui, "IsWindowEnabled", lambda h: case == "enabled")
    monkeypatch.setattr(
        bg.gui, "GetClassName", lambda h: "Edit" if case == "password" else "Intermediate D3D Window"
    )
    monkeypatch.setattr(bg.gui, "GetParent", lambda h: 4 if case == "reparented" else 1)
    monkeypatch.setattr(bg.gui, "GetAncestor", lambda *_: 1)
    monkeypatch.setattr(bg.gui, "GetWindow", lambda *_: 4 if case == "nested" else 0)
    monkeypatch.setattr(bg.gui, "GetDlgCtrlID", lambda h: 10)
    monkeypatch.setattr(bg.process, "GetWindowThreadProcessId", lambda h: (50, 200))
    monkeypatch.setattr(
        io,
        "window_info",
        lambda h: dict(pid=h * 100, exe="other.exe" if case == "foreign" and h == 2 else "chrome.exe"),
    )
    monkeypatch.setattr(bg, "_send_to", lambda *_: pytest.fail("foreign window received input"))
    monkeypatch.setattr(io, "_at_point", bg.BackgroundDesktop._at_point.__wrapped__.__get__(io))
    invoked = []
    monkeypatch.setattr(io, "_invoke", lambda item, x, y: invoked.append(item.hwnd))
    if case == "valid":
        io.click(11, 13)
        assert invoked == [1]
    else:
        with pytest.raises(ValueError):
            io.click(11, 13)
        assert not invoked


def test_same_size_siblings_keep_the_same_dispatch_order(monkeypatch):
    first = node("Button", (25, 25, 85, 75), "first", key=9)
    focused = node("Button", (25, 25, 85, 75), "second", key=11, focus=True)
    api, lib, _ = tree(monkeypatch, (first, focused))
    hints = a._inspect(api, lib, 1, (0, 0, 1200, 800), 48)
    assert [x["name"] for x in hints] == ["first"]
    assert a._path_at(api, lib, 1, 55, 50)[-1][0] is first


def test_stroke_preflight_single_scan_covers_start_and_path(monkeypatch):
    secret = node("Edit", (0, 0, 200, 200))
    secret.CachedIsPassword = True
    disabled = node("Button", (400, 0, 500, 100))
    disabled.CachedIsEnabled = False
    api, lib, caches = tree(monkeypatch, (secret, disabled))
    monkeypatch.setattr(a, "_query", lambda fn, *args: fn(api, lib, *args))
    io = bg.BackgroundDesktop()
    io._root = bg._Window(1, 100, 17, "canvas", 0)
    monkeypatch.setattr(io, "_surface", lambda *args, **kwargs: True)
    monkeypatch.setattr(io, "_validate", lambda *_: io._root)
    check = bg.BackgroundDesktop._check_surface.__wrapped__
    assert check(io, io._root, (300, 120), path=True) == [(0, 0, 200, 200)]
    assert caches == [1]
    for bad in [(60, 60), (440, 50), (-10, 40)]:
        with pytest.raises(ValueError):
            check(io, io._root, bad, path=True)


def chrome_bridge(
    monkeypatch, *, browser="BrowserView", host="Chrome_RenderWidgetHostHWND", extra=False
):
    """One background Chrome tree. An inactive native pane still hosts live page controls."""
    address = node("Edit", (50, 40, 1100, 85), "private-url", focus=True, key=111)
    toolbar = node("ToolBar", (0, 0, 1200, 90), children=(address,), key=110)
    link = node("Hyperlink", (140, 345, 480, 385), "详情", key=200)
    search = node("Edit", (120, 155, 580, 220), "private-input", key=201)
    doc = node("Document", (0, 90, 1200, 800), children=(link, search), key=202)
    children = (doc, node("Text", (100, 500, 160, 520), "other")) if extra else (doc,)
    bridge = node("Pane", (0, 90, 1200, 800), klass=host, children=children, key=203)
    bridge.CachedIsEnabled = bridge.CurrentIsEnabled = False
    view = node("Pane", (0, 0, 1200, 800), klass=browser, children=(toolbar, bridge), key=204)
    api, lib, _ = tree(monkeypatch, (view,))
    root, _ = a._snapshot(api, lib, 1)
    parents = {
        id(link): doc,
        id(search): doc,
        id(doc): bridge,
        id(bridge): view,
        id(address): toolbar,
        id(toolbar): view,
        id(view): root,
    }
    api.RawViewWalker.GetParentElement = lambda item: parents[id(item)]
    return NS(
        api=api,
        lib=lib,
        root=root,
        view=view,
        bridge=bridge,
        doc=doc,
        link=link,
        search=search,
        address=address,
    )


def test_disabled_render_host_preserves_page_click_without_clicking_host(monkeypatch):
    c = chrome_bridge(monkeypatch)
    items = a._inspect(c.api, c.lib, 1, (0, 0, 1200, 800), 48)
    target = next(item for item in items if item["name"] == "详情")
    assert target["in_document"] and target["role"] == "hyperlink"
    assert not any(item.get("runtime_id") == (42, 203) for item in items)
    calls = []

    def pattern(element, _, kind):
        assert element is c.link and kind == "Invoke"
        return NS(Invoke=lambda: calls.append("link"))

    monkeypatch.setattr(a, "_pattern", pattern)
    a._dispatch(c.api, c.lib, 1, target["x"], target["y"], None, None, lambda: calls.append("checked"))
    assert calls == ["checked", "link"]
    assert a._regions(c.api, c.lib, 1) == [(50, 40, 1100, 85), (0, 90, 1200, 800)]


@pytest.mark.parametrize(
    "bad",
    [
        "other_root",
        "wrong_container",
        "generic_disabled",
        "another_child",
        "disabled_link",
        "disabled_document",
        "offscreen_document",
        "protected_host",
        "protected_link",
        "foreign_host",
        "foreign_document",
        "foreign_link",
    ],
)
def test_bridge_exception_never_unblocks_other_controls(monkeypatch, bad):
    c = chrome_bridge(
        monkeypatch,
        browser="OtherView" if bad == "wrong_container" else "BrowserView",
        host="GenericPane" if bad == "generic_disabled" else "Chrome_RenderWidgetHostHWND",
        extra=bad == "another_child",
    )
    if bad == "other_root":
        c.root.CachedClassName = "Generic_Window"
    elif bad == "offscreen_document":
        c.doc.CachedIsOffscreen = True
    elif bad.startswith(("disabled_", "protected_", "foreign_")):
        mode, key = bad.split("_")
        target = {"host": c.bridge, "document": c.doc, "link": c.link}[key]
        if mode == "disabled":
            target.CachedIsEnabled = target.CurrentIsEnabled = False
        elif mode == "protected":
            target.CachedIsPassword = target.CurrentIsPassword = True
        else:
            target.CachedProcessId = target.CurrentProcessId = 999
    monkeypatch.setattr(a, "_pattern", lambda *_: pytest.fail("protected branch dispatched"))
    items = a._inspect(c.api, c.lib, 1, (0, 0, 1200, 800), 48)
    assert not any(item["name"] == "详情" for item in items)
    with pytest.raises(ValueError) as error:
        a._dispatch(c.api, c.lib, 1, 310, 365, None, None, None)
    assert not isinstance(error.value, a.NoTarget)


@pytest.mark.parametrize("change", ["disabled", "foreign_ancestor", "password_ancestor"])
def test_page_dispatch_rechecks_live_control_and_ancestry(monkeypatch, change):
    c = chrome_bridge(monkeypatch)
    if change == "disabled":
        c.link.CurrentIsEnabled = False
    elif change == "foreign_ancestor":
        c.bridge.CurrentProcessId = 888
    else:
        c.doc.CurrentIsPassword = True
    monkeypatch.setattr(a, "_pattern", lambda *_: NS(Invoke=lambda: pytest.fail("stale link")))
    with pytest.raises(ValueError):
        a._dispatch(c.api, c.lib, 1, 310, 365, None, None, None)


def test_address_bar_is_not_page_input_even_if_focused(monkeypatch):
    c = chrome_bridge(monkeypatch)
    items = a._inspect(c.api, c.lib, 1, (0, 0, 1200, 800), 48)
    fields = [h for h in items if h["role"] == "edit"]
    assert len(fields) == 2 and "private-" not in str(fields)
    (page,) = [h for h in fields if h.get("in_document")]
    (address,) = [h for h in fields if "in_document" not in h]
    assert page["runtime_id"] == (42, 201) and address["runtime_id"] == (42, 111)
    writes = []

    def pattern(el, _, kind):
        assert kind == "Value" and (el is c.address or el is c.search)
        return NS(
            CurrentIsReadOnly=False, SetValue=lambda text: writes.append((el.GetRuntimeId(), text))
        )

    monkeypatch.setattr(a, "_pattern", pattern)
    identity = a._dispatch(c.api, c.lib, 1, page["x"], page["y"], None, None, None)
    with pytest.raises(ValueError):
        a._dispatch(c.api, c.lib, 1, address["x"], address["y"], identity, "错误目标", None)
    a._dispatch(c.api, c.lib, 1, page["x"], page["y"], identity, "用户输入", None)
    assert writes == [((42, 201), "用户输入")]


def test_a_web_text_box_shows_the_label_the_page_ties_to_it(monkeypatch):
    c = chrome_bridge(monkeypatch)
    c.search.CurrentLabeledBy = NS(CurrentName="姓名")
    items = a._inspect(c.api, c.lib, 1, (0, 0, 1200, 800), 48)
    (page,) = [h for h in items if h["role"] == "edit" and h.get("in_document")]
    assert page.get("label") == "姓名" and "private-" not in str(items)  # its own name stays hidden
