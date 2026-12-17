"""Only synthetic frames, cached UIA trees and fake providers. No desktop or network."""

import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import cv2
import numpy as np
import pytest

from galfdesk import accessibility as uia
from galfdesk import scroll_evidence as scroll
from galfdesk.background import BackgroundDesktop
from galfdesk.control import Controller
from galfdesk.feedback import Watch
from galfdesk.runtime import Call, ProtocolFailure
from galfdesk.virtual import VirtualTurn


@pytest.fixture
def turn(monkeypatch):
    # Replace delays in this verifier only, not the event loop used by the test.
    monkeypatch.setattr(
        scroll, "asyncio", NS(sleep=AsyncMock(), wait_for=asyncio.wait_for, to_thread=asyncio.to_thread)
    )
    win = {"hwnd": 40, "pid": 72, "title": "Synthetic page"}
    reader = AsyncMock(return_value=NS(jpeg=b"same", serial=1))
    runtime = NS(io=NS(target=40, scroll_report=None), screen=NS(window=NS(get=reader)), enhance=True)
    t = NS(
        runtime=runtime,
        text="只向下滚动一下，不要点击",
        speech_revision=0,
        target=win,
        allowed=Mock(return_value=dict(win)),
        scroll_steps=2,
        check=Mock(),
        elements={},
        snapshot={},
        schema=VirtualTurn.schema,
        workspace_attempted=False,
        pending_change=None,
        uncertain=set(),
        result=None,
        pipeline=NS(job=None, stage=Mock(return_value=False)),
    )
    t.control = Controller(t)
    t.control.begin_plan({"completion": "continue"}, "window")
    return t


def call(tool, **args):
    return Call("fixture", tool, json.dumps(args))


def watch():
    return Watch(40, 72, "Synthetic page", frozenset(), 1, "scroll", False)


@pytest.mark.asyncio
@pytest.mark.parametrize("horizontal", [True, False])
@pytest.mark.parametrize(
    "result,ok", [(((3,), 12.2), True), (((4,), 12.2), False), (((3,), 4.0), False), (None, False)]
)
async def test_physical_wheel_position_must_be_same_provider_and_direction(
    turn, horizontal, result, ok
):
    turn.scroll_axis = "horizontal" if horizontal else "vertical"
    rect = (0, 0, 400, 300)
    turn._wheel_origin = ((34, 40), horizontal, rect, ((3,), 7.0))
    turn.runtime.io.foreground = Mock(return_value=40)
    turn.runtime.io.window_at = Mock(return_value=40)
    turn.runtime.io.window_rect = Mock(return_value=rect)
    turn.runtime.ui_query = AsyncMock(return_value=result)
    turn.dispatch_check = Mock()
    note = await scroll.verify(turn, watch(), b"same")
    assert bool(note) is ok
    assert turn.scroll_receipt["state"] == ("moved" if ok else "unverified")
    if ok:
        assert turn.scroll_receipt["method"] == "position"
        assert ("右" if horizontal else "下") in note
        turn.runtime.screen.window.get.assert_not_awaited()
    assert turn._wheel_origin is None


@pytest.mark.asyncio
async def test_wheel_sample_ignores_unowned_point(turn):
    turn.runtime.io.foreground = Mock(return_value=40)
    turn.runtime.io.window_at = Mock(return_value=35)
    turn.runtime.ui_query = AsyncMock()
    assert await scroll.sample(turn, (33, 41), False) is None
    turn.runtime.ui_query.assert_not_awaited()


@pytest.mark.parametrize(
    "text,direction",
    [
        ("向上滚动一下", -1),
        ("只往下滑，别点开任何东西", 1),
        ("只往下滚动，不要再点击", 1),
        ("就往下滚，不用再打开", 1),
        ("只向下滑一屏", 1),
        ("只向下滚动一次", 1),
        ("只往下翻一页", 1),
        ("scroll down only", 1),
        ("请向上翻一点", -1),
        ("别往下滚", 0),
        ("怎么向上滚动", 0),
        ("向下滑动然后点开下一项", 0),
        ("只往下滑，然后打开图片", 0),
        ("向上滚动直到找到目标", 0),
        ("我只想先向下滚，再打开说明", 0),
        ("scroll down until the next section", 0),
    ],
)
def test_direction_is_narrow(text, direction):
    assert scroll.direction(NS(text=text)) == direction


