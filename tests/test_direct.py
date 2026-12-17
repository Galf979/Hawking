"""Galf Desk local dispatch and visible outcomes. No user input or API is required."""

import asyncio
import time

import pytest

from galfdesk.fast import match_command
from galfdesk.island import spring
from galfdesk.live import Duplex, meaningful
from galfdesk.virtual import VirtualRuntime, VirtualTurn
from galfdesk.vision import Advisor, Hint


@pytest.mark.parametrize(
    "text,op,value,new",
    [
        ("打开微信", "app", "微信", False),
        ("打开我的微信。", "app", "微信", False),
        ("不是，你帮我打开微信啊。", "app", "微信", False),
        ("打开浏览器", "browser", "浏览器", False),
        ("你重新打开一个浏览器，不要打开我这个。", "browser", "浏览器", True),
        ("你先打开一个。", "browser", "浏览器", True),
        ("打开浏览器搜索火山引擎 FORCE 大会", "search", "火山引擎 FORCE 大会", False),
        ("帮我打开计算器", "app", "计算器", False),
        ("打开浏览器，帮我搜一下会议日程", "search", "会议日程", False),
    ],
)
def test_short_intent(text, op, value, new):
    result = match_command(text, True)
    assert result and (result.operation, result.argument, result.fresh) == (op, value, new)


@pytest.mark.parametrize(
    "text",
    [
        "你打开浏览器了吗？",
        "别打开微信",
        "不要打开浏览器",
        "打开微信发个消息",
        "打开微信，然后关闭",
        "微信怎么打开",
        "帮我搜索大会并点开官网",
        "打开浏览器然后查看我的配置",
        "不要发给他",
        "执行这段代码",
        "重新",
        "打开浏览器了吗",
        "你先打开一个。",
    ],
)
def test_do_not_guess(text):
    assert match_command(text, False) is None


@pytest.mark.parametrize("fragment", ["重新", "打开", "再", "帮我", "嗯", "好吧"[:-1]])
def test_fragments_do_not_preempt(fragment):
    assert not meaningful(fragment)


@pytest.fixture
def launches(monkeypatch):
    calls = []

    async def open_native(io, **opts):
        calls.append(opts)
        return {"hwnd": 173, "pid": 23, "exe": "chrome.exe", "title": "新标签页 - Google Chrome"}

    async def bind(rt, turn, win):
        rt.screen.window.rect = (0, 0, 1280, 800)

    monkeypatch.setattr("galfdesk.virtual.open_browser", open_native)
    monkeypatch.setattr(VirtualRuntime, "focus", bind)
    return calls


@pytest.mark.asyncio
async def test_duplicate_mic_receipts_cannot_repeat_open(launches):
    events = []
    rt = VirtualRuntime(lambda k, t: events.append((k, t)), None, lambda: None)
    rt.armed = True
    link = Duplex(rt, "", lambda *_: None)
    link.running = True
    try:
        for n in ["a", "b"]:
            await link.event(
                {
                    "type": "conversation.item.input_audio_transcription.completed",
                    "item_id": n,
                    "text": "打开浏览器。",
                }
            )
            await asyncio.gather(*list(link.pending))
        assert len(launches) == 1
        assert rt.last["local"] and any("Chrome" in v for k, v in events if k == "done")
        assert any(t == "duplicate_utterance" for _, t in link.trace)
    finally:
        await rt.shutdown()


@pytest.mark.asyncio
async def test_auto_does_not_call_confirmation_even_for_required():
    def should_never_run(*args):
        pytest.fail("step approval")

    rt = VirtualRuntime(lambda *_: None, should_never_run, lambda: None, allowed={})
    try:
        await VirtualTurn(rt, rt.generation).confirm("user-requested action", required=True)
    finally:
        await rt.shutdown()


@pytest.mark.asyncio
async def test_on_device_acknowledgement_merges_with_remote_call(launches):
    rt = VirtualRuntime(lambda *_: None, None, lambda: None)
    rt.armed = True
    link = Duplex(rt, "", lambda *_: None)
    link.running = True
    try:
        command = "再打开一个浏览器"
        intent = match_command(command, True)
        task = rt.start(None, text=command)
        await task
        now = time.perf_counter()
        link.ear.recent.append((now - 1, now, intent, task, rt.turn))
        await link.event(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": "u1",
                "text": command,
            }
        )
        await asyncio.gather(*list(link.pending))
        assert len(launches) == 1
        assert any(s == "matched_existing_launch" for _, s in link.trace)
    finally:
        await rt.shutdown()


@pytest.mark.asyncio
async def test_advisor_never_uses_stale_coordinates():
    a = Advisor()
    link = dict(id=1, name="指南", xy=(300, 220), role="hyperlink")
    a.hint = Hint("https://example.com", link, 200)
    assert a.read({"url": "https://example.com", "controls": [link]}) == link
    assert a.read({"url": "https://example.com", "controls": [dict(link, xy=(320, 260))]}) is None
    assert a.read({"url": "https://other.example", "controls": [link]}) is None


def test_spring_retargets_and_rests():
    p, v = 288.0, 0.0
    positions = []
    for _ in range(60):
        p, v = spring(p, v, 484, 1 / 60)
        positions.append(p)
    assert positions[0] < 365 and max(positions) <= 490
    assert positions[-1] == 484 and v == 0
    p, v = spring(p, v, 288, 1 / 60)
    assert 288 < p < 484 and v < 0
