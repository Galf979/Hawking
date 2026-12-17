"""Synthetic UIA trees only. No real COM, window handles, input or network."""

from types import SimpleNamespace as NS

import pytest

from galfdesk import accessibility as a

LIB = NS(
    ScrollAmount_NoAmount=2,
    ScrollAmount_SmallDecrement=1,
    ScrollAmount_LargeDecrement=0,
    ScrollAmount_SmallIncrement=4,
    ScrollAmount_LargeIncrement=3,
)
FULL = (0, 0, 1000, 700)
POINT = (400, 250)


def node(kind, *children, box=(290, 220, 590, 280), label="操作", pid=44, klass=""):
    bounds = NS(left=box[0], top=box[1], right=box[2], bottom=box[3])
    element = NS(
        CachedBoundingRectangle=bounds,
        CurrentBoundingRectangle=bounds,
        CachedControlType=kind,
        CachedAriaRole="",
        CachedClassName=klass,
        CurrentClassName=klass,
        CachedIsOffscreen=False,
        CurrentIsOffscreen=False,
        CachedIsEnabled=True,
        CurrentIsEnabled=True,
        CachedIsPassword=False,
        CurrentIsPassword=False,
        CachedProcessId=pid,
        CurrentProcessId=pid,
        CurrentName=label,
        patterns={},
        GetCachedChildren=lambda: (
            NS(Length=len(children), GetElement=children.__getitem__) if children else None
        ),
    )
    for child in children:
        child.parent = element
    return element


def tree(monkeypatch, *branches):
    base = node("Window", *branches, box=FULL)
    api = NS(
        RawViewWalker=NS(GetParentElement=lambda n: n.parent),
        CompareElements=lambda first, second: first is second,
    )
    monkeypatch.setattr(a, "_snapshot", lambda *_: (base, {name: name for name in a._TYPES}))
    monkeypatch.setattr(a, "_pattern", lambda candidate, lib, kind: candidate.patterns.get(kind))
    return api


def dispatch(api, check=None):
    return a._dispatch(api, LIB, 10, *POINT, None, None, check)


@pytest.mark.parametrize("role", ["Edit", "Spinner", "ComboBox"])
@pytest.mark.parametrize(
    "steps,amount", [(1, 4), (2, 4), (3, 3), (8, 3), (-1, 1), (-2, 1), (-3, 0), (-8, 0)]
)
def test_only_scroll_parent_of_input(monkeypatch, role, steps, amount):
    field = node(role)
    document = node("Document", field, box=FULL)
    api = tree(monkeypatch, document)
    calls = []
    field.patterns["Scroll"] = NS(
        CurrentVerticallyScrollable=True, Scroll=lambda *_: pytest.fail("editor")
    )
    document.patterns["Scroll"] = NS(
        CurrentVerticallyScrollable=True, Scroll=lambda *v: calls.append(v)
    )
    assert a._scroll_at(api, LIB, 10, *POINT, steps, lambda: calls.append("checked"))
    assert calls == ["checked", (LIB.ScrollAmount_NoAmount, amount)]


@pytest.mark.parametrize(
    "mark,value",
    [
        ("CachedIsPassword", True),
        ("CurrentIsPassword", True),
        ("CurrentProcessId", 888),
        ("CachedProcessId", 888),
        ("CurrentClassName", "CredentialField"),
        ("CurrentIsEnabled", False),
        ("CachedIsEnabled", False),
        ("CurrentIsOffscreen", True),
    ],
)
def test_input_protections_apply_to_ancestor_scroll(monkeypatch, mark, value):
    field = node("Edit")
    setattr(field, mark, value)
    doc = node("Document", field, box=FULL)
    doc.patterns["Scroll"] = NS(
        CurrentVerticallyScrollable=True, Scroll=lambda *_: pytest.fail("blocked")
    )
    api = tree(monkeypatch, doc)
    with pytest.raises(a._Rejected):
        a._scroll_at(api, LIB, 10, *POINT, 1, None)


