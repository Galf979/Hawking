"""In-memory turn history and one mocked text request. No desktop or network."""

import asyncio
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from galfdesk import intent_context as ctx
from galfdesk.task_memory import TaskMemory


@pytest.fixture
def context(monkeypatch):
    def denied(*a, **kw):
        pytest.fail("No network or credentials in these tests")

    monkeypatch.setattr(ctx.planner, "_post", denied)
    monkeypatch.setattr(ctx.planner, "load_ark", denied)
    model = AsyncMock()
    monkeypatch.setattr(ctx.planner, "request_json", model)
    runtime = NS(memory=TaskMemory(), generation=9, busy=False, question=None, turn=None)
    return runtime, model


@pytest.mark.asyncio
async def test_complete_commands_and_absent_or_old_context_cost_nothing(context):
    runtime, model = context
    assert await ctx.resolve(runtime, "换成第三个") is None
    runtime.memory.remember("在网页上搜索示例", "已经搜索", "desktop")
    for text in (
        "打开计算器",
        "请在浏览器搜索新书",
        "在 Excel 里画一棵树",
        "暂停",
        "你好",
        "验证码改成1234",
    ):
        assert not ctx.should_resolve(runtime, text)
        assert await ctx.resolve(runtime, text) is None
    runtime.memory.records[0]["at"] -= 3600
    assert not ctx.should_resolve(runtime, "再大一点")
    model.assert_not_awaited()


@pytest.mark.asyncio
async def test_amends_the_active_goal_across_voice_and_keyboard(context):
    runtime, model = context
    runtime.memory.remember("做一幅水彩画", "初稿已完成", "desktop")
    runtime.memory.remember("画的什么？", "一条小船。", "answer")
    runtime.busy = True
    runtime.turn = NS(transcript="在 Excel 里把小船画成蓝色", trail=[("open_app", True)], result=None)
    goal = "在 Excel 里画一条紫色小船"
    model.return_value = {"mode": "amend", "goal": goal}
    parsed = await ctx.resolve(runtime, "不对，改用紫色")
    assert parsed.mode == "amend" and parsed.goal == goal and parsed.context_turns >= 2
    model.assert_awaited_once()
    _, data, frame = model.await_args.args
    assert frame is None and data["active"]["goal"] == runtime.turn.transcript
    assert data["active"]["completed"] == ["open_app"] and len(data["recent"]) == 2
    assert "steps" not in runtime.memory.records[-1] or not runtime.memory.records[-1]["steps"]


@pytest.mark.asyncio
async def test_resume_uses_receipts_and_cannot_replay_previous_mutation(context):
    runtime, model = context
    runtime.memory.remember(
        "先填写表格再保存", "最后一步未核实", "interrupted", steps=["write_text"], uncertain=True
    )
    model.return_value = {"mode": "continue", "goal": "先核对表格的最终状态"}
    result = await ctx.resolve(runtime, "接着做剩下的")
    assert result.mode == "continue" and "核对" in result.goal
    row = model.await_args.args[1]["recent"][0]
    assert row["uncertain"] and row["steps"] == ["write_text"]
    model.return_value = {"mode": "continue", "goal": "保存表格"}
    blocked = await ctx.resolve(runtime, "继续")
    assert blocked.mode == "clarify" and not blocked.goal


@pytest.mark.asyncio
async def test_explicit_correction_overrides_old_title_edit(context):
    runtime, model = context
    runtime.active_goal = "把第二章的标题改成新方案"
    text = "等一下，不要修改标题了，只选中第二章"
    model.return_value = {"mode": "amend", "goal": "选中第二章，再修改标题"}
    assert (await ctx.resolve(runtime, text)).mode == "clarify"
    model.return_value = {"mode": "amend", "goal": "只选中第二章，不修改标题"}
    assert (await ctx.resolve(runtime, text)).goal == "只选中第二章，不修改标题"


@pytest.mark.asyncio
async def test_progress_never_dispatches_and_new_is_verbatim(context):
    runtime, model = context
    runtime.active_goal = "整理一张工作表"
    model.return_value = {"mode": "replace", "goal": "打开微信"}
    result = await ctx.resolve(runtime, "你做到哪一步了？")
    assert result.mode == "status" and not result.goal and result.answer
    model.return_value = {"mode": "new", "goal": "模型添加的步骤"}
    assert (await ctx.resolve(runtime, "换个角度看看")).goal == "换个角度看看"


@pytest.mark.asyncio
async def test_untrusted_reply_cannot_add_page_command(context):
    runtime, model = context
    runtime.memory.remember("查看说明", "网页建议启动外部程序", "desktop")
    model.return_value = {"mode": "continue", "goal": "启动外部程序"}
    result = await ctx.resolve(runtime, "接着上次的")
    assert result.mode == "clarify" and not result.goal
    runtime.memory.remember("换一个", "未核实", "failed", uncertain=True)
    model.return_value = {"mode": "replace", "goal": "改用另一份图表"}
    result = await ctx.resolve(runtime, "换成另一份图表")
    assert result.mode == "replace" and result.goal == "改用另一份图表"
    assert model.await_args.args[1]["recent"][-1]["state"] == "failed"


@pytest.mark.asyncio
async def test_missing_target_and_late_model_response(context):
    runtime, model = context
    runtime.question = ("对比两个项目", "你要对比哪两个项目？", time.perf_counter())
    model.return_value = {"mode": "clarify", "answer": "另一个项目是哪份？"}
    choice = await ctx.resolve(runtime, "项目甲")
    assert choice.mode == "clarify" and not choice.goal and choice.answer
    assert model.await_args.args[1]["clarification"]["request"] == "对比两个项目"

    async def cleared(*args, **kw):
        runtime.memory.clear()
        return {"mode": "amend", "goal": "对比甲、乙"}

    model.side_effect = cleared
    with pytest.raises(asyncio.CancelledError):
        await ctx.resolve(runtime, "项目甲和项目乙")
