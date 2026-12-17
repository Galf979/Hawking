"""Short decision/observation checks. No private windows, input, audio or network."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import cv2
import numpy as np
import pytest

from galfdesk import planner
from galfdesk import session_reasoning as session
from galfdesk.live import Duplex
from galfdesk.virtual import VirtualRuntime


@pytest.mark.asyncio
async def test_interactive_model_chooses_without_keyword_routes(monkeypatch):
    rt = VirtualRuntime(Mock(), None, Mock(), allowed={}, share=False, model_led=True)
    rt.armed = True
    rt.memory.remember("找一篇研究报告", "未核实作者", "failed", uncertain=True)
    rt.memory.remember("你还在吗", "还在。", "answer")
    request = "那就按修改日期，给我最新那一份"
    rt.leave_panel = AsyncMock()
    seen = []

    async def decide(prompt, context, jpeg, **kwargs):
        seen.append(context)
        return {
            "objective": "按最后修改时间选择报告",
            "name": "answer",
            "arguments": {"text": "当前窗口没有显示日期。"},
        }

    monkeypatch.setattr(planner, "request_json", decide)
    try:
        for command in ("放大浏览器", "帮我画图", "打开计算器", "去网站搜索一个作者", request):
            assert rt.direct(command) is None
        await rt.start(None, text=request)
        assert rt.last and rt.last["mode"] == "answer"
        assert len(seen) == 1
        assert seen[0]["goal"] == request and seen[0]["recent"][0]["unverified"]
        assert "earlier_reply_only" in seen[0]["recent"][1]
        assert "click_control" in seen[0]["tools"]
    finally:
        await rt.shutdown()


@pytest.mark.asyncio
async def test_stale_point_rejected_before_dispatch():
    def encode(im):
        return cv2.imencode(".jpg", im)[1].tobytes()

    old = np.zeros((260, 510, 3), np.uint8)
    current = old.copy()
    current[99:155, 220:291] = 245
    window = NS(
        pid=11, hwnd=9, rect=(0, 0, 510, 260), get=AsyncMock(return_value=NS(jpeg=encode(current)))
    )
    turn = NS(
        target={"pid": 11, "hwnd": 9},
        runtime=NS(screen=NS(window=window)),
        rectangle=window.rect,
        check=Mock(),
    )
    assert await session.outdated(turn, "click_point", {"x": 500, "y": 500}, encode(old))
    assert not await session.outdated(turn, "click_point", {"x": 130, "y": 200}, encode(old))
    assert not await session.outdated(turn, "click_control", {"id": 3}, None)


@pytest.mark.asyncio
async def test_text_before_tool_does_not_steal_result():
    rt = NS(
        armed=True,
        question=None,
        direct=Mock(return_value=None),
        model_led=True,
        busy=False,
        turn=None,
        start=Mock(return_value=None),
    )
    events = []
    link = Duplex(rt, "", lambda k, m: events.append(k))
    link.running = True
    await link.event(
        {
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "a",
            "text": "给我找相关文件",
        }
    )
    await link.event({"type": "response.created", "question_id": "a"})
    await link.event({"type": "response.output_text.done", "question_id": "a", "text": "我来看看。"})
    assert "answer" not in events
    await link.event(
        {
            "type": "response.function_call_arguments.done",
            "question_id": "a",
            "items": [{"call_id": "tool1", "name": "observe", "arguments": "{}"}],
        }
    )
    await asyncio.gather(*list(link.pending))
    rt.start.assert_called_once()
    assert "answer" not in events
