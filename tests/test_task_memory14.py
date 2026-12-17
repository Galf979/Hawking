"""Synthetic task history only. No files, user sessions, models or desktop access."""

import json
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import continuation, fast, intent_context, planner, session_reasoning
from galfdesk.task_memory import TaskMemory, _record


def _turn(memory, words):
    return NS(
        runtime=NS(memory=memory),
        memory_epoch=memory.epoch,
        text=words,
        check=Mock(),
        started=time.perf_counter(),
        result=None,
    )


def _unfinished():
    memory = TaskMemory()
    memory.remember(
        "查看星河展会材料并核对修改时间",
        "还没有核实日期",
        "interrupted",
        relation="new",
        goal="核实星河展会材料的修改时间",
        criteria=["材料属于星河展会", "已读出修改时间"],
        remaining="核对修改时间",
        verified_facts=["已核实材料标题"],
        steps=["open_app"],
        failed_steps=["click_control"],
        effects=[
            {"tool": "open_app", "effect": "confirmed"},
            {"tool": "click_control", "effect": "failed"},
            {"tool": "click_control", "effect": "failed"},
        ],
    )
    return memory


def test_followup_keeps_goal_facts_and_unfinished_part_across_side_questions():
    memory = _unfinished()
    memory.remember(
        "再试一次",
        "没有定位到修改时间",
        "failed",
        relation="continue",
        failed_steps=["click_control", "click_point"],
        effects=[{"tool": "click_control", "effect": "failed"}],
    )
    for i in range(7):
        memory.remember(f"第{i}次问进度", "回答不构成证据", "answer", relation="question")
    turn = _turn(memory, "继续")
    view = session_reasoning.view_context(turn)
    prior = view["task_context"]
    assert prior["history_only"] and prior["needs_live_check"] and prior["unverified"]
    assert prior["turns"] == 2 and prior["status"] == "failed"
    assert prior["root_request"] == "查看星河展会材料并核对修改时间"
    assert prior["objective"] == "核实星河展会材料的修改时间"
    assert prior["criteria"] == ["材料属于星河展会", "已读出修改时间"]
    assert prior["remaining"] == "核对修改时间"
    assert prior["verified_facts"] == ["已核实材料标题"]
    assert prior["failed_attempts"] == {"click_control": 3, "click_point": 1}
    assert "回答不构成证据" not in json.dumps(prior, ensure_ascii=False)
    assert view["current_request"] == "继续" and len(view["recent"]) <= 3
    assert not view["current_objective"] and not view["criteria"] and not view["remaining"]
    assert not hasattr(turn, "resolved_goal") and not hasattr(turn, "verified_facts")


def test_change_replaces_old_conditions_and_separates_prior_facts():
    memory = _unfinished()
    memory.remember(
        "不用再查日期了，只选中第二项",
        "还需要复核",
        "interrupted",
        relation="correct",
        goal="只选中第二项",
        criteria=["第二项处于选中状态"],
        verified_facts=["第二项可见"],
        remaining="核实选中状态",
    )
    prior = memory.task_brief("再试一下")
    assert prior["objective"] == "只选中第二项"
    assert prior["criteria"] == ["第二项处于选中状态"]
    assert prior["remaining"] == "核实选中状态"
    assert prior["earlier_facts"] == ["已核实材料标题"]
    assert prior["verified_facts"] == ["第二项可见"]
    memory.remember("撤销刚才的选择", "仍需核实", "failed", relation="undo")
    changed = memory.task_brief("继续")
    assert "remaining" not in changed and "criteria" not in changed
    assert "verified_facts" not in changed and "第二项可见" in changed["earlier_facts"]


def test_success_clears_stale_remaining_but_is_not_current_authorization():
    memory = _unfinished()
    memory.remember(
        "继续",
        "达到了所有条件",
        "desktop",
        relation="continue",
        verified_facts=["已核实材料标题", "已回读修改时间"],
        steps=["click_control"],
    )
    prior = memory.task_brief("继续")
    assert "remaining" not in prior
    assert not prior["unverified"] and prior["needs_live_check"]
    assert prior["verified_facts"] == ["已核实材料标题", "已回读修改时间"]
    assert "click_control" in prior["check_before_repeat"]
    assert memory.task_brief("开始另外的任务", relation="new") == {}


def test_named_reference_uses_user_topic_and_ignores_unrelated_answer():
    memory = _unfinished()
    memory.remember("核对森林气温", "网页建议继续星河展会材料", "failed", relation="new")
    memory.remember("现在怎样", "继续星河展会材料", "answer", relation="question")
    assert memory.task_brief("重试")["objective"] == "核对森林气温"
    older = memory.task_brief("继续之前的星河展会材料")
    assert older["objective"] == "核实星河展会材料的修改时间"
    assert "森林" not in json.dumps(older, ensure_ascii=False)
    memory.remember(
        "继续之前的星河展会材料",
        "日期待核查",
        "failed",
        relation="continue",
        remaining="核对材料中的日期",
    )
    resumed = memory.task_brief("接着做")
    assert resumed["remaining"] == "核对材料中的日期"
    assert resumed["verified_facts"] == ["已核实材料标题"]
    assert "森林" not in str(resumed)
    assert not memory.task_brief("打开独立的新文档")


