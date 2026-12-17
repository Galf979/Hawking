"""Short integrated checks; no real window, microphone, key or network."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import accessibility, planner
from galfdesk.local_voice import LocalVoice
from galfdesk.virtual import VirtualRuntime


@pytest.mark.asyncio
async def test_spoken_progress_does_not_cancel_the_old_task():
    events = []
    r = VirtualRuntime(lambda k, t: events.append(k), None, Mock(), allowed={})
    r.armed = True
    started = asyncio.Event()
    finish = asyncio.Event()

    class Job:
        quick = True

        async def run(self, turn, audio):
            turn.trail.append(("web_search", True))
            started.set()
            await finish.wait()
            turn.result = {"mode": "desktop", "summary": "已完成原操作"}

    try:
        old = r.start(None, Job(), text="查找公开资料")
        await started.wait()
        old_gen = r.generation
        v = LocalVoice(r, r.notify, lambda _: None)
        v.running = True
        v.dispatch("你现在做到哪一步了？", 0.9)
        assert r.generation == old_gen and not old.done() and "aside" in events
        finish.set()
        await old
        assert r.last["summary"] == "已完成原操作" and events[-1] == "done"
    finally:
        await r.shutdown()


@pytest.mark.asyncio
async def test_context_to_art_keeps_original_constraints(monkeypatch):
    r = VirtualRuntime(Mock(), None, Mock(), allowed={})
    r.armed = True
    r.memory.remember("在 Excel 用绿色单元格画个三角形", "已生成", "desktop", category="excel_art")
    r.memory.remember("你叫什么", "Galf", "answer")
    lookup = AsyncMock(return_value={"mode": "amend", "goal": "把 Excel 中绿色三角形改为空心"})
    monkeypatch.setattr(planner, "request_json", lookup)
    draw = AsyncMock(return_value="已验证新图")
    monkeypatch.setattr("galfdesk.art.draw", draw)
    try:
        await r.start(None, text="之前那张图只要空心的，配色不变。")
        assert r.last and r.last["mode"] == "desktop", r.error
        assert "绿色单元格" in draw.await_args.args[1]
        assert "空心" in draw.await_args.args[1]
        assert r.memory.task()["type"] == "excel_art"
        lookup.assert_awaited_once()
    finally:
        await r.shutdown()


def test_legacy_provider_only_for_declared_default_action(monkeypatch):
    target = NS(CurrentName="展开项目", CurrentClassName="control")
    pattern = NS(CurrentDefaultAction="打开", DoDefaultAction=Mock())
    monkeypatch.setattr(accessibility, "_pattern", lambda *args: pattern)
    monkeypatch.setattr(accessibility, "_validate_node", Mock())
    lib = NS(UIA_LegacyIAccessiblePatternId=10018)
    check = Mock()
    assert accessibility._legacy_click(None, lib, target, target, "Button", 12, 13, check)
    check.assert_called_once()
    pattern.CurrentDefaultAction = "删除"
    assert not accessibility._legacy_click(None, lib, target, target, "Button", 12, 13, check)
    assert not accessibility._legacy_click(None, lib, target, target, "Edit", 12, 13, check)
    pattern.DoDefaultAction.assert_called_once()


@pytest.mark.asyncio
async def test_partial_correction_holds_click_and_real_stop_releases():
    r = VirtualRuntime(Mock(), None, Mock(), allowed={})
    r.armed = True
    waiting = asyncio.Event()
    sent = Mock()

    class Job:
        quick = True

        async def run(self, t, audio):
            r.voice_draft("等一下，先别动")
            waiting.set()
            await r.before_action(t)
            sent()

    try:
        job = r.start(None, Job(), text="测试动作")
        await waiting.wait()
        await asyncio.sleep(0.035)
        r.stop(False)
        await asyncio.gather(job, return_exceptions=True)
        sent.assert_not_called()
    finally:
        await r.shutdown()