def test_transcript_and_later_additions():
    t = NS(text="", transcript="只向上滚动", speech_additions=())
    assert scroll.direction(t) == -1
    t.speech_additions = ("然后打开详情",)
    assert scroll.direction(t) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool",
    [
        call("click_control", id=1),
        call("click_point", x=350, y=840),
        call("write_text", text="sample"),
        call("open_app", name="Demo"),
        call("scroll", steps=-1),
    ],
)
async def test_single_scroll_rejects_unrelated_actions_and_opposite_direction(turn, tool):
    reply = await turn.control.before(tool)
    assert reply["ok"] is False and turn.control.blocked == 1
    assert await turn.control.before(call("observe")) is None
    assert await turn.control.before(call("scroll", steps=2)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "steps,report,expected,summary",
    [
        (2, ("position", 10, 23), "moved", "向下"),
        (-1, ("position", 33, 19), "moved", "向上"),
        (2, ("edge", 100, 100), "edge", "底部"),
        (-1, ("edge", 0, 0), "edge", "顶部"),
    ],
)
async def test_native_receipt_finishes_only_the_requested_scroll(
    turn, steps, report, expected, summary
):
    turn.text = "只往下滚" if steps > 0 else "只往上滚"
    turn.scroll_steps = steps
    turn.runtime.io.scroll_report = report
    tool = call("scroll", steps=steps)
    assert await turn.control.before(tool) is None
    note = await scroll.verify(turn, watch(), b"not needed")
    assert turn.scroll_receipt["state"] == expected
    assert turn.scroll_receipt["delta"] == report[2] - report[1]
    await turn.control.after(tool, {}, {"ok": True, "feedback": note}, 0)
    assert turn.result["mode"] == "desktop" and summary in turn.result["summary"]
    assert turn.verification_method == "native"
    turn.runtime.screen.window.get.assert_not_awaited()
    turn.pipeline.stage.assert_not_called()


@pytest.mark.asyncio
async def test_compound_request_stays_open_for_followup_click(turn):
    turn.text = "先向下滚动，然后点开详情"
    turn.runtime.io.scroll_report = ("position", 23, 31)
    tool = call("scroll", steps=2)
    assert await turn.control.before(tool) is None
    note = await scroll.verify(turn, watch(), None)
    await turn.control.after(tool, {}, {"ok": True, "feedback": note}, 0)
    assert turn.result is None and turn.control.need_result
    assert await turn.control.before(call("click_control", id=3)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("report", [None, ("position", 10, 10), ("position", 20, 10)])
async def test_unverified_does_not_retry_or_claim_progress(turn, report):
    turn.runtime.io.scroll_report = report
    tool = call("scroll", steps=2)
    assert await turn.control.before(tool) is None
    pending = watch()
    turn.runtime.screen.window.get.return_value = NS(jpeg=b"same", serial=200)
    assert not await scroll.verify(turn, pending, b"same")
    assert turn.scroll_receipt["state"] == "unverified"
    assert turn.runtime.screen.window.get.await_count == 3
    assert not pending.changed(turn.target, {1: {"role": "button", "name": "animation"}})
    turn.pending_change = pending
    reply = await turn.control.after(tool, {}, {"ok": True, "feedback": "已派发"}, 0)
    assert reply["goal_complete"] is False and turn.result["mode"] == "stop"
    assert not turn.verified_facts
    assert (await turn.control.before(tool))["ok"] is False
    turn.control.begin_plan({"completion": "verified", "remaining": ""}, "window")
    finish = call("finish", summary="已滚动", evidence="请求已派发")
    assert not (await turn.control.before(finish))["ok"]


@pytest.mark.asyncio
async def test_window_image_shift_preserves_direction_and_consumes_reference(turn):
    raw = np.random.default_rng(7).integers(0, 256, (500, 480), dtype=np.uint8)
    first, second = (cv2.imencode(".jpg", im)[1].tobytes() for im in (raw[:400], raw[49:449]))
    turn.runtime.screen.window.get.side_effect = [NS(serial=1, jpeg=first), NS(serial=2, jpeg=second)]
    evidence = await Watch.begin(turn, "scroll", None)
    assert await evidence.poll(turn)
    assert evidence.before_image is None
    assert turn.scroll_receipt == {"state": "moved", "method": "image", "direction": 1, "delta": 49}
    tool = call("scroll", steps=2)
    await turn.control.after(tool, {}, {"ok": True, "feedback": "已观察到位移"}, 0)
    assert turn.verification_method == "image_shift"
    turn.runtime.screen.window.get.side_effect = None
    turn.runtime.screen.window.get.return_value = NS(serial=3, jpeg=first)
    assert not await scroll.verify(turn, watch(), second)
    assert turn.scroll_receipt["state"] == "unverified"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["title", "pid", "target"])
