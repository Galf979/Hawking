"""Voice acceptance with actual UI read-back. Only generated test speech goes on the wire."""

import asyncio
import time

from .config import load_key, problem
from .contract import CORRECT, INITIAL, MODULES, NEW_TITLE, RENAME
from .demo import Loopback
from .media import CHUNK, SpeechGate, Utterance
from .seed import Seed, Standby, precise_sleep
from .speech import synthesize


def milliseconds(seconds):
    return int(round(1000 * seconds))


async def feed_voice(runtime, source, provider, evidence):
    """Feed the same speech detector and 20 ms packets used by the microphone."""
    gate = SpeechGate()
    current = None
    begin = time.perf_counter()
    utterance = None
    for i in range(0, len(source), CHUNK):
        wait = begin + i / 32000 - time.perf_counter()
        if wait > 0:
            await precise_sleep(wait)
        pcm = source[i : i + CHUNK]
        kind, data, _ = gate.process(pcm)
        if kind == "start":
            when = time.perf_counter()
            runtime.fence.set()
            utterance = Utterance()
            current = runtime.start(utterance, provider)
            evidence["speech_start_to_fence_ms"] = milliseconds(when - begin)
            evidence["fence_to_new_turn_ms"] = milliseconds(time.perf_counter() - when)
        if utterance and data:
            utterance.add(data, final=kind == "end")
            if kind == "end":
                evidence["vad_end"] = time.perf_counter()
                evidence["voice_end"] = begin + (len(source) - 40 * CHUNK) / 32000
                break
    if current is None or "vad_end" not in evidence:
        raise RuntimeError("语音活动检测没有得到完整句子")
    return current


async def run_case(runtime, live, interrupt=False, pcm=None):
    runtime.stop(False)
    runtime.area.reset()
    await asyncio.sleep(0.08)
    key = load_key() if live else ""
    if live and problem(key):
        raise RuntimeError(problem(key))
    if pcm is None:
        pcm = [synthesize(t) for t in (RENAME, CORRECT)]
    stats = {}
    standby = Standby(key) if live else None
    try:
        if standby:
            await standby.ready()
        return await exercise(runtime, live, interrupt, pcm, key, stats, standby)
    finally:
        if standby:
            await standby.close()


async def exercise(runtime, live, interrupt, pcm, key, stats, standby):
    first = Seed(key, peer=None if live else Loopback(pause=0.04), standby=standby)
    task = await feed_voice(runtime, pcm[0], first, stats)
    before = runtime.turn
    first_vad_end = stats["vad_end"]
    initial_end = stats["voice_end"]
    if interrupt:
        pending = asyncio.create_task(before.pending_event.wait())
        try:
            await asyncio.wait([pending, task], timeout=35, return_when=asyncio.FIRST_COMPLETED)
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        if not before.pending:
            runtime.stop(log=False)
            raise RuntimeError(runtime.error or "没有观察到待提交标题")
        stats["initial_vad_end_to_action_ms"] = milliseconds(before.first_action - first_vad_end)
        stats["initial_voice_end_to_action_ms"] = milliseconds(before.first_action - initial_end)
        stats["pending_draft"] = runtime.area.title.text()
        second = Seed(
            key, peer=None if live else Loopback(select_only=True, pause=0.04), standby=standby
        )
        task = await feed_voice(runtime, pcm[1], second, stats)
        stats["old_generation_replaced"] = before.generation != runtime.generation
        stats["old_session_canceled"] = first.stats.canceled
    await task
    await asyncio.gather(*list(runtime.tasks), return_exceptions=True)
    turn = runtime.turn
    expected = dict(zip(MODULES, INITIAL, strict=True))
    if not interrupt:
        expected["module_3"] = NEW_TITLE
    area = runtime.area
    valid = (
        runtime.last
        and runtime.last.get("mode") == ("select" if interrupt else "rename")
        and area.selected == "module_3"
        and area.titles == expected
        and area.title.text() == expected["module_3"]
        and area.writes == int(not interrupt)
        and area.buttons[2].isChecked()
        and area.page == "document"
        and (not interrupt or (stats["pending_draft"] == NEW_TITLE and stats["old_session_canceled"]))
    )
    stats["tool_sequence"] = [name for name, _ in before.trail]
    stats.update(
        ok=bool(valid),
        title=area.titles["module_3"],
        selected=area.selected,
        writes=area.writes,
        calls=len(turn.seen),
        error=runtime.error,
    )
    end = stats.pop("vad_end")
    voice_end = stats.pop("voice_end")
    stats["silence_to_vad_end_ms"] = milliseconds(end - voice_end)
    if turn.first_action:
        stats["voice_end_to_first_action_ms"] = milliseconds(turn.first_action - voice_end)
        stats["vad_end_to_first_action_ms"] = milliseconds(turn.first_action - end)
    if turn.first_action and turn.end_input:
        stats["last_packet_to_first_action_ms"] = milliseconds(turn.first_action - turn.end_input)
    if turn.verified:
        stats["voice_end_to_verified_ms"] = milliseconds(turn.verified - voice_end)
        stats["vad_end_to_verified_ms"] = milliseconds(turn.verified - end)
    stats["session"] = vars((second if interrupt else first).stats)
    return stats
