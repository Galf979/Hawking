"""Planner readback tests with a synthetic bound window and model, no desktop input."""

import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from test_retry_budget121 import command
from test_retry_budget121 import turn as turn

from galfdesk import perception, planner, turn_view

pytestmark = pytest.mark.asyncio


@pytest.fixture
def scenario(turn, monkeypatch):
    t = turn
    t.rectangle = (0, 0, 900, 600)
    t.allowed = Mock(side_effect=lambda h: dict(t.target))
    t.runtime.io = NS(target=4, window_rect=lambda h: t.rectangle)
    t.runtime.screen.window = NS(hwnd=4, pid=12, serial=2, _epoch=1)
    t.runtime.ui_query = AsyncMock(
        return_value=[
            dict(name=label, role="button", selected=True, x=10, y=20) for label in ("Go", "Other")
        ]
    )
    t.model = AsyncMock()
    monkeypatch.setattr(planner, "request_json", t.model)

    async def apply(calls):
        (call,) = calls
        if call.name == "stop":
            t.result = {"mode": "stop"}
            return {"ok": True}
        assert call.name in perception.NAMES
        msg = await perception.inspect(t, call.name, json.loads(call.arguments))
        t.snapshot = {**t.snapshot, "inspection": perception.take(t)}
        t.trail.append((call.name, True))
        return {"ok": True, "feedback": msg}

    t.apply = apply
    return t


def verify(query="Go", **args):
    return command("verify", query=query, **args)


async def test_same_read_reuses_positive_match_without_authorizing_finish(scenario):
    t = scenario
    t.model.side_effect = [
        verify(),
        verify("Ｇ o", condition="visible"),
        command("stop", summary="end"),
    ]
    await planner.Planner(t.text).continue_task(t)
    t.runtime.ui_query.assert_awaited_once()
    assert t.trail == [("verify", True)]
    assert [row["tool"] for row in t._plan_receipts] == ["verify", "stop"]
    payload = t.model.await_args.args[1]
    info = payload["view"]["inspection"]
    assert info["query"] == "Go" and info["condition"] == "visible" and info["matches"]
    assert "复用" in "".join(payload["feedback"])
    assert "finish" not in payload["tools"] and not t.control.need_result


@pytest.mark.parametrize(
    "change", ["query", "condition", "revision", "identity", "frame", "page", "rect", "epoch"]
)
async def test_change_invalidates_read(scenario, monkeypatch, change):
    t = scenario
    frames = 0

    async def image(*args, **kwargs):
        nonlocal frames
        frames += 1
        if frames == 2:
            if change == "revision":
                t.speech_revision += 1
            if change == "identity":
                t.target["pid"] = t.runtime.screen.window.pid = 99
            if change == "frame":
                return b"other", "window"
            if change == "page":
                t.snapshot["page_title"] = "other"
            if change == "rect":
                t.rectangle = (1, 1, 900, 600)
            if change == "epoch":
                t.runtime.screen.window._epoch += 1
        return b"fake", "window"

    monkeypatch.setattr(turn_view, "evidence_frame", image)
    other = {"query": verify("Other"), "condition": verify(condition="selected")}.get(change, verify())
    t.model.side_effect = [
        verify(),
        other,
        *([verify()] if change == "revision" else []),
        command("stop", summary="end"),
    ]
    await planner.Planner(t.text).continue_task(t)
    assert t.runtime.ui_query.await_count == 2


async def test_one_match_extends_budget_but_repeats_are_bounded(scenario):
    t = scenario
    t.model.side_effect = [command("missing"), command("missing"), verify(), *[verify()] * 10]
    with pytest.raises(planner.ProtocolFailure, match="有效进展"):
        await planner.Planner(t.text).continue_task(t)
    assert t.model.await_count == 3 + planner._STALL
    t.runtime.ui_query.assert_awaited_once()


@pytest.mark.parametrize("restricted", [False, True])
async def test_missing_or_restricted_matches_never_gain_credit(scenario, restricted):
    t = scenario
    t.control.restrict = restricted
    if not restricted:
        t.runtime.ui_query.return_value = []
    t.model.side_effect = [verify(condition="selected")] * 10
    with pytest.raises(planner.ProtocolFailure, match="有效进展"):
        await planner.Planner(t.text).continue_task(t)
    assert t.model.await_count == t.runtime.ui_query.await_count == planner._STALL
    assert not t.control.need_result
