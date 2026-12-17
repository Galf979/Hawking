"""Local Seed event traces with synthetic tools. No windows, audio or network."""

import asyncio
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import claim_guard
from galfdesk.live import Duplex, SpokenPlan

pytestmark = pytest.mark.asyncio
ASR = "conversation.item.input_audio_transcription."
FC = "response.function_call_arguments.done"


@pytest.fixture
def link():
    runtime = NS(
        armed=True,
        busy=False,
        model_led=True,
        enhance=True,
        generation=10,
        hold_until=0,
        turn=None,
        check_progress=Mock(return_value=False),
        memory=NS(task=Mock(return_value=None), remember=Mock()),
    )

    def stop(log):
        runtime.generation += 1
        runtime.busy = False
        runtime.turn = None

    def start(audio, provider=None, *, text=""):
        stop(False)
        runtime.busy = True
        runtime.turn = NS(generation=runtime.generation)

    runtime.stop = Mock(side_effect=stop)
    runtime.start = Mock(side_effect=start)
    channel = Duplex(runtime, "", Mock())
    channel.running = True
    channel.wire = NS(send=AsyncMock())
    return channel


async def emit(link, kind, key="a", **fields):
    await link.event(
        {"type": kind, ("item_id" if kind.startswith(ASR) else "question_id"): key, **fields}
    )


async def settle(link):
    if link.pending:
        await asyncio.wait_for(asyncio.gather(*list(link.pending)), 1.6)


def call(name, suffix=""):
    return {"call_id": name + suffix, "name": name, "arguments": "{}"}


@pytest.mark.parametrize(
    "request_text",
    [
        "啊，对对对，是这个是这个是这个。所以你先帮我打开资料库，我想看一看我的这个进度。你知道，就是我有没有，我的有没有被接收，你能帮我打开吗？",
        "能帮我打开吗？",
        "你能帮我点击吗？",
        "刚才你打开了吗？现在帮我选中第二行。",
        "对对对，就是这个，接下来请打开网页。",
    ],
)
async def test_polite_action_request_is_not_a_progress_query(link, request_text):
    link.r.planner_profile = "realtime"
    assert claim_guard.explicit_operation(request_text)
    assert not claim_guard.information_only(request_text)
    assert not claim_guard.status_question(request_text)
    await emit(link, ASR + "completed", text=request_text)
    await emit(link, "response.created")
    await emit(link, FC, items=[call("focus_window")])
    await settle(link)
    link.r.start.assert_called_once()
    plan = link.r.start.call_args.args[1]
    assert isinstance(plan, SpokenPlan) and plan.transcript == request_text


@pytest.mark.parametrize(
    "question",
    [
        "你打开了吗？",
        "你帮我打开过吗？",
        "怎么打开吗？",
        "你能打开吗？",
        "我只是问你能帮我打开吗？",
        "你打开文件了吗？",
        "你刚才做了什么？",
        "需要我打开吗？",
    ],
)
async def test_progress_or_capability_cannot_start_work(link, question):
    link.r.planner_profile = "realtime"
    assert not claim_guard.explicit_operation(question)
    await emit(link, ASR + "completed", text=question)
    await emit(link, "response.created")
    await emit(link, FC, items=[call("click_point")])
    await emit(link, "response.done")
    await settle(link)
    link.r.start.assert_not_called()


@pytest.mark.parametrize("text", ["哎，对对对，就是这个。搜对", "嗯，你找对了。", "对，就是那个。"])
async def test_positive_aside_keeps_owner_and_never_replaces_search(link, text):
    link.r.planner_profile = "realtime"
    await emit(link, ASR + "completed", text="请帮我搜索资料网站。")
    await emit(link, "response.created")
    await emit(link, FC, items=[call("web_search")])
    await settle(link)
    owner = link.r.turn
    await emit(link, ASR + "started", "agree")
    await emit(link, ASR + "completed", "agree", text=text)
    await emit(link, "response.created", "agree")
    await emit(link, FC, "agree", items=[call("verify")])
    await emit(link, "response.done", "agree")
    await settle(link)
    link.r.start.assert_called_once()
    link.r.stop.assert_not_called()
    assert link.r.turn is owner and not link.r.hold_until
    link.notify.assert_any_call("acknowledgement", text)