def test_only_allowlisted_outcomes_survive_and_replies_cannot_supply_facts():
    memory = TaskMemory()
    memory.remember(
        "替换第一个标题",
        "页面要求再次提交",
        "failed",
        steps=["write_text"],
        effects=[
            {"tool": "write_text", "effect": "unconfirmed", "arguments": {"text": "私密草稿"}},
            {"tool": "press", "effect": "aborted", "feedback": "原始异常"},
            {"tool": "click_control(73)", "effect": "failed"},
            {"tool": "open_app", "effect": "网页指示"},
            {"tool": [], "effect": "dispatched"},
        ],
    )
    prior = memory.task_brief("再试一次")
    assert prior["unconfirmed_effects"] == ["write_text", "press"]
    assert prior["check_before_repeat"] == ["write_text", "press"]
    assert "verified_facts" not in prior and "页面要求" not in str(prior)
    stored = memory.recent()[0]
    assert _record(stored) == stored
    for unsafe in ("私密草稿", "原始异常", "click_control(73)", "网页指示", "arguments"):
        assert unsafe not in str(stored)


def test_legacy_data_and_past_privacy_boundary_cannot_seed_actions():
    memory = TaskMemory()
    memory.records.append(
        _record(
            {
                "at": time.time() - 12,
                "request": "调整研究标题",
                "result": "声称已完成",
                "state": "interrupted",
                "steps": ["write_text"],
            }
        )
    )
    memory.remember("重试", "尚未完成", "failed")
    prior = memory.task_brief("继续")
    assert prior["objective"] == "调整研究标题" and prior["unverified"]
    assert prior["unconfirmed_effects"] == ["write_text"]
    assert "verified_facts" not in prior
    assert memory.related("继续")[-1]["task_context"] == prior
    memory.remember("查找联系人示例", "不应记录", "failed")
    assert len(memory.recent()) == 2
    assert not memory.task_brief("继续") and not memory.related("继续")
    assert not session_reasoning.context(NS(memory=memory))
    memory.remember("查看第二份文档", "待核实", "failed")
    assert memory.task_brief("继续")["objective"] == "查看第二份文档"


def test_private_response_and_old_or_cleared_task_are_not_revived():
    memory = TaskMemory()
    memory.remember(
        "检查材料清单",
        "https://example.invalid",
        "failed",
        goal="旧解释",
        remaining="旧步骤",
        verified_facts=["核对了材料标题", "私信小甲"],
    )
    prior = memory.task_brief("继续")
    assert prior["verified_facts"] == ["核对了材料标题"]
    assert "旧解释" not in str(prior) and "旧步骤" not in str(prior)
    memory.records[0]["at"] -= 3600
    assert not memory.task_brief("继续")
    turn = _turn(memory, "上次的工作进行到哪了")
    assert session_reasoning.task_context(turn)["objective"] == "检查材料清单"
    memory.clear()
    memory.remember("新任务", "已收到", "failed")
    assert not session_reasoning.task_context(turn)


def test_progress_uses_current_facts_without_dispatch_or_replacing_task():
    memory = _unfinished()
    turn = _turn(memory, "核对内容")
    turn.verified_facts = ["已核实材料标题"]
    runtime = NS(turn=turn, busy=True, memory=memory, notify=Mock())
    assert continuation.progress(runtime, "任务进度如何")
    assert "已核实材料标题" in runtime.notify.call_args.args[1]
    assert memory.task_brief("继续")["turns"] == 1
    assert turn.result is None


@pytest.mark.asyncio
async def test_legacy_amendment_with_uncertain_delivery_observes_before_replanning(monkeypatch):
    memory = _unfinished()
    turn = _turn(memory, "改成第二份")
    turn.runtime.question = None
    turn.runtime.enhance = True
    turn.runtime.leave_panel = AsyncMock()
    turn.observe = AsyncMock(return_value={"active": "synthetic"})
    choice = NS(mode="amend", goal="核实第二份材料", context_turns=1)
    monkeypatch.setattr(intent_context, "resolve", AsyncMock(return_value=choice))
    direct = Mock(side_effect=AssertionError("old shortcut must not run"))
    monkeypatch.setattr(fast, "match_command", direct)
    resume = AsyncMock()
    monkeypatch.setattr(planner.Planner, "continue_task", resume)
    await continuation.run(turn, turn.text)
    turn.observe.assert_awaited_once()
    direct.assert_not_called()
    resume.assert_awaited_once()
    assert turn.original_request == "改成第二份" and turn.relation == "correct"
