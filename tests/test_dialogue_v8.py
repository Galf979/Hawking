"""All tests use synthetic local text; no audio devices, model or UI access."""

import time
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import conversation, live
from galfdesk.fast import match_command
from galfdesk.feedback_voice import ReplyVoice
from galfdesk.local_voice import LocalVoice
from galfdesk.virtual import VirtualRuntime


@pytest.mark.parametrize(
    "sentence",
    [
        "在 Excel 用单元格填色画一棵素色圣诞树，不要生成任何形状",
        "在 Excel 用矢量图形画一只粉色的鸭子，不要背景",
        "帮我在 Excel 里画一棵圣诞树，只要五行像素",
    ],
)
def test_raw_art_instructions_not_truncated(sentence):
    plan = match_command(sentence)
    assert plan.operation == "excel_art" and plan.argument == sentence


def test_echo_does_not_disable_stop():
    v = ReplyVoice()
    try:
        v._utterance = "已打开影视飓风的视频，去了一趟杭州。"
        v._until = time.monotonic() + 1
        assert v.echoes("已打开影视剧风的视频去了一趟杭州")
        assert v.echoes("已打开", partial=True)
        assert not v.echoes("停止")
        assert not v.echoes("把窗口移到前面")
        v._until = time.monotonic() - 2
        assert not v.echoes("已打开", partial=True)
    finally:
        v.close()


@pytest.mark.asyncio
async def test_no_double_execution_on_hearing_assistant():
    rt = VirtualRuntime(Mock(), None, Mock(), allowed={})
    rt.armed = True
    rt.start = Mock()
    rt.reply_voice = ReplyVoice()
    rt.reply_voice._utterance = "打开浏览器"
    rt.reply_voice._until = time.monotonic() + 1.5
    try:
        local = LocalVoice(rt, Mock(), Mock())
        local.running = True
        local.dispatch("打开浏览器", 0.95)
        channel = live.Duplex(rt, "", Mock())
        channel.running = True
        await channel.event(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": "feedback",
                "text": "打开浏览器",
            }
        )
        rt.start.assert_not_called()
        assert channel.questions["feedback"].blocked
        before = rt.generation
        local.dispatch("停止", 0.99)
        assert rt.generation > before
    finally:
        rt.reply_voice.close()
        await rt.shutdown()


@pytest.mark.asyncio
async def test_scoped_recent_followup(monkeypatch):
    rt = VirtualRuntime(Mock(), None, Mock(), allowed={})
    rt.armed = True
    try:
        rt.last_art_request = (time.monotonic(), "在 Excel 画一棵树")
        plan = rt.direct("这次改成红色格子")
        assert plan.operation == "excel_art"
        assert "一棵树" in plan.argument and "红色格子" in plan.argument
        rt.last_art_request = (time.monotonic() - 200, "在 Excel 画一棵树")
        assert not rt.direct("这次改成红色格子")
        rt.last_exchange = (time.monotonic(), "切换窗口", "浏览器已切到前台")
        assert not conversation.previous(rt, "你好")
        assert conversation.previous(rt, "刚才做了什么")["result"] == "浏览器已切到前台"
        answer = AsyncMock(return_value={"answer": "我刚把浏览器调到前台了。"})
        monkeypatch.setattr("galfdesk.planner.request_json", answer)
        rt.leave_panel = AsyncMock(side_effect=AssertionError)
        await rt.start(None, text="刚才做了什么？")
        assert rt.last["mode"] == "answer"
        assert answer.await_args.args[1]["previous"]["request"] == "切换窗口"
        rt.leave_panel.assert_not_called()
    finally:
        await rt.shutdown()
