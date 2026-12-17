"""Synthetic cached UIA paths. No browser, display, network or native providers."""

from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from galfdesk import browser_links as browser

RECT = (0, 0, 800, 600)


def node(role, label="", *, key=0, href="", css="", aria="", x=10):
    return NS(
        CurrentName=label,
        CachedClassName=css,
        CurrentAriaProperties=aria,
        CachedBoundingRectangle=NS(left=x, top=10, right=x + 60, bottom=30),
        key=(1, key),
        href=href,
    ), role


def control(n):
    el, role = n
    return dict(
        role=role.lower(),
        runtime_id=el.key,
        in_document=True,
        name=el.CurrentName,
        x=el.CachedBoundingRectangle.left + 30,
        y=20,
    )


@pytest.fixture
def fake(monkeypatch):
    doc = node("Document", href="https://site.example.org/results?q=sample")
    tree = NS(doc=doc, paths=[(doc,)], values=[], captions=[])
    tree.walk = Mock(side_effect=lambda *_: iter(tree.paths))

    def value(el, lib, pattern):
        assert pattern == "Value"
        tree.values.append(el)
        return NS(CurrentValue=el.href)

    def name(el):
        tree.captions.append(el)
        return el.CurrentName

    monkeypatch.setattr(browser.a, "_query", lambda fn, *args: fn(None, None, *args))
    monkeypatch.setattr(browser.a, "_snapshot", lambda *_: (NS(CachedProcessId=42), {}))
    monkeypatch.setattr(browser.a, "_walk", tree.walk)
    monkeypatch.setattr(browser.a, "_label", name)
    monkeypatch.setattr(browser.a, "_pattern", value)
    monkeypatch.setattr(browser.a, "_runtime_id", lambda el, _: el.key)
    return tree


def test_join_once_by_id_label_and_position_without_leaking_queries(fake):
    d = fake.doc
    page = node("Group")
    first, second = node("Group"), node("Group")
    a = node("Hyperlink", "第一项", key=1, href="https://site.example.org/item/123?q=sample#paragraph")
    b = node("Hyperlink", "第二项", key=2, href="https://site.example.org/item/456", x=200)
    fake.paths.extend(
        [
            (d, page, first, node("Text", "说明甲")),
            (d, page, first, a),
            (d, page, first, node("Group"), node("Text", "11月10日")),
            (d, page, second, b),
            (d, page, second, node("Text", "置顶")),
            (d, page, second, node("Text", "说明乙")),
        ]
    )
    items = [
        control(a),
        control(b),
        {**control(a), "x": 42},
        {**control(b), "name": "变更前"},
        {**control(a), "in_document": False},
    ]
    enriched, summary = browser.enrich(9, 42, RECT, items)
    fake.walk.assert_called_once()
    assert enriched[0]["expected_href"] == a[0].href
    assert enriched[0]["expected_document"] == d[0].href
    assert enriched[0]["public_target"] == "site.example.org/item/123"
    assert enriched[0]["nearby"] == ["说明甲", "11月10日"]
    assert enriched[1]["nearby"] == ["置顶", "说明乙"]
    assert "sample" not in str(summary)
    assert "expected_href" not in items[0]
    assert enriched[2:] == items[2:]


def test_selection_evidence_not_text_or_substrings(fake):
    d = fake.doc
    tab = node("TabItem", "资料", key=2, aria="aria-selected=true;role=tab")
    other = node("Button", "未选择", key=3, css="button--active", aria="pressed=false")
    fake.paths.extend(
        [
            (d, tab),
            (d, other),
            (d, node("Group", css="filter__item--active"), node("Text", "按名称")),
            (d, node("Group", css="is-inactive"), node("Text", "按日期")),
            (d, node("Group", css="not-checked"), node("Text", "按价格")),
            (d, node("RadioButton", "开", key=4, aria="checked=true")),
        ]
    )
    enriched, summary = browser.enrich(9, 42, RECT, [control(tab), control(other)])
    assert enriched[0]["selected"] and "selected" not in enriched[1]
    assert summary["selected"] == ["资料", "按名称", "开"]


def test_sensitive_subtrees_and_nonpublic_destinations_never_provide_hints(fake):
    d = fake.doc
    private = node("Hyperlink", "私人", key=5, href="https://site.example.org/public")
    fake.paths.extend(
        [
            (private,),
            (d, node("Edit"), private),
            (d, node("ComboBox"), private),
            (d, node("Group", css="account-menu"), private),
            (d, node("Document"), private),
        ]
    )
    rejected = [
        node("Hyperlink", "示例", key=i + 15, href=url)
        for i, url in enumerate(
            (
                "https://site.example.org/path?access_token=x",
                "https://site.example.org/path?%73essionid=y",
                "https://user:pass@site.example.org/project",
                "https://site.example.org/account/security",
                "https://127.0.0.1/project",
                "file:///local",
            )
        )
    ]
    fake.paths.extend((d, item) for item in rejected)
    enriched, summary = browser.enrich(9, 42, RECT, list(map(control, [private, *rejected])))
    assert not any("expected_href" in item for item in enriched)
    assert not summary["selected"] and not summary["headings"]
    assert private[0] not in fake.values and private[0] not in fake.captions
    with pytest.raises(ValueError):
        browser.enrich(9, 43, RECT, [])