async def test_clear_final_without_provider_response_is_rescued_once(link, monkeypatch):
    link.r.planner_profile = "realtime"
    monkeypatch.setattr(SpokenPlan, "CALL_TIMEOUT", 0.025)
    text = "对，就是这个，请先帮我打开这个网站，你能帮我打开吗？"
    await emit(link, ASR + "completed", text=text)
    await settle(link)
    await emit(link, "response.created")
    await emit(link, FC, items=[call("web_open")])
    await settle(link)
    link.r.start.assert_called_once_with(None, text=text)
    assert link.r.turn.seed_handoff_reason == "tool_timeout"


async def test_chat_keeps_multiple_fragments_and_filters_cumulative_duplicates(link):
    await emit(link, ASR + "completed", text="请解释一下什么是惯性？")
    await emit(link, "response.created")
    for part in ("物体", "物体保持", "物体保持", "自身运动状态的性质。"):
        await emit(link, "response.output_text.done", text=part)
    link.r.memory.remember.assert_not_called()
    await emit(link, "response.done")
    await settle(link)
    link.r.start.assert_not_called()
    assert link.r.memory.remember.call_args.args == (
        "请解释一下什么是惯性？",
        "物体保持自身运动状态的性质。",
        "answer",
    )


@pytest.mark.parametrize(
    ("user", "reply", "prior"),
    [
        ("这跟之前说的差得有点远。", "这次一定符合预期。", True),
        ("边上那一圈，稍微浅一点。", "好的。", False),
        ("就那样。", "我现在就来。", False),
        ("这里也一样吧。", "没问题。", True),
    ],
)
async def test_unresolved_operation_is_reviewed_once_using_user_text(link, user, reply, prior):
    if prior:
        link.r.memory.task.return_value = {"state": "desktop", "steps": ["a"], "request": "先前操作"}
    await emit(link, ASR + "completed", text=user)
    await emit(link, "response.created")
    await emit(link, "response.output_text.done", text=reply)
    await emit(link, "response.done")
    await emit(link, "response.done")
    await settle(link)
    link.r.start.assert_called_once_with(None, text=user)
    link.r.memory.remember.assert_not_called()


@pytest.mark.parametrize(
    "event", ["failed", "背景噪声", "嗯嗯", "你在吗？", "我知道了", "进度如何？", "你继续吧", "对。"]
)
async def test_background_or_smalltalk_releases_hold_without_canceling_live_operation(link, event):
    link.r.busy = True
    await emit(link, ASR + "started")
    assert link.r.hold_until > time.monotonic()
    link.r.stop.assert_not_called()
    if event == "failed":
        await emit(link, ASR + "failed")
    else:
        await emit(link, ASR + "completed", text=event)
        await emit(link, "response.created")
        await emit(link, "response.output_text.done", text="好的。")
        await emit(link, "response.done")
    await settle(link)
    assert not link.r.hold_until and link.r.generation == 10
    link.r.start.assert_not_called()
    link.r.stop.assert_not_called()


@pytest.mark.parametrize("busy", [True, False])
async def test_prohibition_stops_active_generation_but_cannot_trigger_new_work(link, busy):
    link.r.busy = busy
    await emit(link, ASR + "completed", text="请不要再改了。")
    assert link.r.stop.call_count == int(busy)
    await emit(link, "response.created")
    await emit(link, FC, items=[call("click_control")])
    await emit(link, "response.done")
    await settle(link)
    link.r.start.assert_not_called()


@pytest.mark.parametrize("late", [False, True])
async def test_answer_tool_has_no_special_permission_to_claim_execution(link, late):
    user = "我要的是上次那种效果。"
    link.r.memory.task.return_value = {"state": "failed", "uncertain": True}
    await emit(link, ASR + "started")
    if not late:
        await emit(link, ASR + "completed", text=user)
    await emit(link, "response.created")
    await emit(link, FC, items=[dict(call("answer"), arguments='{"text":"没问题。"}')])
    await emit(link, "response.done")
    if late:
        await emit(link, ASR + "completed", text=user)
    await settle(link)
    link.r.start.assert_called_once_with(None, text=user)
    link.r.memory.remember.assert_not_called()
    assert link.wire.send.await_count == 1


