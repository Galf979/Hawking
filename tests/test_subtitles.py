"""Real-time Seed caption events. No network, microphone or system input."""

import time
from types import SimpleNamespace

import pytest

from galfdesk.live import Duplex
from galfdesk.player import State

pytestmark = pytest.mark.asyncio


@pytest.fixture
def stream():
    events = []
    runtime = SimpleNamespace(armed=True, busy=True, stop=lambda _: events.append(("stop", "")))
    live = Duplex(runtime, "", lambda k, t: events.append((k, t)))
    live.running = True
    return live, events


async def emit(live, stage, key="A", **fields):
    msg = {"type": "conversation.item.input_audio_transcription." + stage, **fields}
    if key is not None:
        msg["item_id"] = key
    await live.event(msg)


async def test_seed_rewrites_replace_instead_of_duplicating_prefixes(stream):
    live, events = stream
    await emit(live, "started")
    for text in ("帮我", "帮我搜搜", "帮我搜搜", "帮我搜索", "请搜索"):
        await emit(live, "delta", text=text)
    assert live.questions["A"].transcript == ""
    # Even a recently accepted local command must get a real final subtitle.
    live.ear.recent.append((0, time.perf_counter()))
    await emit(live, "completed", text="请搜索论文计划。")
    assert events == [
        ("speech", "正在听"),
        ("partial", "帮我"),
        ("partial", "帮我搜搜"),
        ("partial", "帮我搜索"),
        ("partial", "请搜索"),
        ("caption", "请搜索论文计划。"),
    ]


async def test_true_deltas_preserve_spaces_and_repeated_words(stream):
    live, events = stream
    await emit(live, "started")
    for event, token in [(1, "Go"), (2, " "), (3, "Go"), (3, "Go"), (4, " 搜索")]:
        await emit(live, "delta", None, event_id=str(event), delta=token)
    await emit(live, "delta", None, delta={"text": "Go Go 查询"})
    await emit(live, "completed", None, transcript="Go Go 查询")
    assert events[1:] == [
        ("partial", "Go"),
        ("partial", "Go Go"),
        ("partial", "Go Go 搜索"),
        ("partial", "Go Go 查询"),
        ("caption", "Go Go 查询"),
    ]


async def test_seed_rolling_whole_hypotheses_inside_delta_field(stream):
    live, events = stream
    texts = [
        "帮我",
        "帮我在",
        "帮我在 Excel",
        "帮我在 Excel 里面画一棵",
        "帮我在 Excel 里面画一颗圣诞树。",
    ]
    for n, t in enumerate(texts):
        await emit(live, "delta", delta=t, event_id=str(n))
    assert events == [("partial", v) for v in texts]


async def test_long_subtitles_are_not_truncated_at_transport_boundary(stream):
    live, events = stream
    text = "这是一段测试语音，" * 45
    await emit(live, "delta", text=text)
    await emit(live, "completed", text=text + "结束")
    assert events == [("partial", text), ("caption", text + "结束")]


async def test_older_and_duplicate_frames_never_replace_latest(stream):
    live, events = stream
    await emit(live, "started")
    await emit(live, "delta", text="老指令")
    await emit(live, "started", "B")
    await emit(live, "delta", "B", text="新指令")
    await emit(live, "delta", text="错误的旧字")
    await emit(live, "completed", text="暂停")
    await emit(live, "failed")
    assert events[-1] == ("partial", "新指令")
    await emit(live, "completed", "B", text="新指令。")
    await emit(live, "delta", "B", text="错")
    await emit(live, "completed", "B", text="停止")
    assert [e for e in events if e[0] not in ("partial", "speech")] == [("caption", "新指令。")]


@pytest.mark.parametrize("fragment", ["嗯，啊。", "……", "[noise]", "帮我", " ", None])
async def test_noise_drops_interim_stop_and_clears_caption_only(stream, fragment):
    live, events = stream
    live.player.state = State.SPEAKING
    live.player.buffer.extend(b"abc")
    await emit(live, "started")
    await emit(live, "delta", text="停")
    await emit(live, "completed", text=fragment)
    assert events[-1] == ("caption_clear", "")
    assert not any(tag in ("stop", "stopped", "caption") for tag, _ in events)
    assert live.player.state == State.SPEAKING and live.player.buffer == b"abc"


async def test_failed_transcription_does_not_touch_playback(stream):
    live, events = stream
    live.player.state = State.SPEAKING
    await emit(live, "started")
    await emit(live, "delta", text="停止")
    await emit(live, "failed")
    await emit(live, "completed", text="停止")
    assert live.player.state == State.SPEAKING
    assert events[-1] == ("caption_clear", "")
    assert len(events) == 3


async def test_asr_invalidate_then_new_utterance(stream):
    live, events = stream
    await emit(live, "started")
    await emit(live, "delta", text="暂停")
    live.invalidate()
    await emit(live, "completed", text="暂停")
    await emit(live, "delta", text="旧话")
    assert events[-1] == ("caption_clear", "")
    await emit(live, "started", "B")
    await emit(live, "delta", "B", delta="搜索")
    await emit(live, "completed", "B", text="搜索今天的天气")
    assert events[-1] == ("caption", "搜索今天的天气")


async def test_untagged_turn_after_previous_completed_turn(stream):
    live, events = stream
    for question in ("查询今日天气", "搜索论文"):
        await emit(live, "started", None)
        await emit(live, "delta", None, delta=question[:2])
        await emit(live, "delta", None, delta=question[2:])
        await emit(live, "completed", None, text=question)
        assert events[-2:] == [("partial", question), ("caption", question)]
