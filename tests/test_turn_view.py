"""In-memory views only. Native and UIA calls are all fakes."""

import asyncio
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import turn_view as v


def source():
    obj = NS(
        _epoch=1,
        _job=None,
        latest=NS(jpeg=b"cached", serial=4),
        taken=time.perf_counter(),
        closed=False,
        allowed=None,
        excluded=set(),
        native=object(),
    )

    async def read(max_age):
        if not max_age:
            obj.latest = NS(jpeg=b"fresh", serial=5)
            obj.taken = time.perf_counter()
            obj._job = object()
        return obj.latest

    obj.get = AsyncMock(side_effect=read)
    return obj


@pytest.fixture
def turn(monkeypatch):
    window, desktop = source(), source()
    window.hwnd = 11
    window.pid = 144007
    window.rect = (-300, 50, 500, 400)
    target = dict(hwnd=window.hwnd, pid=window.pid, exe="viewer.exe", title="Example")
    screen = NS(window=window, desktop=desktop, get=AsyncMock(side_effect=AssertionError), allowed=None)
    io = NS(target=window.hwnd, window_info=Mock(return_value=target.copy()), foreground=lambda: 0)
    runtime = NS(screen=screen, generation=1, io=io, armed=True)
    monkeypatch.setattr(v.accessibility, "private_scene", Mock(return_value=False))
    return NS(runtime=runtime, target=target, rectangle=window.rect, generation=1, check=Mock())


@pytest.mark.asyncio
async def test_cache_and_dispatch_fence(turn):
    window = turn.runtime.screen.window
    assert await v.evidence_frame(turn) == (b"cached", "window")
    window.get.assert_awaited_once_with(0.15)
    assert await v.evidence_frame(turn, after=window.taken) == (b"fresh", "window")
    window.get.assert_awaited_with(0)
    turn.dispatched_job = window._job
    assert await v.evidence_frame(turn, after=window.taken - 0.1) == (b"fresh", "window")
    assert window.get.await_args.args == (0,) and window._job is not turn.dispatched_job
    turn.runtime.screen.desktop.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_shared_screening_is_for_that_specific_sample(turn):
    runtime = turn.runtime
    w = runtime.screen.window
    sample = NS(hwnd=w.hwnd, pid=w.pid, captured_at=w.taken, serial=w.latest.serial, jpeg=w.latest.jpeg)
    runtime.feed = NS(frame=lambda: sample)
    assert await v.evidence_frame(turn) == (b"cached", "window")
    v.accessibility.private_scene.assert_not_called()
    sample.captured_at -= 0.06
    v.accessibility.private_scene.return_value = True
    assert await v.evidence_frame(turn) == (None, "none")
    v.accessibility.private_scene.assert_called_once_with(11)


@pytest.mark.asyncio
async def test_desktop_requires_authorization_and_no_binding(turn):
    screen = turn.runtime.screen
    turn.target = None
    assert await v.evidence_frame(turn) == (None, "none")
    turn.runtime.io.target = screen.window.hwnd = 0
    screen.allowed = {11: 144007}
    assert await v.evidence_frame(turn) == (None, "none")
    screen.desktop.get.assert_not_awaited()
    screen.allowed = None
    assert await v.evidence_frame(turn) == (b"cached", "desktop")
    screen.desktop = None
    assert await v.evidence_frame(turn) == (None, "none")
    screen.get.assert_not_awaited()
    screen.window.get.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event",
    ["generation", "target", "pid", "epoch", "protection", "stale", "closed", "privacy", "timeout"],
)
async def test_races_return_no_cross_window_evidence(turn, event):
    r = turn.runtime
    w = r.screen.window

    async def interrupted(age):
        if event == "generation":
            r.generation += 1
        elif event == "target":
            r.io.target = 77
        elif event == "pid":
            w.pid += 1
        elif event == "epoch":
            w._epoch += 1
        elif event == "protection":
            r.io.window_info.return_value["title"] = "密码管理"
        elif event == "stale":
            w.taken -= 3
        elif event == "closed":
            r.screen.closed = True
        elif event == "privacy":
            v.accessibility.private_scene.return_value = True
        elif event == "timeout":
            raise TimeoutError
        return w.latest

    w.get.side_effect = interrupted
    assert await v.evidence_frame(turn) == (None, "none")
    r.screen.desktop.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_unbound_capture_dropped_if_target_appears(turn):
    r = turn.runtime
    turn.target = None
    r.io.target = r.screen.window.hwnd = 0

    async def rebind(age):
        r.io.target = 11
        return r.screen.desktop.latest

    r.screen.desktop.get.side_effect = rebind
    assert await v.evidence_frame(turn) == (None, "none")


@pytest.mark.asyncio
async def test_cancelled_turn_propagates_and_minimal_provider_still_works(turn):
    window = NS(hwnd=11, get=AsyncMock(return_value=NS(jpeg=b"fake")))
    bare = NS(check=Mock(), target={"hwnd": 11, "pid": 45}, runtime=NS(screen=NS(window=window)))
    assert await v.evidence_frame(bare) == (b"fake", "window")
    turn.check.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await v.evidence_frame(turn)
    turn.runtime.screen.window.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_private_foreground_denies_full_desktop_even_with_sharing_on(turn):
    runtime = turn.runtime
    turn.target = None
    runtime.io.target = runtime.screen.window.hwnd = 0
    runtime.io.foreground = lambda: 11
    v.accessibility.private_scene.return_value = True
    assert await v.evidence_frame(turn) == (None, "none")
    v.accessibility.private_scene.assert_called_once_with(11)
    runtime.io.window_info.return_value["title"] = "Sign in"
    runtime.screen.desktop.get.reset_mock()
    assert await v.evidence_frame(turn) == (None, "none")
    runtime.screen.desktop.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_permission_and_layout_rechecked(turn, monkeypatch):
    w = turn.runtime.screen.window
    w.permitted = lambda _: False
    assert await v.evidence_frame(turn) == (None, "none")
    del w.permitted
    monkeypatch.setattr(v.displays, "usable", lambda _: False)
    assert await v.evidence_frame(turn) == (None, "none")
    w.get.assert_not_awaited()


def test_unexpected_label_format_cannot_split_secrets_into_characters():
    assert (
        v.snapshot_delta(
            {}, dict(document={"headings": "cookie=private", "selected": "PIN: 1234"}, controls=None)
        )
        == {}
    )


def test_delta_is_factual_bounded_and_does_not_mistake_renumbering_for_progress():
    item = dict(id=1, name="示例", role="tabitem", selected=False, xy=(2, 5))
    before = dict(active="应用", foreground_id=12, controls=[item])
    same = {**before, "controls": [dict(item, id=3, xy=(8, 6))]}
    assert v.snapshot_delta(before, same) == {}
    after = dict(
        active="应用",
        foreground_id=13,
        user_view="visible",
        controls=[dict(item, selected=True), dict(role="button", name="确认")],
        document={
            "headings": ["新内容", "password=sample", "api_key=sample", "pin: 1234", "示例@invalid.org"]
        },
    )
    result = v.snapshot_delta(before, after)
    assert result["foreground_id"] == {"from": 12, "to": 13}
    assert result["selected"] == ["tabitem · 示例"]
    assert result["controls_added"] == ["button · 确认"]
    assert result["text_added"] == ["新内容"]
    assert v.snapshot_delta(after, before)["deselected"] == ["tabitem · 示例"]
    assert (
        len(
            v.snapshot_delta({}, {"document": {"headings": [f"item {i}" for i in range(30)]}})[
                "text_added"
            ]
        )
        == 5
    )
