"""Offline event replays. Only the original request, never the assistant's text, can be routed."""

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from galfdesk import claim_guard
from galfdesk.live import Duplex, SpokenPlan

ASR = "conversation.item.input_audio_transcription."
REQUEST = "我要求你在原来的项目中完成，不要另外新建一份。"
PROMISE = "明白，我就在当前页面按照顺序给你调整，不另开副本。"


@pytest.fixture
def voice():
    runtime = SimpleNamespace(
        armed=True,
        model_led=True,
        enhance=True,
        busy=False,
        memory=SimpleNamespace(remember=Mock(), task=Mock(return_value=None)),
        start=Mock(),
        direct=Mock(return_value=None),
        check_progress=Mock(return_value=False),
    )
    link = Duplex(runtime, "", Mock())
    link.running = True
    return link


async def emit(voice, kind, key="one", **fields):
    await voice.event(
        {"type": kind, ("item_id" if kind.startswith(ASR) else "question_id"): key, **fields}
    )


async def finish(voice):
    await asyncio.wait_for(asyncio.gather(*list(voice.pending)), 1.5)
    assert not any(c.args[0] == "answer" for c in voice.notify.call_args_list)
    voice.r.memory.remember.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [False, True])
async def test_constraints_and_future_promise_go_to_planner_once(voice, late):
    await emit(voice, ASR + "started")
    if not late:
        await emit(voice, ASR + "completed", text=REQUEST)
    await emit(voice, "response.created")
    voice.player.audible = True
    await emit(voice, "response.output_audio.delta", delta="AAE=")
    for _ in range(2):
        await emit(voice, "response.output_text.done", text=PROMISE)
    await emit(voice, "response.done")
    if late:
        await emit(voice, ASR + "completed", text=REQUEST)
    await finish(voice)
    voice.r.start.assert_called_once_with(None, text=REQUEST)
    assert not voice.player.buffer


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["speech", "keyboard", "tool"])
async def test_preamble_never_supersedes_real_calls_or_new_requests(voice, kind):
    await emit(voice, ASR + "completed", text="请把文档标题改为年度总结")
    await emit(voice, "response.created")
    await emit(voice, "response.output_text.done", text="收到，我马上开始。")
    await asyncio.sleep(0.22)
    voice.r.start.assert_not_called()
    if kind == "tool":
        await emit(
            voice,
            "response.function_call_arguments.done",
            items=[dict(name="observe", arguments="{}", call_id="c")],
        )
    elif kind == "speech":
        await emit(voice, ASR + "started", key="two")
    else:
        voice.invalidate()
    await emit(voice, "response.done")
    await finish(voice)
    if kind == "tool":
        voice.r.start.assert_called_once()
        assert isinstance(voice.r.start.call_args.args[1], SpokenPlan)
    else:
        voice.r.start.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["怎么操作这个页面？", "我只想听解释，别替我执行。", "你会做什么？"])
async def test_question_cannot_become_a_command_from_model_promise(voice, text):
    await emit(voice, ASR + "completed", text=text)
    await emit(voice, "response.created")
    await emit(voice, "response.output_text.done", text=PROMISE)
    await emit(voice, "response.done")
    await finish(voice)
    voice.r.start.assert_not_called()


def test_generic_language_handles_promises_and_operational_requests():
    assert claim_guard.promises_action(PROMISE)
    assert claim_guard.promises_action("我正在为你调整。")
    assert claim_guard.needs_action_review("你能帮我打开报表吗？", "好的。")
    assert claim_guard.needs_action_review(REQUEST, "收到。")
    assert not claim_guard.needs_action_review("我要求你解释一下标题的含义。", "我来给你解释一下。")
    assert not claim_guard.needs_action_review("怎样清理缓存？", "你可以先查看可用空间。")
    assert not claim_guard.needs_action_review("你做完了吗？", "目前还没有完成。")
    assert claim_guard.information_only("你打开那个报表了吗？")
    assert claim_guard.information_only("你好！")


@pytest.mark.parametrize(
    "request_text",
    [
        "可是我让你画一个笑脸啊。",
        "你把你给它复原。",
        "我让你继续画呀，所以你重新画呀。",
        "呃，可是 我 本来 让 你 整理一份提纲啊。",
        "所以，请你把上面缺的两列补齐。不要另存副本。",
        "等一下，不要修改标题了，只选中模块三。",
    ],
)
def test_spoken_corrections_keep_the_original_request(request_text):
    assert claim_guard.explicit_operation(request_text)
    assert not claim_guard.information_only(request_text)
    assert claim_guard.needs_action_review(request_text, "收到。")


@pytest.mark.parametrize(
    "text",
    [
        "可是我让你解释一下这个概念啊。",
        "你把这个问题怎么理解的？",
        "我可没让你继续操作。",
        "你把它复原了吗？",
        "我让你不要改动原件。",
        "请你把这个短语翻译成汉语。",
    ],
)
def test_explanations_prohibitions_and_questions_do_not_authorize_work(text):
    assert claim_guard.information_only(text)
    assert not claim_guard.explicit_operation(text)


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [True, False])
async def test_multisegment_promise_survives_polite_tail_and_preserves_user_words(voice, late):
    user = "可是我让你延续之前的效果啊。"
    promise = "刚才只完成了一部分。我现在在原来的位置继续把缺少的项目补齐。"
    assert claim_guard.promises_action(promise)
    await emit(voice, ASR + "started")
    if not late:
        await emit(voice, ASR + "completed", text=user)
    await emit(voice, "response.created")
    for part in (promise, "请稍等。"):
        await emit(voice, "response.output_text.done", text=part)
    await emit(voice, "response.done")
    if late:
        await emit(voice, ASR + "completed", text=user)
    await finish(voice)
    assert voice.questions["one"].response == promise + "请稍等。"
    voice.r.start.assert_called_once_with(None, text=user)