def test_no_scroll_in_other_branch_even_if_same_point(monkeypatch):
    document = node("Document", box=FULL)
    document.patterns["Scroll"] = NS(
        CurrentVerticallyScrollable=True, Scroll=lambda *_: pytest.fail("sibling")
    )
    overlay = node("Button")
    api = tree(monkeypatch, document, overlay)
    assert a._scroll_at(api, LIB, 10, *POINT, 1, None) is False
    api = tree(monkeypatch, document, node("Edit"))
    with pytest.raises(a._Rejected):
        a._scroll_at(api, LIB, 10, *POINT, 1, None)


@pytest.mark.parametrize("role", ["Text", "Pane", "Group"])
def test_compact_nonstandard_invoker(monkeypatch, role):
    el = node(role)
    calls = []
    el.patterns["Invoke"] = NS(Invoke=lambda: calls.append("invoked"))
    api = tree(monkeypatch, el)
    assert dispatch(api, lambda: calls.append("checked")) is None
    assert calls == ["checked", "invoked"]


@pytest.mark.parametrize("role", ["Button", "Hyperlink", "Group", "Pane"])
def test_small_text_never_beats_semantic_parent(monkeypatch, role):
    text = node("Text", box=(375, 240, 425, 262))
    owner = node(role, text)
    calls = []
    text.patterns["Invoke"] = NS(Invoke=lambda: pytest.fail("caption"))
    owner.patterns["Invoke"] = NS(Invoke=lambda: calls.append("owner"))
    api = tree(monkeypatch, owner)
    dispatch(api)
    assert calls == ["owner"]


@pytest.mark.parametrize(
    "invalid", ["overlap", "password", "disabled", "moved", "foreign", "sensitive", "changed_pid"]
)
def test_unsafe_targets_must_not_allow_message_fallback(monkeypatch, invalid):
    el = node("Text")
    el.patterns["Invoke"] = NS(Invoke=lambda: pytest.fail("unsafe"))
    branches = [el]
    if invalid == "overlap":
        branches.append(node("Pane", box=(100, 200, 650, 600)))
    elif invalid == "password":
        el.CurrentIsPassword = True
    elif invalid == "disabled":
        el.CachedIsEnabled = False
    elif invalid == "moved":
        el.CurrentBoundingRectangle = node("Group", box=(0, 0, 30, 30)).CachedBoundingRectangle
    elif invalid == "foreign":
        el.CachedProcessId = 999
    elif invalid == "sensitive":
        el.CurrentName = "密码"
    elif invalid == "changed_pid":
        el.CurrentProcessId = 888
    api = tree(monkeypatch, *branches)
    with pytest.raises(a._Rejected):
        dispatch(api)


def test_no_target_before_dispatch_only(monkeypatch):
    empty = node("Pane", box=FULL)
    empty.patterns["Invoke"] = NS(Invoke=lambda: pytest.fail("large container"))
    label = node("Text")
    api = tree(monkeypatch, node("Pane", label, box=FULL))
    with pytest.raises(a.NoTarget):
        dispatch(api)
    api = tree(monkeypatch, empty)
    with pytest.raises(a.NoTarget):
        dispatch(api)
    calls = []

    def timed_out():
        calls.append(1)
        raise TimeoutError()

    api = tree(monkeypatch, label)
    label.patterns["Invoke"] = NS(Invoke=timed_out)
    with pytest.raises(InterruptedError):
        dispatch(api)
    assert calls == [1]


def test_sensitive_caption_never_fires_ordinary_container(monkeypatch):
    caption = node("Text", box=(375, 240, 425, 262), label="验证码")
    owner = node("Group", caption)
    owner.patterns["Invoke"] = NS(Invoke=lambda: pytest.fail("sensitive target"))
    api = tree(monkeypatch, owner)
    with pytest.raises(a._Rejected):
        dispatch(api)


def test_unwritable_or_stale_leaf_never_becomes_no_target(monkeypatch):
    caption = node("Text")
    caption.CurrentIsPassword = True
    api = tree(monkeypatch, caption)
    with pytest.raises(a._Rejected):
        dispatch(api)
