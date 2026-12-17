"""Galf Desk 0.6. Exercise real protocol event shapes without transmitting user data."""

import asyncio
import time
from unittest.mock import Mock

import pytest
from PySide6.QtWidgets import QApplication

from galfdesk import planner
from galfdesk.art import from_recipe
from galfdesk.fast import match_command
from galfdesk.island import Island
from galfdesk.live import Duplex
from galfdesk.panel import Panel
from galfdesk.runtime import Call
from galfdesk.virtual import VirtualRuntime, VirtualTurn

ASR = "conversation.item.input_audio_transcription."


@pytest.mark.asyncio
async def test_replayed_live_cumulative_transcript_matches_voice_without_prefix_duplication():
    shown = []
    rt = VirtualRuntime(lambda *a: None, None, lambda: None, allowed={})
    channel = Duplex(rt, "", lambda kind, text: shown.append((kind, text)))
    series = [
        "帮我",
        "帮我在",
        "帮我在 Excel",
        "帮我在 Excel 里",
        "帮我在 Excel 里画一棵圣诞树",
        "帮我在 Excel 里画一颗圣诞树。",
    ]
    try:
        for part in series:
            await channel.event(dict(type=ASR + "delta", item_id="X", delta=part))
        assert shown == [("partial", text) for text in series]
        assert not rt.busy
    finally:
        await rt.shutdown()


@pytest.mark.asyncio
async def test_live_no_tool_fallback_does_not_consider_words_success(monkeypatch):
    events = []
    rt = VirtualRuntime(lambda k, v: events.append((k, v)), None, lambda: None, allowed={})
    rt.armed = True
    link = Duplex(rt, "", rt.notify)
    link.running = True

    async def answer(*args, **kwargs):
        return {"name": "clarify", "arguments": {"question": "请指定哪个工作表？"}}

    monkeypatch.setattr(planner, "request_json", answer)
    try:
        await link.event({"type": ASR + "completed", "item_id": "A", "text": "请帮我修改那个工作表"})
        await link.event({"type": "response.created", "question_id": "A"})
        await link.event({"type": "response.output_text.done", "text": "我做完了"})
        await link.event({"type": "response.done"})
        await asyncio.gather(*list(link.pending))
        assert rt.task
        await rt.task
        assert rt.last["mode"] == "clarify" and not any(e[1] == "我做完了" for e in events)
        assert rt.question and rt.question[0] == "请帮我修改那个工作表"
    finally:
        await rt.shutdown()


@pytest.mark.asyncio
async def test_verbatim_ambiguous_case_then_short_answer():
    rt = VirtualRuntime(lambda *a: None, None, lambda: None, allowed={})
    rt.armed = True
    try:
        await rt.start(None, text="呃，赶紧给下给我发一个生产树。")
        assert rt.last["mode"] == "clarify"
        assert rt.direct("第一种").operation == "excel_art"
        assert not rt.direct("不是第一种")
        rt.question = ("旧任务", "圣诞树", time.perf_counter() - 120)
        assert not rt.direct("第一种")
    finally:
        await rt.shutdown()


@pytest.mark.parametrize(
    "s",
    [
        "帮我在 Excel 里面画一颗圣诞树。",
        "在 Excel 里画一棵圣诞树",
        "用excel画个圣诞树",
        "在表格里画一个圣诞树",
    ],
)
def test_explicit_excel_goal(s):
    assert match_command(s).operation == "excel_art"


@pytest.mark.parametrize(
    "s",
    [
        "不要在Excel里画一个圣诞树",
        "在 Excel 画生产流程树状图",
        "什么是生产树状图",
        "转发一个圣诞树给小李",
    ],
)
def test_no_unrequested_excel_file(s):
    assert not match_command(s)


@pytest.mark.asyncio
async def test_false_finish_blocked_until_real_action():
    rt = VirtualRuntime(lambda *a: None, None, lambda: None, allowed={})
    rt.armed = True
    try:
        t = VirtualTurn(rt, 0, text="打开我的微信")
        await t.prepare()
        status = await t.apply([Call("a", "finish", '{"summary":"已打开"}')])
        assert not status["ok"] and t.result is None
    finally:
        await rt.shutdown()


@pytest.mark.asyncio
async def test_island_visible_while_a_different_task_runs(monkeypatch):
    monkeypatch.setattr(
        "galfdesk.island._speaker_backend",
        lambda: Mock(enabled=lambda: False, registered=lambda: False),
    )
    voice = Mock(speaking=False, error="")
    monkeypatch.setattr("galfdesk.island.ReplyVoice", lambda: voice)
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    panel = Panel()
    b = Island(panel)
    try:
        b.on_notice("partial", "我想打开")
        b.on_notice("partial", "我想打开计算器")
        assert b.mode == "reply" and b.answer.toPlainText() == "我想打开计算器"
        b.on_notice("caption", "我想打开计算器。")
        b.on_notice("progress", "正在打开计算器")
        assert b.message == "正在执行" and not b.task_status.text()
        assert b.answer.toPlainText() == "我想打开计算器。"
        assert "正在打开计算器" not in b.logs.toPlainText()
        voice.say.assert_not_called()
        assert "我想打开计算器。" in b.logs.toPlainText()
        b.on_notice("clarify", "请补充应用名称。")
        assert b.state == "clarify"
        voice.say.assert_called_once_with("请补充应用名称。", kind="clarify")
    finally:
        b.loop.stop()
        b.tracker.stop()
        b.hide()
        app.removeEventFilter(panel)
        panel.screen.close()


def test_vector_data_only():
    assert (
        len(from_recipe({"background": "#102332", "shapes": [["oval", "#ffffff", 0, 0, 120, 120]]}))
        == 2
    )
    with pytest.raises(ValueError):
        from_recipe({"background": "#102332", "shapes": [["eval", "#ffffff", "X"]]})
