"""Small local replay: no browser, microphone, network or user history."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import conversation, diagnostics, planner
from galfdesk.live import Duplex, Question
from galfdesk.local_voice import LocalVoice
from galfdesk.runtime import ProtocolFailure
from galfdesk.task_memory import TaskMemory
from galfdesk.virtual import VirtualRuntime
from galfdesk.web_task import _constraints


def runtime():
    r = VirtualRuntime(Mock(), None, Mock(), allowed={})
    r.armed = True
    return r


def test_private_persistence(tmp_path):
    file = tmp_path / "test.dpapi"
    mem = TaskMemory(file)
    mem.remember("找到虚构作者的第一条作品", "已打开作品", "desktop", category="web_task")
    mem.remember("我的验证码是 112233", "收到", "answer")
    mem.remember("输入银行卡密码", "完成", "desktop")
    mem.remember("继续", "还没有找到", "failed", steps=["observe"])
    assert "虚构作者".encode() not in file.read_bytes()
    reloaded = TaskMemory(file)
    assert len(reloaded.recent()) == 2
    assert reloaded.task()["state"] == "failed"
    reloaded.clear()
    assert not TaskMemory(file).recent()


@pytest.mark.asyncio
async def test_spoken_second_after_web_and_intervening_chat():
    r = runtime()
    try:
        r.memory.remember(
            "在B站搜索虚构作者，进入他的第一个视频", "第一条已打开", "desktop", category="web_task"
        )
        link = Duplex(r, "", Mock())
        q = Question("q", transcript="你在吗", response="在的。")
        link._answer(q)
        assert len(r.memory.records) == 2
        r.start = Mock()
        voice = LocalVoice(r, Mock(), Mock())
        voice.running = True
        voice.dispatch("第二个", 0.9)
        request = r.start.call_args.args[1].intent
        assert request.operation == "web_task"
        assert "虚构作者" in request.argument and _constraints({}, request.argument)[-1] == 2
        assert not conversation.previous(r, "你好")
    finally:
        await r.shutdown()


@pytest.mark.asyncio
async def test_error_reaches_planner_without_second_intent_request(tmp_path, monkeypatch):
    r = runtime()
    r.recorder = diagnostics.Recorder(tmp_path)
    requests = []

    class Failed:
        quick = True

        async def run(self, t, audio):
            t.trail = [("open_app", True), ("click_control", False)]
            raise ProtocolFailure("控件未定位，尚未点击")

    async def decide(prompt, payload, *args, **kwargs):
        requests.append(payload)
        diagnostics.record_model(23)
        return {"name": "clarify", "arguments": {"question": "指哪个按钮？"}}

    monkeypatch.setattr(planner, "request_json", decide)
    r.leave_panel = AsyncMock()
    try:
        await r.start(None, Failed(), text="打开测试应用并点击蓝色按钮")
        assert r.memory.task()["uncertain"]
        await r.start(None, text="继续")
        assert len(requests) == 1
        prior = requests[0]["previous_exchange"]
        assert prior["state"] == "failed" and "蓝色" in prior["request"]
        assert prior["recent"][-1]["steps"] == ["open_app"]
        logs = r.recorder.path.read_text(encoding="utf8")
        assert "蓝色" not in logs and "未定位" not in logs
        assert json.loads(logs.splitlines()[-1])["model_ms"] == [23]
    finally:
        await r.shutdown()


@pytest.mark.asyncio
async def test_steering_keeps_unfinished_goal_but_stops_old_action():
    r = runtime()
    started = asyncio.Event()

    class Slow:
        quick = True

        async def run(self, t, audio):
            t.trail.append(("web_search", True))
            started.set()
            await asyncio.Event().wait()

    try:
        old = r.start(None, Slow(), text="查一下本周的展览")
        await started.wait()
        r.stop(False)
        await asyncio.gather(old, return_exceptions=True)
        assert old.cancelled()
        assert r.memory.task()["state"] == "interrupted"
        assert conversation.previous(r, "再试一下")["request"] == "查一下本周的展览"
    finally:
        await r.shutdown()


@pytest.mark.asyncio
async def test_art_feedback_not_overwritten_by_smalltalk():
    r = runtime()
    try:
        r.memory.remember("Excel 画一个红苹果", "画好了", "desktop", category="excel_art")
        r.memory.remember("你好", "你好", "answer")
        task = r.direct("换成绿色")
        assert task.operation == "excel_art" and "苹果" in task.argument and "绿色" in task.argument
    finally:
        await r.shutdown()