async def test_target_mismatch_invalidates_even_native_success(turn, change):
    turn.runtime.io.scroll_report = ("position", 0, 30)
    if change == "target":
        turn.runtime.io.target += 1
    else:
        turn.allowed.return_value[change] = "other"
    with pytest.raises(ProtocolFailure):
        await scroll.verify(turn, watch(), None)
    assert turn.scroll_receipt["state"] == "target_changed"


def _node(role, klass="", child=None):
    box = NS(left=0, top=0, right=960, bottom=600)
    node = NS(CachedControlType=role, CachedAriaRole="", parent=None, children=[])
    for prefix in ("Cached", "Current"):
        for key, value in dict(
            ClassName=klass,
            BoundingRectangle=box,
            ProcessId=72,
            IsPassword=False,
            IsEnabled=True,
            IsOffscreen=False,
        ).items():
            setattr(node, prefix + key, value)
    if child:
        child.parent = node
        node.children.append(child)
    node.GetCachedChildren = lambda: NS(Length=len(node.children), GetElement=node.children.__getitem__)
    return node


def _tree(monkeypatch, owner="Chrome_WidgetWin_1"):
    doc = _node("Document")
    bridge = _node("Pane", "Chrome_RenderWidgetHostHWND", doc)
    bridge.CachedIsEnabled = bridge.CurrentIsEnabled = False
    wrapper = _node("Pane", owner, bridge)
    browser = _node("Pane", "BrowserView", wrapper)
    root = _node("Window", "Chrome_WidgetWin_1", browser)
    api = NS(RawViewWalker=NS(GetParentElement=lambda n: n.parent), CompareElements=lambda x, y: x is y)
    lib = NS(ScrollAmount_NoAmount=0, ScrollAmount_SmallIncrement=1, ScrollAmount_LargeIncrement=2)
    monkeypatch.setattr(uia, "_query", lambda operation, *args: operation(api, lib, *args))
    monkeypatch.setattr(
        uia, "_snapshot", lambda *_: (root, {r: r for r in ("Window", "Pane", "Document")})
    )
    provider = NS(CurrentVerticallyScrollable=True, CurrentVerticalScrollPercent=26)
    provider.Scroll = Mock(side_effect=lambda *_: setattr(provider, "CurrentVerticalScrollPercent", 38))
    monkeypatch.setattr(
        uia, "_pattern", lambda n, _, kind: provider if n is doc and kind == "Scroll" else None
    )
    desktop = NS(
        point=(510, 240),
        target=40,
        _at_point=Mock(return_value=(NS(edit=False), (510, 240))),
        _surface=Mock(return_value=False),
        _validate=Mock(),
        _message=Mock(),
    )
    return NS(
        root=root,
        browser=browser,
        wrapper=wrapper,
        bridge=bridge,
        doc=doc,
        provider=provider,
        desktop=desktop,
    )


