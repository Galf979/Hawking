"""Planner loop and timing checks, using synthetic inputs and no desktop dispatch."""

from unittest.mock import AsyncMock

import pytest
from test_retry_budget121 import command
from test_retry_budget121 import turn as turn

from galfdesk import diagnostics, planner, scroll_evidence
from galfdesk.runtime import ProtocolFailure


@pytest.mark.asyncio
async def test_ink_changes_keep_unchanged_toolbar_from_exhausting_budget(turn, monkeypatch):
    turn.text = "请在当前页画几条线"
    turn.snapshot["canvas"] = {"space": "page"}
    choices = [command("draw_path", space="page", points=f"{10 + n},20 400,800") for n in range(7)]
    decisions = AsyncMock(side_effect=choices + [command("stop", summary="尚待确认画面")])
    monkeypatch.setattr(planner, "request_json", decisions)

    async def apply(calls):
        call = calls[0]
        turn.trail.append((call.name, True))
        if call.name == "stop":
            turn.result = {"mode": "stop"}
            return {"ok": True}
        return {"ok": True, "feedback": "已在原页回读新增的笔迹", "progress": True}

    turn.apply = apply
    await planner.Planner(turn.text).continue_task(turn)
    assert len(turn.trail) == 8
    assert turn.result["mode"] == "stop"
    before = planner._view_key(turn)
    turn.snapshot["canvas"]["shape_count"] = 1
    assert planner._view_key(turn) != before


@pytest.mark.asyncio
async def test_two_identical_observations_offer_other_actions(turn, monkeypatch):
    decisions = AsyncMock(side_effect=[command("observe"), command("observe"), command("stop")])
    monkeypatch.setattr(planner, "request_json", decisions)

    async def apply(calls):
        turn.trail.append((calls[0].name, True))
        if calls[0].name == "stop":
            turn.result = {"mode": "stop"}
        return {"ok": True, "feedback": ""}

    turn.apply = apply
    await planner.Planner(turn.text).continue_task(turn)
    tools = decisions.await_args_list[-1].args[1]["tools"]
    assert "observe" not in tools and "click_control" in tools
    assert turn.control.failure_counts == {"repeat_observe": 1}


@pytest.mark.asyncio
async def test_invalid_replies_are_visible_without_recording_content(turn, monkeypatch):
    decisions = AsyncMock(return_value=command("finish", summary="private"))
    monkeypatch.setattr(planner, "request_json", decisions)
    with pytest.raises(ProtocolFailure, match="工具"):
        await planner.Planner(turn.text).continue_task(turn)
    assert turn.control.failure_counts == {"invalid_tool": 3}
    assert not turn.trail
    assert any("回执" in x for x in decisions.await_args.args[1]["feedback"])


@pytest.mark.asyncio
async def test_small_prompt_preserves_corrected_request_and_negative_constraints(turn, monkeypatch):
    turn.text = "只往下滚动，不要再点击"
    decisions = AsyncMock(return_value=command("scroll", steps=2))
    monkeypatch.setattr(planner, "request_json", decisions)

    async def apply(calls):
        assert calls[0].name == "scroll"
        turn.result = {"mode": "desktop"}
        return {"ok": True, "feedback": "已核实"}

    turn.apply = apply
    await planner.Planner(turn.text).continue_task(turn)
    prompt, payload, _ = decisions.await_args.args
    assert prompt == scroll_evidence.GUIDE
    assert payload["goal"] == turn.text and "scroll" in payload["tools"]
    assert not {"click_point", "write_text", "click_control"} & payload["tools"].keys()


def test_local_diagnostics_use_only_known_categories(turn):
    turn.ink_added, turn.ink_erased, turn.ink_batches = 2, 3, 1
    turn.scroll_receipt = dict(state="moved", method="image", direction=1, delta=137, url="private")
    turn.interrupt_reason = "voice_stop"
    row = diagnostics.end(diagnostics.begin(turn, turn), turn, "interrupted")
    assert row["interrupt_reason"] == "voice_stop"
    assert row["scroll"]["delta"] == 137 and row["ink_erased"] == 3
    assert row["ink_added"] == 2 and row["ink_batches"] == 1
    assert "private" not in str(row)
    turn.interrupt_reason = "private"
    turn.scroll_receipt["method"] = "private"
    row = diagnostics.end(diagnostics.begin(turn, turn), turn, "interrupted")
    assert "scroll" not in row and "interrupt_reason" not in row
