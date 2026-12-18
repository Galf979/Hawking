"""Synthetic conversations only. No application, model, user history or screen access."""

import json
from types import SimpleNamespace as NS

from galfdesk import session_reasoning as session
from galfdesk.task_memory import TaskMemory


def turn():
    return NS(
        runtime=NS(memory=TaskMemory()),
        original_request="只选中第三项，不修改内容",
        text="不应代替原话的推测",
        schema={
            "observe": {"properties": {}, "required": []},
            "select_item": {"properties": {"id": {"type": "integer"}}, "required": ["id"]},
        },
    )


def decision(**changes):
    return {
        "name": "select_item",
        "arguments": {"id": 3},
        "objective": "第三项选中且内容不变",
        "criteria": ["第三项选中", "内容不变"],
        "relation": "correct",
        "remaining": "核对选中状态",
        "completion": "continue",
        **changes,
    }


def test_old_summary_and_attempts_never_promoted_to_success():
    t = turn()
    memory = t.runtime.memory
    memory.remember("编辑第一项", "已编辑", "desktop", steps=["write_text"])
    memory.remember("真的改了？", "看起来是的", "answer")
    memory.remember(
        "先别改了",
        "未能核实",
        "failed",
        failed_steps=["click_control"],
        verified_facts=["已看到第三项"],
        uncertain=True,
        relation="correct",
    )
    first, answer, failed = session.context(t.runtime)
    assert first["tools"] == ["write_text"]
    assert first["earlier_reply_only"] == "已编辑" and first["unverified"]
    assert "verified_facts" not in first and "outcome" not in first
    assert answer["earlier_reply_only"] == "看起来是的" and answer["unverified"]
    assert failed["unverified"] and failed["failed_steps"] == ["click_control"]
    assert failed["verified_facts"] == ["已看到第三项"] and failed["relation"] == "correct"
    view = session.view_context(t)
    assert view["current_request"] == t.original_request and not view["current_objective"]


def test_repair_changes_method_not_goal_or_final_conditions():
    t = turn()
    session.update_objective(t, decision())
    session.update_objective(
        t,
        decision(
            name="observe",
            arguments={},
            completion="repair",
            criteria=["第三项选中"],
            remaining="核对内容",
        ),
    )
    assert t.remaining == "核对内容" and t.criteria == ["第三项选中", "内容不变"]
    session.update_objective(t, decision(name="observe", arguments={}, objective="向用户解释失败"))
    assert t.model_objective == t.resolved_goal == "第三项选中且内容不变"
    assert t.remaining == "核对内容"
    t.original_request = "撤销之前对第一项的修改"
    session.update_objective(
        t,
        decision(
            relation="undo", objective="恢复第一项原始内容", criteria=["第一项内容已恢复"], remaining=""
        ),
    )
    assert t.initial_objective == "第三项选中且内容不变"
    assert t.relation == "undo" and t.resolved_goal == "恢复第一项原始内容"
    assert t.criteria == ["第一项内容已恢复"] and t.remaining == ""


def test_terminal_unknown_and_invalid_tool_data_cannot_set_or_replace_a_goal():
    t = turn()
    for name in ("finish", "ignore", "stop", "answer", "clarify", "unknown"):
        session.update_objective(t, decision(name=name))
    for args in ({}, {"id": True}, {"id": 3, "other": 4}, {"id": "三"}):
        session.update_objective(t, decision(arguments=args))
    assert not hasattr(t, "resolved_goal")
    session.update_objective(t, decision())
    session.update_objective(t, decision(name="stop", objective="改为报告失败"))
    assert t.resolved_goal == "第三项选中且内容不变"


def test_old_or_sensitive_fields_do_not_become_current_commands():
    t = turn()
    memory = t.runtime.memory
    for idx in range(12):
        memory.remember(f"第{idx}次询问", "说明", "answer")
    memory.remember(
        "继续",
        "还没有完成",
        "interrupted",
        uncertain=True,
        criteria=["选中第三项", "密码字段", "甲" * 110],
        remaining="验证码",
        verified_facts=["用户名密码", "可见三项"],
        failed_steps=["observe", "click_control(22)"],
        relation="continue",
    )
    view = session.view_context(t)
    assert len(view["recent"]) <= 6 and t.context_turns == len(view["recent"])
    assert view["recent"][-1]["verified_facts"] == ["可见三项"]
    assert view["recent"][-1]["failed_steps"] == ["observe"]
    assert view["recent"][-1]["criteria"] == ["选中第三项"]
    assert not view["criteria"] and not view["remaining"]
    value = json.dumps(view, ensure_ascii=False)
    assert all(v not in value for v in ("密码", "验证码", "click_control(22)", "甲" * 110))


def test_corroboration_is_not_lost_when_the_reply_is_unchanged():
    t = turn()
    m = t.runtime.memory
    m.remember("查看第三项", "已选中", "desktop")
    m.remember("查看第三项", "已选中", "desktop", verified_facts=["控件显示选中"])
    first, checked = session.context(t.runtime)
    assert first["unverified"] and not checked.get("unverified")
    assert checked["earlier_reply_only"] == "已选中"
    assert checked["verified_facts"] == ["控件显示选中"]
    assert "completion" in session.DECIDE and "repair" in session.DECIDE


def test_long_history_keeps_latest_utterance_and_complete_conditions():
    t = turn()
    conditions = [f"第{i}项" + "需要核查" * 23 for i in range(6)]
    for i in range(12):
        t.runtime.memory.remember(
            "甲" * 450 + str(i),
            "乙" * 240,
            "failed",
            criteria=conditions,
            verified_facts=conditions,
            relation="continue",
        )
    view = session.view_context(t)
    assert view["current_request"] == t.original_request
    assert len(json.dumps(view["recent"], ensure_ascii=False)) < 5700
    assert view["recent"][-1]["user"].endswith("11")
    assert view["recent"][-1]["criteria"] == conditions
    t.runtime.memory.remember("有进展吗", "尚未完成", "desktop", relation="question")
    assert t.runtime.memory.task_anchor()["request"].endswith("11")


def test_new_observation_or_refusal_can_correct_the_first_interpretation():
    for name, ok in [("observe", True), ("find_app", True), ("select_item", False)]:
        t = turn()
        t.trail = []
        session.update_objective(
            t, decision(name="observe", arguments={}, objective="找到第一项", criteria=["第一项可见"])
        )
        t.trail.append((name, ok))
        if ok:
            t.effect_at = 5
        else:
            t.last_failure = "未找到唯一控件"
        session.update_objective(t, decision(completion="repair"))
        assert t.initial_objective == "找到第一项"
        assert t.model_objective == t.resolved_goal == "第三项选中且内容不变"
        assert t.criteria == ["第三项选中", "内容不变"]
        t.trail.append(("observe", True))
        session.update_objective(t, decision(objective="向用户解释操作失败"))
        assert t.model_objective == "第三项选中且内容不变"


def test_prior_effect_freezes_goal_but_progress_can_change():
    for marker in (
        {"trail": [("select_item", True)]},
        {"dispatched_at": 42},
        {"pending_change": object()},
        {"uncertain": {"action"}},
    ):
        t = turn()
        session.update_objective(t, decision(criteria=["内容不变"]))
        t.snapshot = {"active": "new"}
        vars(t).update(marker)
        session.update_objective(
            t, decision(objective="核对第三项的选择和内容", remaining="核对原始内容")
        )
        assert t.resolved_goal == "第三项选中且内容不变"
        assert t.remaining == "核对原始内容"
        assert set(t.criteria) == {"内容不变", "第三项选中"}
