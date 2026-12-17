"""Read-only hit testing against synthetic UIA paths and Chromium window metadata."""

from pathlib import PureWindowsPath
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from galfdesk import accessibility as a
from galfdesk import background as bg
from galfdesk import launcher

POINT = (100, 100)
KINDS = {k: k for k in ("Window", "Group", "Pane", "Button", "Text")}


def node(role, *, parent=None, right=False):
    box = NS(left=400 if right else 0, top=0, right=800, bottom=350)
    children = []
    item = NS(
        CachedControlType=role,
        CachedClassName="",
        CachedAriaRole="",
        CachedBoundingRectangle=box,
        CachedProcessId=21,
        CachedIsPassword=False,
        CachedIsOffscreen=False,
        CachedIsEnabled=True,
        CurrentProcessId=21,
        CurrentIsPassword=False,
        CurrentIsOffscreen=False,
        CurrentIsEnabled=True,
        CurrentClassName="",
        CurrentBoundingRectangle=box,
        parent=parent,
        children=children,
        GetCachedChildren=lambda: NS(Length=len(children), GetElement=children.__getitem__),
    )
    if parent:
        parent.children.append(item)
    return item


def branch(root, depth, *, right=False):
    assert depth >= 2
    parent = root
    for _ in range(depth - 2):
        parent = node("Group", parent=parent, right=right)
    return node("Button", parent=parent, right=right)


@pytest.fixture
def tree(monkeypatch):
    root = node("Window")
    api = NS(
        RawViewWalker=NS(GetParentElement=lambda item: item.parent), CompareElements=lambda x, y: x is y
    )
    monkeypatch.setattr(a, "_snapshot", lambda *_: (root, KINDS))
    monkeypatch.setattr(a, "_deliver", lambda *_: pytest.fail("no control may be invoked"))
    return root, api


@pytest.mark.parametrize("depth", [40, 41, 80, 128])
@pytest.mark.parametrize("deep_first", [True, False])
def test_unrelated_branch_does_not_invalidate_shallow_hit(tree, depth, deep_first):
    root, api = tree
    branch(root, depth, right=True)
    target = branch(root, 3)
    if not deep_first:
        root.children.reverse()
    hit = a._path_at(api, None, 1, *POINT)
    assert hit[-1][0] is target
    a._validate_node(api, root, target, *POINT)


@pytest.mark.parametrize("depth", [40, 41, 128])
def test_leaf_with_empty_child_collection_at_boundary_is_complete(tree, depth):
    root, api = tree
    target = branch(root, depth)
    hit = a._path_at(api, None, 1, *POINT)
    assert len(hit) == depth and hit[-1][0] is target
    a._validate_node(api, root, target, *POINT)


def test_incomplete_subtree_and_parent_chain_fail_closed(tree):
    root, api = tree
    target = branch(root, 129)
    with pytest.raises(a.UnresolvedTarget):
        a._path_at(api, None, 1, *POINT)
    with pytest.raises(a._Rejected):
        a._validate_node(api, root, target, *POINT)
    with pytest.raises(a.UnresolvedTarget):
        list(a._walk(root, KINDS, masked=[]))


def test_node_budget_is_independent_of_depth(tree):
    root, api = tree
    root.GetCachedChildren = lambda: NS(
        Length=a._MAX_NODES + 1, GetElement=lambda _: pytest.fail("over budget")
    )
    with pytest.raises(a.UnresolvedTarget):
        a._path_at(api, None, 1, *POINT)


@pytest.mark.parametrize(
    "field,value", [("IsPassword", True), ("ProcessId", 321), ("IsEnabled", False)]
)
def test_deep_untrusted_ancestor_refused_even_above_a_real_button(tree, field, value):
    root, api = tree
    target = branch(root, 91)
    ancestor = target.parent
    setattr(ancestor, "Cached" + field, value)
    with pytest.raises(a._Rejected):
        a._path_at(api, None, 1, *POINT)
    setattr(ancestor, "Current" + field, value)
    with pytest.raises(a._Rejected):
        a._validate_node(api, root, target, *POINT)


@pytest.fixture
def plane(monkeypatch):
    root = bg._Window(11, 71, 18, "chrome_widgetwin_1", 0)
    owner = PureWindowsPath(r"C:\Example\DesktopClient.exe")
    images = {71: owner, 81: owner}
    gui = NS(
        IsWindowVisible=Mock(return_value=True),
        IsWindowEnabled=Mock(return_value=False),
        GetClassName=Mock(return_value="Intermediate D3D Window"),
        GetParent=Mock(return_value=11),
        GetAncestor=Mock(return_value=11),
        GetWindow=Mock(return_value=0),
        ChildWindowFromPointEx=Mock(return_value=12),
    )
    io = bg.BackgroundDesktop()
    metadata = {11: dict(pid=71, exe="DesktopClient.exe"), 12: dict(pid=81, exe="desktopclient.exe")}
    pid = Mock(return_value=(19, 81))
    monkeypatch.setattr(bg, "gui", gui)
    monkeypatch.setattr(bg, "process", NS(GetWindowThreadProcessId=pid))
    monkeypatch.setattr(bg, "_local", lambda h, pt: pt)
    monkeypatch.setattr(
        bg, "_send_to", lambda *_: pytest.fail("never send a message to a render layer")
    )
    monkeypatch.setattr(io, "window_info", lambda h: metadata[h])
    monkeypatch.setattr(io, "_validate", lambda item=None: root)
    monkeypatch.setattr(launcher, "_image", images.get)
    return NS(io=io, root=root, gui=gui, images=images, pid=pid, metadata=metadata)


def test_matching_non_browser_chromium_layer_resolves_only_to_root(plane):
    item, xy = bg.BackgroundDesktop._at_point.__wrapped__(plane.io, *POINT)
    assert item is plane.root and xy == POINT


@pytest.mark.parametrize(
    "case",
    [
        "different_path",
        "missing",
        "relative",
        "renamed",
        "moved",
        "pid_changed",
        "enabled",
        "nested",
        "foreign_root",
    ],
)
def test_same_basename_alone_never_authorizes_composition_plane(plane, case):
    if case == "different_path":
        plane.images[81] = PureWindowsPath(r"D:\Other\DesktopClient.exe")
    elif case == "missing":
        plane.images[81] = None
    elif case == "relative":
        plane.images[71] = plane.images[81] = PureWindowsPath("DesktopClient.exe")
    elif case == "renamed":
        plane.images[71] = plane.images[81] = PureWindowsPath(r"C:\Example\Another.exe")
    elif case == "moved":
        plane.gui.GetParent.side_effect = [11, 99]
    elif case == "pid_changed":
        plane.pid.side_effect = [(19, 81), (19, 82)]
    elif case == "enabled":
        plane.gui.IsWindowEnabled.side_effect = [False, True]
    elif case == "nested":
        plane.gui.GetWindow.return_value = 14
    elif case == "foreign_root":
        plane.gui.GetAncestor.return_value = 17
    assert not plane.io._composition_plane(plane.root, 11, 12)
