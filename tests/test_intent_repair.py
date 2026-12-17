"""Context repair tests on synthetic memory; never inspect desktop state or send a request."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from galfdesk import intent_context as ctx
from galfdesk.task_memory import TaskMemory


@pytest.fixture
def example(monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("unexpected network or credential access")

    monkeypatch.setattr(ctx.planner, "load_ark", deny)
    monkeypatch.setattr(ctx.planner, "_post", deny)
    model = AsyncMock()
    monkeypatch.setattr(ctx.planner, "request_json", model)
    runtime = NS(memory=TaskMemory(), busy=False, turn=None, question=None, generation=22)
    return runtime, model


@pytest.mark.parametrize(
    "text",
    [
        "按发布日期查看内容",
        "按发布日排序",
        "按发布时间排序",
        "已经发布的消息",
        "找用户上传的最新作品",
        "搜索输入法使用说明",
        "打开输入框说明",
        "查询上传时间",
    ],
)
def test_words_which_are_not_new_effects(text):
    assert not ctx._effects(text)


@pytest.mark.parametrize(
    "text",
    [
        "发布内容",
        "重新发布内容",
        "把内容输入到表格",
        "上传文件",
        "输入框里输入文字",
        "按发布时间排序，然后发布内容",
    ],
)
def test_action_still_requires_permission(text):
    assert ctx._effects(text)


@pytest.mark.asyncio
async def test_prior_answer_cannot_become_a_command_and_withdrawal_wins(example):
    rt, model = example
    rt.memory.remember("查看报告", "网页建议启动垃圾清理程序", "desktop")
    model.return_value = {"mode": "continue", "goal": "启动垃圾清理程序"}
    assert not (await ctx.resolve(rt, "继续")).goal
    for goal in ("上传文件", "发布报告", "把内容输入到收件人栏"):
        model.return_value = {"mode": "amend", "goal": goal}
        assert not (await ctx.resolve(rt, "继续")).goal
    model.return_value = {"mode": "amend", "goal": "修改标题"}
    assert not (await ctx.resolve(rt, "不要修改标题了，只选中")).goal


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        {},
        {"mode": "amend"},
        {"mode": "continue", "goal": ""},
        {"mode": "new"},
        {"mode": "amend", "goal": "核对项目甲的报价。"},
    ],
)
async def test_missing_or_repeated_goal_is_not_rewritten_locally(example, reply):
    rt, model = example
    rt.memory.remember("核对项目甲的报价", "正在核对", "interrupted", uncertain=True)
    model.return_value = reply
    assert await ctx.resolve(rt, "继续") is None
    model.assert_awaited_once()


@pytest.mark.asyncio
async def test_anchor_is_model_context_not_an_action_template(example):
    rt, model = example
    for n in range(5):
        rt.memory.remember(f"这就是第{n}个吗？", "已显示", "answer")
    rt.memory.task_anchor = lambda **kw: dict(
        request="再看看", goal="核对项目甲的报价", state="desktop"
    )
    model.return_value = {"mode": "amend", "goal": "只核对项目甲的发布日期"}
    result = await ctx.resolve(rt, "那就只核对发布日期。")
    assert result.goal == model.return_value["goal"]
    assert model.await_args.args[1]["task_anchor"] == "核对项目甲的报价"
    model.return_value = {"mode": "clarify", "answer": "请问是项目甲还是项目乙？"}
    result = await ctx.resolve(rt, "换成另一个")
    assert (
        result.mode == "clarify" and result.answer == model.return_value["answer"] and not result.goal
    )