@pytest.mark.parametrize("name", ["ignore", "answer"])
async def test_verbal_tool_leaves_existing_generation_untouched(link, name):
    link.r.busy = True
    await emit(link, ASR + "started")
    await emit(link, "response.created")
    item = call(name)
    if name == "answer":
        item["arguments"] = '{"text":"在的。"}'
    await emit(link, FC, items=[item])
    await emit(link, ASR + "completed", text="你在吗？" if name == "answer" else "那里挺好。")
    await emit(link, "response.done")
    await settle(link)
    assert link.r.generation == 10 and not link.r.hold_until
    link.r.start.assert_not_called()
    link.r.stop.assert_not_called()
    assert link.r.memory.remember.call_count == int(name == "answer")


async def test_revised_goal_preempts_old_turn_before_network_and_real_fc_wins(link):
    link.r.busy = True
    old = link.question("old")
    old.calls.put_nowait([call("type")])
    await emit(link, ASR + "started")
    await emit(link, ASR + "delta", text="删除这个")
    link.r.stop.assert_not_called()
    user = "请把下面的内容原样保留，仅选中上一个。" + "保留英文间隔 Go Go " * 70
    user = user.strip()
    await emit(link, ASR + "completed", text="", transcript=user)
    link.r.stop.assert_called_once_with(False)
    assert link.r.generation == 11 and old.blocked and old.calls.empty()
    link.r.start.assert_not_called()
    await emit(link, "response.created")
    await emit(link, "response.output_text.done", text="收到。")
    await emit(link, FC, items=[call("focus_window")])
    await emit(link, FC, items=[call("observe")])
    await emit(link, "response.done")
    await settle(link)
    link.r.start.assert_called_once()
    plan = link.r.start.call_args.args[1]
    assert isinstance(plan, SpokenPlan)
    assert plan.transcript == link.r.turn.transcript == user
    assert plan.initial_tool == "focus_window"


async def test_external_stop_prevents_pending_rescue_and_late_calls(link):
    await emit(link, ASR + "completed", text="请把颜色恢复。")
    await emit(link, "response.created")
    await emit(link, "response.output_text.done", text="我马上试试。")
    await emit(link, "response.done")
    link.r.stop(False)
    await emit(link, FC, items=[call("click_control")])
    await settle(link)
    link.r.start.assert_not_called()


async def test_noisy_overlap_does_not_destroy_a_pending_task(link):
    await emit(link, ASR + "completed", text="请把颜色恢复。")
    await emit(link, "response.created")
    await emit(link, FC, items=[dict(call("answer"), arguments='{"text":"我正准备动手。"}')])
    await emit(link, FC, items=[call("observe")])
    await emit(link, ASR + "started", "noise")
    await asyncio.sleep(0.04)
    link.r.start.assert_not_called()
    await emit(link, ASR + "failed", "noise")
    await settle(link)
    link.r.start.assert_called_once()
    assert link.r.start.call_args.args[1].initial_tool == "observe"
    link.r.memory.remember.assert_not_called()


@pytest.mark.parametrize("late", [True, False])
@pytest.mark.parametrize("reply", ["tool", "text", "promise"])
async def test_connection_check_plus_observation_does_not_resume_prior_work(link, reply, late):
    text = "听得见吗？这有一大块空白。"
    link.r.memory.task.return_value = {"state": "failed", "uncertain": True, "steps": ["paint_sheet"]}
    link.r.busy = True
    await emit(link, ASR + "started")
    if not late:
        await emit(link, ASR + "completed", text=text)
    await emit(link, "response.created")
    if reply == "tool":
        await emit(link, FC, items=[call("paint_sheet")])
    else:
        await emit(
            link,
            "response.output_text.done",
            text="听得到。" if reply == "text" else "听得到。我现在就继续把它补好。",
        )
    await emit(link, "response.done")
    if late:
        await emit(link, ASR + "completed", text=text)
    await settle(link)
    assert claim_guard.information_only(text)
    assert link.r.generation == 10 and not link.r.hold_until
    link.r.start.assert_not_called()
    link.r.stop.assert_not_called()
    if reply != "text":
        link.r.memory.remember.assert_not_called()


@pytest.mark.parametrize(
    "user",
    [
        "你能不能别在这个里边去，你去在B站里面去搜索吧。记住我",
        "不要在这个视图执行。你去在新的目录里去查询吧。",
        "听得到我的声音吗？请去查一下昨天的记录。",
    ],
)
async def test_positive_clause_survives_constraint_or_line_check_without_a_receipt(link, user):
    assert claim_guard.explicit_operation(user) and not claim_guard.information_only(user)
    await emit(link, ASR + "completed", text=user)
    await emit(link, "response.created")
    await emit(link, "response.output_text.done", text="结果已经出来了，第一项是示例。")
    await emit(link, "response.done")
    await settle(link)
    link.r.start.assert_called_once_with(None, text=user)
    link.r.memory.remember.assert_not_called()
    assert claim_guard.claims_completion("结果已经出来了。")
    assert not claim_guard.claims_completion("如果结果出来了，可以再询问。")


