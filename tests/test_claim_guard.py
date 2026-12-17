"""Synthetic model and ASR events only. Never open an application, model or audio device."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import claim_guard
from galfdesk.live import Duplex
from galfdesk.task_memory import TaskMemory

ASR = "conversation.item.input_audio_transcription."
FOLLOWUP = "看她新上传的作品。"
CLAIM = "已经打开她的主页，最近发布的是《样本》。"


@pytest.fixture
def channel():
    memory = TaskMemory()
    memory.remember(
        "查找作者发布的作品", "没有找到可核实的内容", "failed", category="web_task", uncertain=True
    )
    runtime = SimpleNamespace(
        armed=True,
        enhance=True,
        busy=False,
        question=None,
        turn=None,
        start=Mock(),
        direct=Mock(return_value=None),
        memory=memory,
    )
    live = Duplex(runtime, "", Mock())
    live.running = True
    live.wire = SimpleNamespace(send=AsyncMock())
    return live


async def emit(link, kind, key="q", **data):
    await link.event(
        {"type": kind, ("item_id" if kind.startswith(ASR) else "question_id"): key, **data}
    )


async def settle(link):
    if link.pending:
        await asyncio.wait_for(asyncio.gather(*list(link.pending)), timeout=1.5)


def no_claim(link):
    assert all(CLAIM not in str(c) for c in link.notify.call_args_list)
    assert all(CLAIM not in row["result"] for row in link.r.memory.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [True, False])
async def test_pure_text_without_receipt_reroutes_once(channel, late):
    await emit(channel, ASR + "started")
    await emit(channel, "response.created")
    if not late:
        await emit(channel, ASR + "completed", text=FOLLOWUP)
    await emit(channel, "response.output_text.done", text=CLAIM)
    await emit(channel, "response.output_text.done", text=CLAIM)
    await emit(channel, "response.done")
    if late:
        await emit(channel, ASR + "completed", text=FOLLOWUP)
    await settle(channel)
    channel.r.start.assert_called_once_with(None, text=FOLLOWUP)
    assert len(channel.r.memory.records) == 1
    no_claim(channel)


@pytest.mark.asyncio
async def test_no_execution_without_valid_route(channel):
    channel.r.enhance = False
    await emit(channel, ASR + "completed", text="请打开报告并点开第二项")
    await emit(channel, "response.created")
    await emit(channel, "response.output_text.done", text=CLAIM)
    await settle(channel)
    channel.r.start.assert_not_called()
    assert any(c.args[0] == "error" for c in channel.notify.call_args_list)
    no_claim(channel)


@pytest.mark.asyncio
@pytest.mark.parametrize("new", ["keyboard", "speech", "tool"])
async def test_newer_input_or_real_call_wins_without_replay(channel, new):
    await emit(channel, ASR + "completed", text=FOLLOWUP)
    await emit(channel, "response.created")
    await emit(channel, "response.output_text.done", text=CLAIM)
    if new == "keyboard":
        channel.invalidate()
    elif new == "speech":
        await emit(channel, ASR + "started", key="q2")
    else:
        await emit(
            channel,
            "response.function_call_arguments.done",
            items=[{"call_id": "x", "name": "observe", "arguments": "{}"}],
        )
    await settle(channel)
    if new == "tool":
        channel.r.start.assert_called_once()
        assert channel.r.start.call_args.args[1].q.key == "q"
    else:
        channel.r.start.assert_not_called()
    no_claim(channel)


@pytest.mark.asyncio
async def test_claim_cannot_authorize_its_own_action_or_speech(channel):
    channel.player.audible = True
    await emit(channel, ASR + "completed", text="你好")
    await emit(channel, "response.created")
    await emit(channel, "response.output_audio.delta", delta="AAE=")
    await emit(channel, "response.output_text.done", text=CLAIM)
    assert not channel.player.buffer
    channel.r.start.assert_not_called()
    no_claim(channel)


@pytest.mark.asyncio
async def test_knowledge_chat_and_verified_progress(channel):
    await emit(channel, ASR + "completed", text="给我讲讲光合作用的原理。")
    await emit(channel, "response.created")
    await emit(channel, "response.output_text.done", text="它能将光能转化为化学能。")
    channel.notify.assert_called_with("answer", "它能将光能转化为化学能。")
    channel.r.memory.remember("核对标题", "核验到标题为‘实验方案’。", "desktop")
    await emit(channel, ASR + "completed", key="b", text="刚才完成了吗？")
    await emit(channel, "response.created", key="b")
    await emit(channel, "response.output_text.done", key="b", text=CLAIM)
    channel.notify.assert_called_with("aside", "核验到标题为‘实验方案’。")
    channel.r.start.assert_not_called()
    no_claim(channel)


def test_action_language_is_distinct_from_explanation(channel):
    assert claim_guard.requires_execution(channel.r, "你倒是继续做啊！")
    assert not claim_guard.requires_execution(channel.r, "怎么打开这个文件？")
    assert not claim_guard.requires_execution(channel.r, "别打开任何东西。")
    assert claim_guard.claims_completion("已为你切换到目标窗口")
    assert claim_guard.claims_completion("我刚刚保存了结果")
    assert not claim_guard.claims_completion("如果已经打开文件，请先核对文件名。")
    assert not claim_guard.claims_completion("还没有找到可以核实的结果。")


@pytest.mark.asyncio
async def test_model_led_verifies_unexpected_claim_once_but_not_chat(channel):
    channel.r.model_led = True
    channel.r.enhance = False
    await emit(channel, ASR + "completed", text="你好")
    await emit(channel, "response.created")
    await emit(channel, "response.output_text.done", text="你好。")
    await emit(channel, "response.done")
    assert not channel.pending
    channel.r.start.assert_not_called()
    await emit(channel, "response.created", key="b")
    await emit(channel, "response.output_text.done", key="b", text=CLAIM)
    await emit(channel, ASR + "completed", key="b", text="你确定吗？")
    await emit(channel, "response.done", key="b")
    await settle(channel)
    channel.r.start.assert_called_once_with(None, text="你确定吗？")
    no_claim(channel)