@pytest.mark.parametrize("case", ["document", "unknown_app", "provider", "interrupted"])
def test_custom_feed_one_wheel_message_only_without_native_provider(monkeypatch, case):
    from galfdesk import system_browser
    from galfdesk.background import C, UnsupportedAction

    t = _tree(monkeypatch)
    d = t.desktop
    item = d._at_point.return_value[0]
    item.cls, item.pid, item.hwnd = "chrome_widgetwin_1", 72, 40
    d._validate.return_value = item
    d.window_info = Mock(return_value={"pid": 72})
    monkeypatch.setattr(system_browser, "is_browser", lambda _: case != "unknown_app")
    t.provider.CurrentVerticallyScrollable = case in ("provider", "interrupted")
    if case == "unknown_app":
        with pytest.raises(UnsupportedAction):
            BackgroundDesktop.scroll(d, 2)
    elif case == "interrupted":
        t.provider.Scroll.side_effect = TimeoutError()
        with pytest.raises(InterruptedError):
            BackgroundDesktop.scroll(d, 2)
    else:
        BackgroundDesktop.scroll(d, 2)
    if case == "document":
        d._message.assert_called_once()
        assert d._message.call_args.args[:2] == (item, C.WM_MOUSEWHEEL)
        assert d.scroll_report is None  # dispatch alone never certifies movement
    else:
        d._message.assert_not_called()


@pytest.mark.parametrize(
    "owner", ["Chrome_WidgetWin_1", "ContentsWebView", "WebContentsViewWin", "RootView"]
)
def test_known_nested_disabled_renderer_is_only_a_bridge(monkeypatch, owner):
    t = _tree(monkeypatch, owner)
    BackgroundDesktop.scroll(t.desktop, 2)
    t.provider.Scroll.assert_called_once_with(0, 1)
    assert t.desktop.scroll_report == ("position", 26.0, 38.0)
    t.desktop._message.assert_not_called()
    t.provider.CurrentVerticalScrollPercent = 100
    BackgroundDesktop.scroll(t.desktop, 1)
    assert t.desktop.scroll_report == ("edge", 100.0, 100.0)
    assert t.provider.Scroll.call_count == 1


@pytest.mark.parametrize(
    "bad",
    [
        "no_browser",
        "wrong_root",
        "other_wrapper",
        "foreign_doc",
        "disabled_doc",
        "private_doc",
        "hidden_doc",
        "private_bridge",
        "foreign_bridge",
        "two_children",
        "live_pid",
        "live_disabled",
    ],
)
def test_disabled_node_exception_is_narrow(monkeypatch, bad):
    t = _tree(monkeypatch)
    if bad == "no_browser":
        t.browser.CachedClassName = "another"
    elif bad == "wrong_root":
        t.root.CachedClassName = "another"
    elif bad == "other_wrapper":
        t.wrapper.CachedClassName = "another"
    elif bad == "two_children":
        t.bridge.children.append(_node("Document"))
    elif bad == "live_pid":
        t.doc.CurrentProcessId += 1
    elif bad == "live_disabled":
        t.doc.CurrentIsEnabled = False
    else:
        kind, target = bad.split("_")
        attr = {
            "private": "IsPassword",
            "hidden": "IsOffscreen",
            "disabled": "IsEnabled",
            "foreign": "ProcessId",
        }[kind]
        setattr(getattr(t, target), "Cached" + attr, {"foreign": 99, "disabled": False}.get(kind, True))
    with pytest.raises(ValueError):
        BackgroundDesktop.scroll(t.desktop, 2)
    assert t.desktop.scroll_report is None
    t.provider.Scroll.assert_not_called()
    t.desktop._message.assert_not_called()


@pytest.mark.parametrize("split_view", [True, False])
def test_edge_split_view_renderer_is_a_bridge_only_inside_multicontents(split_view):
    """Edge: BrowserView / MultiContentsView / View / disabled render widget / live document."""
    doc = _node("Document")
    bridge = _node("Pane", "Chrome_RenderWidgetHostHWND", doc)
    bridge.CachedIsEnabled = bridge.CurrentIsEnabled = False
    view = _node("Pane", "View", bridge)
    middle = _node("Pane", "MultiContentsView" if split_view else "SomethingElse", view)
    browser = _node("Pane", "BrowserView", middle)
    root = _node("Window", "Chrome_WidgetWin_1", browser)
    kinds = {r: r for r in ("Window", "Pane", "Document")}
    seen = [path[-1][0] for path in uia._walk(root, kinds)]
    assert (doc in seen) is split_view