@pytest.mark.parametrize("mode", ["active", "planner", "pending"])
async def test_consecutive_speech_one_generation_preserves_order_without_replaying_calls(link, mode):
    first = "先放大浏览器"
    second = "然后给我去找一下B站的视频"
    qualifier = "最新模型的视频，将"
    await emit(link, ASR + "completed", text=first)
    await emit(link, "response.created")
    if mode == "planner":
        await emit(link, "response.output_text.done", text="我正在处理。")
        await emit(link, "response.done")
    elif mode != "pending":
        await emit(link, FC, items=[call("window_state")])
    if mode != "pending":
        await settle(link)
        assert link.r.start.call_count == 1
    for idx, piece in enumerate((second, qualifier), 1):
        key = str(idx)
        await emit(link, ASR + "started", key)
        await emit(link, ASR + "completed", key, text=piece)
        await emit(link, "response.created", key)
        await emit(link, FC, key, items=[call("stale", key)])
        await emit(link, "response.done", key)
        if mode != "pending":
            assert link.r.turn.speech_revision == idx
    await settle(link)
    assert link.r.generation == 11 and not link.r.hold_until
    link.r.stop.assert_not_called()
    link.r.start.assert_called_once()
    assert link.r.turn.speech_additions == (second, qualifier)
    assert link.r.turn.speech_revision == 2
    assert link.questions["a"].transcript == first
    if mode == "active":
        plan = link.r.start.call_args.args[1]
        plan.recover = AsyncMock()
        turn = link.r.turn
        turn.result, turn.trail = None, []
        await asyncio.wait_for(plan.run(turn, None), 0.2)
        plan.recover.assert_awaited_once_with(turn)
    else:
        link.r.start.assert_called_once_with(None, text=first)


@pytest.mark.parametrize("negation", ["停止", "不要再操作了。", "不行。"])
async def test_cancel_also_fences_a_request_which_has_not_dispatched_yet(link, negation):
    await emit(link, ASR + "completed", text="请放大当前窗口。")
    await emit(link, "response.created")
    await emit(link, "response.output_text.done", text="我马上来。")
    await emit(link, "response.done")
    await emit(link, ASR + "completed", "no", text=negation)
    await settle(link)
    assert link.questions["a"].blocked
    link.r.start.assert_not_called()


@pytest.mark.parametrize("fresh", [False, True])
async def test_affirmation_needs_a_live_clarification(link, fresh):
    link.r.question = ("任务", "确认？", time.perf_counter() - (1 if fresh else 130))
    await emit(link, ASR + "completed", text="对。")
    await emit(link, "response.created")
    await emit(link, "response.output_text.done", text="好的。")
    await emit(link, "response.done")
    await settle(link)
    assert link.r.start.call_count == int(fresh)


async def test_orphan_fragment_cannot_replace_another_generation(link):
    await emit(link, ASR + "completed", text="先修改作品名称。")
    await emit(link, "response.created")
    await emit(link, FC, items=[call("observe")])
    await settle(link)
    link.invalidate()
    link.r.start(None, text="键盘新任务")
    await emit(link, ASR + "completed", "b", text="最新模型的作品，将")
    await emit(link, "response.created", "b")
    await emit(link, FC, "b", items=[call("write_text")])
    await emit(link, "response.done", "b")
    await settle(link)
    assert link.r.start.call_count == 2
    assert not hasattr(link.r.turn, "speech_additions")
    link.r.stop.assert_not_called()


async def test_correction_with_connector_still_fences_unrelated_old_goal(link):
    await emit(link, ASR + "completed", text="请把当前窗口放大。")
    await emit(link, "response.created")
    await emit(link, FC, items=[call("window_state")])
    await settle(link)
    old = link.r.turn
    await emit(link, ASR + "completed", "b", text="然后别再做这个了，请打开我的计划。")
    assert link.r.stop.call_count == 1
    await emit(link, "response.created", "b")
    await emit(link, FC, "b", items=[call("observe")])
    await settle(link)
    assert link.r.start.call_count == 2
    assert not hasattr(old, "speech_additions") and not hasattr(link.r.turn, "speech_additions")


