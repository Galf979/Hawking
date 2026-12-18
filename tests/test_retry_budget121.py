"""Synthetic UIA, planning and cancellation checks. No applications or service calls."""

import json
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import diagnostics, planner, session_reasoning, turn_view
from galfdesk.control import Controller
from galfdesk.virtual import VirtualTurn

MISS = "无法确认控件归属或状态，请重新定位"


def command(name, **args):
    return {"name": name, "arguments": args}


@pytest.fixture
def turn(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected external access")

    for attr in ("load_ark", "_post", "request_json"):
        monkeypatch.setattr(planner, attr, forbidden)
    monkeypatch.setattr(turn_view, "evidence_frame", AsyncMock(return_value=(b"fake", "window")))
    monkeypatch.setattr(session_reasoning, "outdated", AsyncMock(return_value=False))
    engine = NS(
        enhance=True,
        model_led=True,
        question=None,
        error="",
        memory=None,
        screen=NS(in_web=True, desktop=None, rect=(0, 0, 900, 600)),
    )
    t = NS(
        runtime=engine,
        speech_revision=0,
        target={"hwnd": 4, "pid": 12},
        snapshot={"active": "viewer", "page_title": "Demo", "controls": []},
        elements={1: {"runtime_id": [11], "role": "button", "name": "Demo"}},
        schema=VirtualTurn.schema,
        model_options={"tools": []},
        trail=[],
        result=None,
        first_action=None,
        started=time.perf_counter(),
        check=Mock(),
        event=Mock(),
        text="选择第三项",
        pending_change=None,
        uncertain=set(),
        workspace_attempted=False,
        window_ids_required=False,
        pipeline=NS(take=Mock(return_value=None), ticket=None, discard=Mock(), job=None),
        last_failure="",
        refreshes=0,
        recover_view=AsyncMock(return_value=True),
    )
    t.control = Controller(t)
    t.observe = AsyncMock(return_value=t.snapshot)

    async def apply(calls):
        (call,) = calls
        args = json.loads(call.arguments)
        name = call.name
        gate = await t.control.before(call)
        assert not gate, "planner should have filtered this action"
        if name == "click_point":
            t.control.location_miss(name, args)
            t.snapshot = {**t.snapshot, "controls": [{"role": "button", "name": str(len(t.trail))}]}
            t.last_failure, t.last_failure_name = MISS, name
            reply = {"ok": False, "feedback": MISS}
        elif name == "write_text":
            reply = {"ok": False, "verified": False, "feedback": "未确认写入"}
        elif name == "stop":
            t.result = {"mode": "stop"}
            reply = {"ok": True, "feedback": "已停止"}
        else:
            reply = {"ok": True, "feedback": "控件已变化", "verified": True}
            t.control.need_result = True
            t.snapshot = {"active": "another page"}
        t.trail.append((name, reply["ok"]))
        if not reply["ok"]:
            return await t.control.after(call, {}, reply, time.perf_counter())
        return reply

    t.apply = apply
    return t


def test_document_scope_survives_control_count_order_and_partial_observations(turn):
    t = turn
    c = t.control
    t.elements[1]["expected_document"] = "https://example.invalid/page-a"
    c.location_miss("click_point", {"x": 10, "y": 20})
    t.snapshot["controls"] = [{"role": "button", "name": str(i)} for i in range(128)]
    t.elements = {}
    c.location_miss("click_point", {"x": 251, "y": 515})
    t.snapshot["controls"].reverse()
    assert c.unsupported_here() == {"click_point"}
    del t.snapshot["page_title"]
    assert c.unsupported_here() == {"click_point"}
    t.elements = {4: {"expected_document": "https://example.invalid/page-a"}}
    assert c.unsupported_here() == {"click_point"}
    t.elements[4]["expected_document"] = "https://example.invalid/page-b"
    assert not c.unsupported_here()
    for _ in range(2):
        c.location_miss("click_point", {})
    t.target = {"hwnd": 4, "pid": 99}
    assert not c.unsupported_here()


def test_other_control_failures_do_not_ban_valid_ids(turn):
    c = turn.control
    for name in ("click_control", "write_text"):
        for i in range(5):
            c.location_miss(name, {"id": i + 1})
    assert not c.unsupported_here() and c.point_failures() == 0
    c.failed_method("click_point")
    c.location_miss("click_point", {})
    assert c.unsupported_here() == {"click_point"}
    turn.speech_revision += 1
    turn.action_revision = 0
    c.location_miss("click_point", {})
    assert c.point_failures() == 0


@pytest.mark.asyncio
async def test_two_failed_points_leave_semantic_entry_and_stop_without_extra_model_loop(
    turn, monkeypatch
):
    t = turn
    model = AsyncMock(
        side_effect=[
            command("click_point", x=72, y=80),
            command("click_point", x=74, y=80),
            command("stop", summary="未定位到目标"),
        ]
    )
    monkeypatch.setattr(planner, "request_json", model)
    await planner.Planner(t.text).continue_task(t)
    payload = model.await_args_list[2].args[1]
    assert "click_point" not in payload["tools"] and "click_control" in payload["tools"]
    assert "click_point" in payload["no_repeat"]
    assert any("click_control" in msg for msg in payload["feedback"])
    assert model.await_count == 3 and t.result["mode"] == "stop"
    assert [n for n, _ in t.trail] == ["click_point", "click_point", "stop"]


@pytest.mark.asyncio
async def test_coordinate_failure_does_not_poison_same_point_in_new_page(turn, monkeypatch):
    t = turn
    model = AsyncMock(
        side_effect=[
            command("click_point", x=123, y=82),
            command("click_point", x=124, y=82),
            command("click_control", id=1),
            command("click_point", x=123, y=82),
            command("click_point", x=124, y=82),
            command("stop", summary="缺少唯一入口"),
        ]
    )
    monkeypatch.setattr(planner, "request_json", model)
    await planner.Planner(t.text).continue_task(t)
    assert [n for n, _ in t.trail].count("click_point") == 4
    assert t.control.failure_counts["point_limit"] == 2


@pytest.mark.asyncio
async def test_an_uncertain_write_is_looked_at_once_and_never_replayed(turn, monkeypatch):
    t = turn
    write = command("write_text", id=1, text="示例", mode="replace")
    model = AsyncMock(side_effect=[write, write, command("stop", summary="未确认上一步结果")])
    monkeypatch.setattr(planner, "request_json", model)
    await planner.Planner(t.text).continue_task(t)
    # The fence is lifted after a fresh look, so the task can go on; the same write is still refused.
    assert [n for n, _ in t.trail].count("write_text") == 1
    assert not t.control.restrict and t.observe.await_count >= 1


@pytest.mark.asyncio
@pytest.mark.parametrize("already_restricted", [True])
async def test_uncertain_delivery_cannot_enable_a_second_write(turn, monkeypatch, already_restricted):
    t = turn
    t.control.restrict = already_restricted
    plan = [] if already_restricted else [command("write_text", id=1, text="示例", mode="replace")]
    model = AsyncMock(side_effect=[*plan, command("stop", summary="未确认上一步结果")])
    monkeypatch.setattr(planner, "request_json", model)
    await planner.Planner(t.text).continue_task(t)
    assert set(model.await_args.args[1]["tools"]) == {
        "stop",
        "observe",
        "clarify",
        "find_element",
        "inspect_region",
        "wait_for",
        "verify",
    }
    assert [n for n, _ in t.trail].count("write_text") == len(plan)
    if already_restricted:
        t.pipeline.take.assert_not_called()
    t.control.exception("observe", "只读核验失败")
    assert t.control.restrict


@pytest.mark.asyncio
async def test_stop_redirect_is_not_reset_by_intermediate_progress(turn, monkeypatch):
    t = turn
    model = AsyncMock(
        side_effect=[
            command("click_point", x=80, y=90),
            command("stop", summary="无法定位"),
            command("click_control", id=1),
            command("stop", summary="没有更多依据"),
        ]
    )
    monkeypatch.setattr(planner, "request_json", model)
    await planner.Planner(t.text).continue_task(t)
    assert model.await_count == 4 and t.result["mode"] == "stop"
    t.recover_view.assert_awaited_once()


def test_diagnostics_serialize_only_approved_counts(turn):
    token = diagnostics.begin(turn, planner.Planner(turn.text))
    for _ in range(2):
        turn.control.location_miss("click_point", {"x": 357, "text": "private-payload"})
    turn.control.failure_counts["private-name"] = 7
    row = diagnostics.end(token, turn, "failed")
    assert row["failure_counts"] == {"location_miss": 2, "point_limit": 1}
    assert "private" not in json.dumps(row)


@pytest.mark.asyncio
async def test_background_write_whose_effect_was_not_seen_does_not_stall_the_task(turn, monkeypatch):
    t = turn
    t.elements = {
        1: {"runtime_id": [11], "role": "edit", "name": "姓名"},
        2: {"runtime_id": [12], "role": "edit", "name": "城市"},
    }
    sent = []

    async def apply(calls):
        (call,) = calls
        args = json.loads(call.arguments)
        sent.append((call.name, args.get("id")))
        if call.name == "stop":
            t.result = {"mode": "stop"}
            return {"ok": True, "feedback": "已停止"}
        if call.name == "write_text" and args.get("id") == 1:
            # Background mode: dispatched, but the evidence poll saw no change.
            t.pending_change = object()
            t.uncertain.add("write_text")
            t.trail.append((call.name, True))
            return {"ok": True, "feedback": "已派发，尚未核实生效。请等页面更新或换用其他方式，勿重复点击或输入。"}
        t.trail.append((call.name, True))
        return {"ok": True, "feedback": "内容已核实", "verified": True}

    t.apply = apply
    model = AsyncMock(
        side_effect=[
            command("write_text", id=1, text="王小明"),
            command("write_text", id=2, text="上海"),
            command("stop", summary="已填写"),
        ]
    )
    monkeypatch.setattr(planner, "request_json", model)
    await planner.Planner(t.text).continue_task(t)
    assert ("write_text", 2) in sent  # the second field was still written
    assert not t.uncertain and t.pending_change is None


def test_refusals_count_toward_giving_up_only_in_a_row(turn):
    c = turn.control
    for _ in range(5):
        c._reject("未派发")
    c.progressed()  # a step went through in between
    for _ in range(5):
        c._reject("未派发")
    from galfdesk.runtime import ProtocolFailure

    with pytest.raises(ProtocolFailure):
        c._reject("未派发")


@pytest.mark.asyncio
async def test_progress_restores_the_re_read_budget(turn, monkeypatch):
    t = turn
    t.refreshes = 2  # both re-reads used earlier in a long task
    t.elements = {1: {"runtime_id": [11], "role": "edit", "name": "姓名"}}

    async def apply(calls):
        (call,) = calls
        t.trail.append((call.name, True))
        if call.name == "stop":
            t.result = {"mode": "stop"}
            return {"ok": True, "feedback": "已停止"}
        t.snapshot = {**t.snapshot, "controls": [{"role": "edit", "name": "姓名", "value": "王小明"}]}
        return {"ok": True, "feedback": "内容已核实", "verified": True, "progress": True}

    t.apply = apply
    model = AsyncMock(side_effect=[command("write_text", id=1, text="王小明"), command("stop", summary="已填")])
    monkeypatch.setattr(planner, "request_json", model)
    await planner.Planner(t.text).continue_task(t)
    assert t.refreshes == 0


@pytest.mark.asyncio
async def test_a_judgment_finish_is_reviewed_once_and_can_be_corrected(turn, monkeypatch):
    t = turn
    t.text = "在商城里找到最便宜的无线耳机加入购物车"
    seen = []

    async def apply(calls):
        (call,) = calls
        seen.append(call.name)
        t.trail.append((call.name, True))
        if call.name in ("stop", "finish"):
            t.result = {"mode": call.name}
        return {"ok": True, "feedback": "控件已变化", "verified": True}

    t.apply = apply
    finish = command("finish", summary="已加入轻羽青春版 ¥189", evidence="购物车显示轻羽青春版")
    model = AsyncMock(
        side_effect=[
            finish,
            {**command("click_control", id=1), "notes": ["S1 ¥149 < 轻羽 ¥189，最便宜的是 S1"]},  # the review
            command("stop", summary="已更正"),
        ]
    )
    monkeypatch.setattr(planner, "request_json", model)
    await planner.Planner(t.text).continue_task(t)
    assert seen[0] == "click_control"  # the reviewed correction ran instead of the finish
    review_prompt = model.await_args_list[1].args[0]
    assert "复核结束结论" in review_prompt and "proposed_finish" in model.await_args_list[1].args[1]


@pytest.mark.asyncio
async def test_a_spreadsheet_finish_is_reviewed_against_the_cells(turn, monkeypatch):
    t = turn
    t.text = "把四家公司的营收填进表格"
    t.snapshot = {**t.snapshot, "sheet": {"active": "A1", "rows": {}, "last_filled_row": None}}
    t.observe = AsyncMock(return_value=t.snapshot)
    seen = []

    async def apply(calls):
        (call,) = calls
        seen.append(call.name)
        t.trail.append((call.name, True))
        if call.name in ("stop", "finish"):
            t.result = {"mode": call.name}
        return {"ok": True, "feedback": "已执行", "verified": True}

    t.apply = apply
    model = AsyncMock(
        side_effect=[
            command("finish", summary="已写入", evidence="A1:B4 已写入"),
            {**command("observe"), "notes": ["view.sheet 里 A1:B4 是空的，尚未写入"]},  # the review
            command("stop", summary="未完成"),
        ]
    )
    monkeypatch.setattr(planner, "request_json", model)
    await planner.Planner(t.text).continue_task(t)
    assert "finish" not in seen  # the empty sheet did not pass as written


@pytest.mark.asyncio
async def test_a_pipelined_finish_is_reviewed_too(turn, monkeypatch):
    t = turn
    t.text = "找出订单金额大于 500 的待发货订单"
    finish = command("finish", summary="找到两单", evidence="DD2026127、DD2026143")
    t.pipeline.take = Mock(side_effect=[finish, None, None, None])
    seen = []

    async def apply(calls):
        (call,) = calls
        seen.append(call.name)
        t.trail.append((call.name, True))
        if call.name in ("stop", "finish"):
            t.result = {"mode": call.name}
        return {"ok": True, "feedback": "已执行", "verified": True}

    t.apply = apply
    t.control.need_result = True
    model = AsyncMock(side_effect=[
        {**command("click_control", id=1), "notes": ["DD2026131 ¥505 > 500，也符合"]},  # the review
        *[command("stop", summary="已更正")] * 6,
    ])
    monkeypatch.setattr(planner, "request_json", model)
    await planner.Planner(t.text).continue_task(t)
    assert "复核结束结论" in model.await_args_list[0].args[0] and seen[0] == "click_control"