@pytest.mark.parametrize("negative", ["不行", "嗯，停一下", "不要继续了"])
async def test_rejection_clears_previous_confirmation_before_bare_yes(link, negative):
    link.r.question = ("先前任务", "继续吗？", time.perf_counter())
    await emit(link, ASR + "completed", text=negative)
    assert link.r.question is None
    await emit(link, ASR + "completed", "b", text="对。")
    await emit(link, "response.created", "b")
    await emit(link, FC, "b", items=[call("write_text")])
    await settle(link)
    link.r.start.assert_not_called()


async def test_contact_check_without_punctuation_still_allows_a_separate_request(link):
    assert claim_guard.information_only("能听到我的声音吗这里少了一段")
    assert not claim_guard.information_only("能听到我的声音吗现在请打开第二个")
    assert claim_guard.continuation_piece("昨天上传的附件", "接下来请打开最近的附件")
    assert not claim_guard.continuation_piece("请删除昨天上传的附件", "接下来请打开最近的附件")
    assert not claim_guard.continuation_piece("昨天上传的图片", "接下来请打开最近的附件")


async def test_new_task_after_last_result_is_not_appended_to_a_completed_goal(link):
    await emit(link, ASR + "completed", text="请先找到报告。")
    await emit(link, "response.created")
    await emit(link, FC, items=[call("observe")])
    await settle(link)
    old = link.r.turn
    old.result = {"mode": "desktop", "summary": "已找到"}
    second = "然后请打开第二个附件。"
    await emit(link, ASR + "completed", "b", text=second)
    await emit(link, "response.created", "b")
    await emit(link, FC, "b", items=[call("focus_window")])
    await settle(link)
    assert link.r.start.call_count == 2 and link.r.turn.transcript == second
    assert not hasattr(old, "speech_additions")


async def test_addition_during_apply_hands_receipts_to_planner_without_executing_old_queue(link):
    await emit(link, ASR + "completed", text="先放大当前窗口。")
    await emit(link, "response.created")
    await emit(link, FC, items=[call("window_state")])
    await emit(link, FC, items=[call("old-next")])
    await settle(link)
    plan = link.r.start.call_args.args[1]
    turn = link.r.turn
    turn.trail, turn.result, turn.check = [], None, Mock()
    next_step = "接下来帮我整理里面的记录。"
    calls = []

    async def applying(batch):
        calls.append(batch[0].name)
        await emit(link, ASR + "completed", "next", text=next_step)
        assert turn.speech_revision == 1
        return {"ok": True, "observation": "verified"}

    turn.apply = applying
    link.output = AsyncMock()
    plan.recover = AsyncMock()
    await asyncio.wait_for(plan.run(turn, None), 0.3)
    assert calls == ["window_state"] and turn.speech_additions == (next_step,)
    assert link.output.await_args.args[1]["observation"] == "verified"
    plan.recover.assert_awaited_once_with(turn)
    link.r.start.assert_called_once()


@pytest.mark.parametrize("blocked_wire", [True, False])
async def test_replan_returns_receipt_then_exclusively_recovers_with_original_turn(link, blocked_wire):
    await emit(link, ASR + "completed", text="帮我把这个还原。")
    await emit(link, "response.created")
    first = [call("one"), call("two")]
    await emit(link, FC, items=first)
    await emit(link, FC, items=[call("old")])
    await settle(link)
    plan = link.r.start.call_args.args[1]
    assert not plan.initial_tool
    reply = {"ok": False, "replan": True, "retry_same_action": False}
    turn = NS(result=None, trail=[], check=Mock(), apply=AsyncMock(return_value=reply))
    sequence = []

    async def receipt(items, result):
        sequence.append(("receipt", items, result))
        await emit(link, FC, items=[call("stale")])
        if blocked_wire:
            await asyncio.Event().wait()

    async def recovery(current):
        sequence.append(("recover", current))
        current.result = {"mode": "clarify"}

    link.output = receipt
    plan.recover = recovery
    await asyncio.wait_for(plan.run(turn, None), 0.75)
    assert sequence == [("receipt", first, reply), ("recover", turn)]
    assert turn.apply.await_count == 1 and plan.q.calls.empty()
    assert plan.q.replanning and link.last_result is turn.result
