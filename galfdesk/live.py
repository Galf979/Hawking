"""One long-lived duplex connection. Mic frames never own the task generation."""

import asyncio
import contextlib
import json
import re
import time
from collections import deque
from dataclasses import dataclass, field

import numpy as np
import sounddevice as sd
import webrtcvad
from websockets.exceptions import ConnectionClosed

from .anticipation import Anticipation
from .claim_guard import (
    bare_confirmation,
    claims_completion,
    contact_check,
    continuation_piece,
    explicit_operation,
    incomplete_phrase,
    information_only,
    interruption_kind,
    interrupts_operation,
    keep_running,
    needs_action_review,
    needs_semantic_review,
    positive_feedback,
    previous_task,
    promises_action,
    requires_execution,
    side_question,
    status_question,
)
from .contract import function, prop
from .control import EXIT, READ, SeedFrame, assisted_mode, realtime_mode
from .conversation import act_on_context
from .ear import QuickEar
from .fast import Direct
from .media import BLOCK, CHUNK, RATE
from .player import Player
from .runtime import Call, ProtocolFailure, describe
from .seed import QuotaExceeded, Wire, b64, dumps, online, precise_sleep, session_config
from .virtual import VirtualTurn


def realtime_tools(tools):
    # Give the streaming provider one atomic value. During hardware testing it
    # occasionally encoded x and y as a single malformed parameter.
    return [
        function(
            "click_point",
            "优先用 click_control 的当前编号。无编号时在可见目标中心点击。",
            {
                "point": prop(
                    "只填一个字符串 x,y，分别为 0..1000 的整数。例如 350,420。右键或双击追加 ,right 或 ,double。"
                )
            },
        )
        if tool.get("name") == "click_point"
        else tool
        for tool in tools
    ]


def realtime_call(item):
    raw = item.get("arguments", "")
    name = item.get("name")
    if name == "click_point" and isinstance(raw, str) and len(raw) < 240:
        try:
            pairs = json.loads(raw, object_pairs_hook=lambda xs: xs)
        except ValueError:
            pairs = None
        if (
            isinstance(pairs, list)
            and len(pairs) == 1
            and isinstance(pairs[0], tuple)
            and pairs[0][0] == "point"
            and isinstance(pairs[0][1], str)
        ):
            point = re.fullmatch(
                r"[ \t]*([0-9]{1,4})(?:[ \t]*[,，][ \t]*|[ \t]+)([0-9]{1,4})"
                r"(?:[ \t]*[,，][ \t]*(left|right|double))?[ \t]*(?:</point>)?[ \t]*",
                pairs[0][1],
            )
            if point and max(int(point[1]), int(point[2])) <= 1000:
                raw = dumps({"x": int(point[1]), "y": int(point[2]), "button": point[3] or "left"})
    return Call(item.get("call_id"), name, raw)



# Clauses of a spoken request: "姓名填王小明，城市选上海，…，然后提交" is several operations.
_CLAUSE = re.compile(r"[，,。；;、]|然后|接着|之后|再把|再去|并且|同时")


def multi_step(transcript):
    """A request of three or more operations (not a short command or a question)."""
    text = (transcript or "").strip()
    if len(text) < 16:
        return False
    return len([part for part in _CLAUSE.split(text) if len(part.strip()) >= 2]) >= 3


class NoiseGate:
    """A 120 ms pre-roll preserves quiet consonants without forwarding isolated taps."""

    def __init__(self):
        self.vad = webrtcvad.Vad(2)
        self.frames = deque([bytes(CHUNK)] * 6)
        self.hits = deque(maxlen=8)
        self.hold = 0
        self.floor = 30.0

    def filter(self, pcm):
        level = int(np.sqrt(np.mean(np.frombuffer(pcm, dtype="<i2").astype(np.float32) ** 2)))
        voice = self.vad.is_speech(pcm, RATE)
        if not voice and level < 1500:
            self.floor = self.floor * 0.97 + level * 0.03
        self.hits.append(voice and level >= max(55, min(380, self.floor * 1.95)))
        if sum(self.hits) >= 5:
            self.hold = 13
        self.frames.append(pcm)
        delayed = self.frames.popleft()
        if self.hold:
            self.hold -= 1
            values = np.frombuffer(delayed, dtype="<i2").astype(np.float32)
            rms = float(np.sqrt(np.mean(values * values)))
            if 32 < rms < 610:
                gain = min(4.0, 720 / rms, 29000 / max(1, float(abs(values).max())))
                delayed = (values * gain).astype("<i2").tobytes()
            return delayed, level
        return bytes(CHUNK), level


async def microphone(meter, notify):
    # The shared real microphone path feeds Seed, Qwen and offline dictation.
    from . import speaker_profile
    from .speaker_gate import filtered

    owner_only = speaker_profile.enabled()
    source = _raw_microphone(meter, notify, owner_only=owner_only)
    async for packet in filtered(source, notify, required=owner_only):
        yield packet


# A real microphone hears its own noise floor even in a silent room. Exact digital silence
# for this long means the input is a virtual or muted device: a remote-desktop tool's
# virtual microphone had become Windows' default input and every word went unheard.
_SILENT_SECONDS = 4.0


def _input_name():
    """The name of the input device the stream opened (Windows' default)."""
    try:
        name = str(sd.query_devices(kind="input")["name"])
    except Exception:  # noqa: BLE001 - the name only decorates a hint
        return ""
    return "".join(ch for ch in name if ch.isprintable())[:40]


async def _raw_microphone(meter, notify, *, owner_only=False):
    loop = asyncio.get_running_loop()
    queue = asyncio.Queue(maxsize=32)
    # Enrolment uses raw PCM. Let the speaker verifier decide speech activity
    # from the same input. Two independent noise gates can erase an entire phrase.
    gate = None if owner_only else NoiseGate()
    last = 0

    def push(data, status):
        if queue.full():
            queue.get_nowait()
            status = True
        queue.put_nowait((data, status))

    def callback(indata, frames, timing, status):
        if not loop.is_closed():
            loop.call_soon_threadsafe(
                push, bytes(indata) if frames == BLOCK else bytes(CHUNK), bool(status)
            )

    with sd.RawInputStream(
        samplerate=RATE, channels=1, dtype="int16", blocksize=BLOCK, latency="low", callback=callback
    ):
        silent_since = time.perf_counter()
        warned = False
        while True:
            try:
                async with asyncio.timeout(3):
                    data, bad = await queue.get()
            except TimeoutError:
                raise ProtocolFailure("麦克风没有音频输入，请检查远程麦克风重定向。") from None
            if not warned:
                if data and int(np.abs(np.frombuffer(data, dtype="<i2")).max()) > 1:
                    silent_since = time.perf_counter()
                elif time.perf_counter() - silent_since >= _SILENT_SECONDS:
                    warned = True
                    notify("mic_silent", _input_name())
            if owner_only:
                if bad:
                    # Discontinuous PCM must not join unrelated speaker windows.
                    from .speaker_gate import flush

                    flush()
                    notify("voice_status", "音频有丢帧，请重新说一句。")
                pcm = data if not bad else bytes(CHUNK)
                level = int(np.sqrt(np.mean(np.frombuffer(pcm, dtype="<i2").astype(np.float32) ** 2)))
            else:
                pcm, level = gate.filter(data)
            now = time.perf_counter()
            if now - last > 0.09:
                meter(level)
                last = now
                if bad and not owner_only:
                    notify("notice", "音频有丢帧，正在继续聆听")
            yield pcm


def words(text):
    return re.sub(r"[\s。！？，、；…,.!?]+", "", text).lower()


def echo(runtime, text, *, partial=False):
    output = getattr(runtime, "reply_voice", None)
    return bool(output and hasattr(output, "echoes") and output.echoes(text, partial=partial))


def meaningful(text, *, model_led=False):
    s = words(text)
    if not any(ch.isalnum() for ch in s) or re.fullmatch(
        r"[\[【(<（]?(?:噪音|噪声|背景音|背景噪声|音乐|静音|无声|杂音|听不清|noise|music|silence)[\]】)>）]?"
        r"|[\[【(<（](?:[^\]】)>）]{1,12}[声音]|laughter|cough|typing|inaudible)[\]】)>）]"
        r"|[呃额啊哦唔噢诶哎哼哈唉]+",
        s,
    ):
        return False
    if model_led is True:
        return True
    return not re.fullmatch(
        r"(嗯|啊|呃|哦|唉|哎|哈|喂|唔|嗨|好|好的|对|是|谢谢|谢谢观看|噢|诶|额|啦|么|呀|hmm|ok|重新|然后|请|再|帮我|打开|一下)+",
        s,
    )


def stop_request(text):
    return bool(
        re.fullmatch(
            r"(?:嗯|好(?:的)?|喂|请|先|你|给我|立即|马上)*(?:停止|停|停下|暂停|等一下|等一等|取消|取消任务|不要操作了|别动|别继续|打住|stop)(?:一下|吧|了|操作|执行|当前任务)*",
            words(text),
        )
    )


@dataclass
class Question:
    key: str
    created: float = field(default_factory=time.perf_counter)
    issued: int = 0
    transcript: str = ""
    response: str = ""
    calls: asyncio.Queue = field(default_factory=asyncio.Queue)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    worker: object = None
    requested: bool = False
    ended: bool = False
    grace_until: float = 0.0
    end_queued: bool = False
    waiting: bool = False
    streaming_call: bool = False
    activity_at: float = 0.0
    dispatched: bool = False
    blocked: bool = False
    intent: object = None
    direct_result: dict | None = None
    partial: str = ""
    cumulative: bool = False
    answered: bool = False
    generation: int | None = None
    interrupted: bool = False
    replanning: bool = False
    aside: bool = False
    ignored: bool = False
    initial_tool: str = ""
    additions: tuple[str, ...] = ()
    last_part_at: float = 0.0
    clarification_reply: bool = False
    final_at: float = 0.0
    rescue: object = None
    output_boundary: asyncio.Event = field(default_factory=asyncio.Event)
    seed_continue: bool = False
    seed_frame: SeedFrame | None = None
    seed_batches: dict = field(default_factory=dict)

    def append_response(self, text):
        # Some responses finish in several items, others resend a cumulative
        # snapshot. Never replace an earlier commitment with a polite ending.
        if not isinstance(text, str) or not text.strip() or self.response.endswith(text):
            return
        self.response = text if text.startswith(self.response) else self.response + text

    def discard_calls(self):
        while not self.calls.empty():
            self.calls.get_nowait()
        self.end_queued = False
        self.seed_frame = None
        self.seed_continue = False
        self.seed_batches.clear()

    def end_calls(self):
        if not self.end_queued:
            self.end_queued = True
            self.calls.put_nowait(None)


def _prepare_next(turn):
    """A synchronous hint for one read-only, generation-scoped prefetch."""
    prepare = getattr(turn, "prepare_next", None)
    if callable(prepare) and not getattr(turn, "result", None):
        with contextlib.suppress(OSError, RuntimeError, ValueError, ProtocolFailure):
            prepare()


class SpokenPlan:
    # Quiet time measured from returning a receipt, not from receiving a call.
    # A live argument stream and an undelivered first call keep the full budget.
    CALL_TIMEOUT = 3.2
    REVIEW_QUIET = 0.85
    READ_QUIET = 1.6
    SEND_TIMEOUT = 0.50
    HANDOFF_TIMEOUT = 0.15

    def __init__(self, live, question):
        self.live = live
        self.q = question
        self.transcript = question.transcript
        self.initial_tool = question.initial_tool

    def _boundary(self):
        q = self.q
        return bool(
            q.ended
            and not q.seed_continue
            and q.key not in self.live._grace
            and (q.calls.empty() or (q.end_queued and q.calls.qsize() == 1))
        )

    async def _next_batch(self, turn, receipt):
        q = self.q
        started = time.perf_counter()
        quiet = self.CALL_TIMEOUT
        if (
            receipt
            and getattr(getattr(turn, "runtime", None), "enhance", False)
            and not realtime_mode(turn.runtime)
        ):
            review = (
                receipt.get("observation")
                or receipt.get("verified") is not None
                or receipt.get("goal_complete") is False
                or getattr(getattr(turn, "control", None), "need_result", False)
            )
            quiet = self.REVIEW_QUIET if review else self.READ_QUIET
        while True:
            if q.blocked or q.replanning or not self.live.running or self.live._expired(q):
                raise asyncio.CancelledError
            if not q.calls.empty():
                return q.calls.get_nowait()
            if self._boundary() or q.additions:
                return None
            now = time.perf_counter()
            limit = started + self.CALL_TIMEOUT
            if q.key in self.live._grace:
                # Seed may cancel only speech playback and continue the same
                # question. The existing timer will enqueue the terminal marker.
                # qasync returns a plain asyncio.Handle, which has no when().
                remaining = q.grace_until - now + 0.05
            else:
                if not q.streaming_call:
                    limit = min(limit, max(started, q.activity_at) + quiet)
                remaining = limit - now
            if remaining <= 0:
                self.live.note("tool_wait_elapsed")
                return None
            q.waiting = True
            try:
                async with asyncio.timeout(remaining):
                    return await q.calls.get()
            except TimeoutError:
                # Check the queue and any new progress again before handoff.
                pass
            finally:
                q.waiting = False

    def _retire(self):
        self.q.replanning = True
        self.q.discard_calls()
        if timer := self.live._grace.pop(self.q.key, None):
            timer.cancel()

    async def _receipt(self, batch, result, *, leaving=False):
        limit = self.HANDOFF_TIMEOUT if leaving or self._boundary() else self.SEND_TIMEOUT
        try:
            async with asyncio.timeout(limit):
                await self.live.output(batch, result)
        except (OSError, ConnectionClosed, ProtocolFailure):
            self.live.note("replan_receipt_unconfirmed")
            return False
        return True

    async def recover(self, turn):
        from .planner import Planner

        turn.check()
        if not self.live.running or self.q.blocked:
            raise asyncio.CancelledError
        self._retire()
        turn.event("progress", "正在根据最新页面换一种方法继续")
        await Planner(self.transcript).continue_task(turn)

    async def handoff(self, turn, batch, result):
        # Only one planner can own this generation. Quarantine already queued
        # and newly arriving calls before yielding to the transport.
        self._retire()
        await self._receipt(batch, result, leaving=True)
        turn.check()
        await self.recover(turn)

    async def _escalate(self, turn, reason, batch=None, result=None):
        """Transfer this generation once, with a fixed, non-content diagnostic reason."""
        turn.check()
        if self.q.replanning or self.q.blocked or self.live._expired(self.q) or not self.live.running:
            why = (
                "replanning" if self.q.replanning else "blocked" if self.q.blocked
                else "expired" if self.live._expired(self.q) else "stopped"
            )
            turn.event("progress", f"未转交规划模型（{reason}，{why}）")
            raise asyncio.CancelledError
        timing = getattr(turn, "timing", None)
        if isinstance(timing, dict):
            timing["handoff_reason"] = reason
        self.live.note("planner_handoff")
        turn.event("progress", f"交给规划模型继续（{reason}）")
        # The planner takes its own frames. Streaming video to the realtime model meanwhile
        # only competes with the planner's requests (they timed out over voice, not keyboard).
        self.live.planner_active = True
        try:
            if batch:
                await self.handoff(turn, batch, result)
            else:
                await self.recover(turn)
        finally:
            self.live.planner_active = False

    async def _realtime(self, turn):
        """Answer each native request on its own wire until completion or real obstruction."""
        q = self.q
        result = None
        stalls = 0
        timing = getattr(turn, "timing", None)
        if isinstance(timing, dict):
            timing["seed_steps"] = 0
        for _ in range(24):
            batch = await self._next_batch(turn, result)
            turn.check()
            if q.blocked or q.replanning or not self.live.running or self.live._expired(q):
                turn.event(
                    "progress",
                    "实时会话已结束（"
                    + ("blocked" if q.blocked else "replanning" if q.replanning
                       else "expired" if self.live._expired(q) else "stopped")
                    + "）",
                )
                raise asyncio.CancelledError
            if q.additions:
                return await self._escalate(turn, "speech_revision")
            if not batch:
                return await self._escalate(
                    turn, "response_ended" if q.ended and not q.seed_continue else "tool_timeout"
                )
            if multi_step(q.transcript or self.transcript):  # the caption may follow the first call
                # A request of several operations is carried out step by step by the planner:
                # the realtime model skipped fields, talked between steps and never handed over.
                return await self._escalate(
                    turn,
                    "multi_step",
                    batch,
                    {"ok": False, "feedback": "这是多步任务，已交给规划模型逐步执行。不要再调用工具。"},
                )
            calls = [realtime_call(i) for i in batch]
            name = calls[0].name if len(calls) == 1 else ""
            from . import sheet_scope

            if (
                sheet_scope.row_intent(turn)
                and name not in ("write_row", "observe", "stop", "clarify")
                and not sheet_scope.allowed(turn, name)
            ):
                return await self._escalate(
                    turn,
                    "sheet_entry",
                    batch,
                    {
                        "ok": False,
                        "feedback": "需要按指定行写入当前工作表，请核对行列和数据，不绘图、不另建。此动作未派发。",
                    },
                )
            if name in ("draw_path", "paint_sheet", "excel_art"):
                return await self._escalate(
                    turn,
                    "precision",
                    batch,
                    {"ok": False, "feedback": "需要原始画布和精确坐标，尚未绘制。"},
                )
            if (
                name == "stop"
                and not stop_request(q.transcript)
                and (getattr(turn, "last_failure", "") or getattr(turn, "pending_change", None))
                and not getattr(turn, "refreshes", 0)
                and hasattr(turn, "recover_view")
                and await turn.recover_view(
                    getattr(turn, "last_failure", "") + " " + str(calls[0].arguments)
                )
            ):
                return await self._escalate(
                    turn, "unresolved", batch, {"ok": False, "feedback": "已重新读取界面，未重发操作。"}
                )
            if self.live.first_frame_at is None and name in (
                "click_point",
                "click_control",
                "write_text",
                "drag",
                "move",
                "scroll",
                "press",
                "pointer_gesture",
                "key_sequence",
                "clipboard",
            ):
                return await self._escalate(
                    turn,
                    "no_frame",
                    batch,
                    {"ok": False, "feedback": "实时画面尚未到达，未发送鼠标或键盘操作。"},
                )
            ctl = getattr(turn, "control", None)
            stamp = q.seed_batches.pop(id(batch), None)
            if ctl and hasattr(ctl, "seed_frame"):
                ctl.seed_frame(stamp)
            turn.live_boundary = self._boundary()
            if name == "click_point":
                from .desktop import parse

                try:
                    parse(calls[0], turn.schema)
                except ValueError:
                    if ctl:
                        ctl.note("invalid_args")
                    result = {
                        "ok": False,
                        "feedback": "坐标格式不完整，没有执行点击。请优先使用最新控件编号，或用 point 传单一字符串 x,y。若目标已完成，直接调用 finish 核对结果。",
                    }
                else:
                    result = await turn.apply(calls)
            else:
                result = await turn.apply(calls)
            turn.check()
            if q.blocked or not self.live.running or self.live._expired(q):
                raise asyncio.CancelledError
            if isinstance(timing, dict) and result.get("ok") and name and name not in READ | EXIT:
                timing["seed_steps"] += 1
            if turn.result:
                self._retire()
                await self._receipt(batch, result, leaving=True)
                turn.check()
                return
            if q.additions:
                return await self._escalate(turn, "speech_revision", batch, result)
            if result.get("handoff_reason") == "write_review":
                return await self._escalate(turn, "write_review", batch, result)
            if result.get("seed_finish_prompt") or result.get("read_only_hit"):
                # A post-navigation answer can be accurate but cannot replace
                # a finish receipt. Allow one explicit request for evidence.
                stalls = 1
            else:
                stalls = stalls + 1 if not result.get("ok") or name == "observe" else 0
            if stalls >= 2:
                return await self._escalate(turn, "no_progress", batch, result)
            # When an effect changed the page, get the new frame onto the wire
            # before the receipt opens the next decision. No extra frame producer.
            if ctl and getattr(ctl, "need_result", False) and q.calls.empty():
                # Chrome can expose fresh controls before updating the title.
                target = getattr(turn, "target", None)
                if (
                    target
                    and name in ("click_control", "click_point", "web_search", "web_open", "observe")
                    and hasattr(turn, "allowed")
                ):
                    live = turn.allowed(target["hwnd"])
                    if (
                        live
                        and live.get("pid") == target.get("pid")
                        and live.get("title") != target.get("title")
                    ):
                        turn.snapshot = await turn.observe()
                        turn.check()
                        if not turn.target or (turn.target.get("hwnd"), turn.target.get("pid")) != (
                            target["hwnd"],
                            target.get("pid"),
                        ):
                            raise ProtocolFailure("窗口已变化，未向其他应用发送动作。")
                        result = {**result, "desktop": turn.snapshot}
                await self.live._fresh_frame(turn)
            turn.check()
            if q.blocked or self.live._expired(q) or not self.live.running:
                raise asyncio.CancelledError
            if q.additions:
                return await self._escalate(turn, "speech_revision", batch, result)
            result = {
                **result,
                "replan": False,
                "goal_complete": False,
                "original_request": self.transcript,
                "visible_numbers": ((getattr(turn, "snapshot", None) or {}).get("document") or {}).get(
                    "visible_numbers", []
                ),
                "next": "若已满足本轮要求，直接调用 finish(summary,evidence) 告诉用户答案与画面证据。操作后禁止使用 answer。否则只做剩余步骤，勿重发已送达动作。",
            }
            if not await self._receipt(batch, result):
                return await self._escalate(turn, "receipt_timeout")
        return await self._escalate(turn, "step_limit")

    async def run(self, turn, audio):
        turn.transcript = self.transcript
        turn.end_input = time.perf_counter()
        self.live.turn = turn
        paired = assisted_mode(getattr(turn, "runtime", None))
        result = None
        try:
            if realtime_mode(getattr(turn, "runtime", None)):
                await self._realtime(turn)
                self.live.last_result = turn.result
                return
            while not turn.result:
                batch = await self._next_batch(turn, result)
                if self.q.blocked or self.q.replanning or not self.live.running:
                    raise asyncio.CancelledError
                if batch is None or self.q.additions:
                    await self.recover(turn)
                    break
                turn.check()
                calls = [Call(i.get("call_id"), i.get("name"), i.get("arguments", "")) for i in batch]
                if (
                    len(calls) == 1
                    and calls[0].name in ("draw_path", "paint_sheet")
                    and getattr(turn.runtime, "enhance", False)
                    and getattr(turn.runtime, "model_led", False)
                ):
                    # High-precision spatial composition needs the full-resolution window frame
                    # and verified canvas geometry in Planner; skip blind low-res voice coordinates.
                    await self.handoff(
                        turn,
                        batch,
                        {
                            "ok": False,
                            "replan": True,
                            "feedback": "正在读取高分辨率画布尺寸进行精确绘制。",
                        },
                    )
                    break
                if (
                    len(calls) == 1
                    and calls[0].name == "stop"
                    and not stop_request(self.q.transcript)
                    and (getattr(turn, "last_failure", "") or getattr(turn, "pending_change", None))
                    and getattr(turn.runtime, "enhance", False)
                    and not getattr(turn, "refreshes", 0)
                    and hasattr(turn, "recover_view")
                    and await turn.recover_view(
                        getattr(turn, "last_failure", "") + " " + str(calls[0].arguments)
                    )
                ):
                    await self.handoff(
                        turn, batch, {"ok": False, "feedback": "已重新读取界面，正在核实未完成的操作。"}
                    )
                    break
                turn.live_boundary = self._boundary()
                if (
                    paired
                    and getattr(self.live, "first_frame_at", 1) is None
                    and any(
                        call.name
                        in (
                            "click_point",
                            "click_control",
                            "write_text",
                            "drag",
                            "move",
                            "scroll",
                            "press",
                        )
                        for call in calls
                    )
                ):
                    # A tool proposal generated without any image cannot identify a
                    # desktop target. Let the selected planner inspect a fresh view.
                    await self.handoff(
                        turn,
                        batch,
                        {
                            "ok": False,
                            "feedback": "实时画面尚未到达，未发送鼠标或键盘动作。请按新画面定位。",
                        },
                    )
                    break
                result = await turn.apply(calls)
                turn.check()
                if self.q.blocked or not self.live.running:
                    raise asyncio.CancelledError
                if not turn.result and not self.q.aside and self.q.ready.is_set():
                    _prepare_next(turn)
                if paired:
                    # Seed owns one initial action only. Retire queued FCs before
                    # yielding, but leave ASR, the frame producer and the revision
                    # fence live. The continuation reuses this turn and ledger.
                    if turn.result:
                        self._retire()
                        await self._receipt(batch, result, leaving=True)
                        turn.check()
                    else:
                        self.live.note("planner_handoff")
                        await self.handoff(turn, batch, result)
                    break
                if result.get("replan") is True or (self.q.additions and not turn.result):
                    await self.handoff(turn, batch, result)
                    break
                sent = await self._receipt(batch, result)
                turn.check()
                if not turn.result and (
                    self._boundary()
                    or (
                        not sent
                        and self.q.calls.empty()
                        and not self.q.streaming_call
                        and self.q.key not in self.live._grace
                    )
                ):
                    await self.recover(turn)
                    break
                if (
                    not turn.result
                    and getattr(turn, "failures", 0) >= 2
                    and getattr(turn.runtime, "enhance", False)
                    and hasattr(turn, "recover_view")
                    and await turn.recover_view(getattr(turn, "last_failure", ""))
                ):
                    # Preserve the generation, target and receipts. The speech receiver
                    # stays live, but the next step is chosen from a fresh view.
                    await self.recover(turn)
                    break
            self.live.last_result = turn.result
        finally:
            self._retire()
            self.live.history.append({"actions": list(turn.trail), "result": turn.result})


class Duplex:
    """One receiver, independently paced voice and video writers, interruptible tool workers."""

    CONTINUATION_SECONDS = 2.0
    DUPLICATE_SECONDS = 2.0
    ADDITION_SECONDS = 6.0

    def __init__(self, runtime, key, notify, meter=lambda _: None, audible=False):
        self.r = runtime
        self.key = key
        self.notify = notify
        self.meter = meter
        self.player = Player(audible)
        self.wire = None
        self.current = None
        self.turn = None
        self.questions = {}
        self.pending = set()
        self.last_result = None
        self.history = deque(maxlen=15)
        self.ready = asyncio.Event()
        self.audio_packets = self.images = self.results = self.parallel_frames = 0
        self.running = False
        self.first_frame_at = None
        self._seed_frame = None
        self._frame_sent = asyncio.Event()
        self._want_frame = False
        self.last_frame_at = None
        self.last_keyboard = 0
        self.trace = deque(maxlen=100)
        self.stale_ids = set()
        self.t0 = time.perf_counter()
        self.ear = QuickEar(self)
        self._serial = self._cutoff = 0
        self._asr = self._last_dispatch = None
        self._last_dispatch_at = 0.0
        self._owners = {}
        self._rid = None
        self._grace = {}
        self._retired = deque(maxlen=512)
        self._received = deque(maxlen=256)
        self._asr_events = deque(maxlen=256)
        self._pause = None
        self._speech_owner = None
        self.on_exhausted = None

    def note(self, event):
        self.trace.append((round(time.perf_counter() - self.t0, 3), event))
        if event in ("acknowledgement", "status_query", "aside", "incomplete_phrase"):
            from .diagnostics import Recorder

            logger = getattr(self.r, "recorder", None)
            if isinstance(logger, Recorder):
                logger.write({"route": "Realtime", "outcome": "speech_only", "cause": event})

    def question(self, key):
        if key not in self.questions:
            self._serial += 1
            self.questions[key] = Question(
                key,
                issued=self._serial,
                blocked=key in self._retired,
                generation=getattr(self.r, "generation", None) if self._model_led else None,
            )
            if len(self.questions) > 32:
                oldest = next(iter(self.questions))
                self._retired.append(oldest)
                self.questions.pop(oldest)
        return self.questions[key]

    def _barrier(self, through):
        """Reject all earlier ASR and FC callbacks even if their worker has already been scheduled."""
        self._cutoff = max(self._cutoff, through)
        if self._speech_owner and self._speech_owner.issued <= self._cutoff:
            self._speech_owner = None
        for q in self.questions.values():
            if q.issued <= self._cutoff:
                q.blocked = True
                q.ready.set()
                q.output_boundary.set()
                if timer := self._grace.pop(q.key, None):
                    timer.cancel()
                q.discard_calls()
                if q.waiting:
                    q.end_calls()

    def invalidate(self):
        from .speaker_gate import flush

        flush()
        self._mark_interrupt("keyboard_input")
        self._release_pause()
        self.ear.clear()
        self.last_keyboard = time.perf_counter()
        self._barrier(self._serial)
        self._last_dispatch = None
        self.player.reset()
        if self._asr:
            self.notify("caption_clear", "")

    async def output(self, items, result):
        replies = [
            {
                "type": "message",
                "role": "tool",
                "call_id": i["call_id"],
                "content": [{"type": "input_text", "text": dumps(result)}],
            }
            for i in items
        ]
        await self.wire.send("conversation.item.create", items=replies)
        self.results += 1
        self.note("tool_returned")

    async def _decline(self, q):
        """Answer already-received calls once, except after cancellation or a newer intent."""
        q.blocked = True
        if q.aside and not q.answered and not self._superseded(q) and contact_check(q.transcript):
            q.answered = True
            self.notify("aside", "听得到。没有执行新的操作。")
        while not q.calls.empty():
            items = q.calls.get_nowait()
            if items and not q.ended and self.wire and self.running and q.issued > self._cutoff:
                await self.output(items, {"ok": False, "message": "未确认新指令，保持原任务。"})

    def _verbal_call(self, q, batch):
        """An answer/ignore before any action is a speech event, not a new task.

        After dispatch, the owning turn must instead evaluate answers against
        its observations and receipts. A later real call still wins here.
        """
        if not self._model_led or q.requested or q.dispatched or len(batch) != 1:
            return False
        item = batch[0]
        name = item.get("name")
        if name not in ("answer", "ignore"):
            return False
        from .desktop import parse

        try:
            args = parse(
                Call(item.get("call_id"), name, item.get("arguments")),
                VirtualTurn.schema_for(self.r),
            )
        except ValueError:
            args = None
        if args is not None:
            q.ignored = name == "ignore"
            if q.ignored:
                self._release_pause(q)
            else:
                q.append_response(args["text"])
                if q.ready.is_set():
                    self._answer(q)
        if self.wire and self.running:
            self._watch(self.output(batch, {"ok": args is not None, "action_performed": False}))
        return True

    def _superseded(self, q):
        return bool(
            q.issued
            and (
                q.issued <= self._cutoff
                or q.created < self.last_keyboard
                or self._expired(q)
                or any(
                    other.issued > q.issued and not other.blocked and not other.aside
                    for other in self.questions.values()
                )
            )
        )

    @property
    def _model_led(self):
        return getattr(self.r, "model_led", False) is True

    def _expired(self, q):
        return q.generation is not None and q.generation != self.r.generation

    def _pause_operation(self, q):
        """Speech onset is not permission to cancel or start a task."""
        if not self._model_led or not getattr(self.r, "busy", False) or self._expired(q):
            return
        if not hasattr(self.r, "hold_until"):
            return
        deadline = time.monotonic() + 1.4
        if self.r.hold_until <= deadline:
            self.r.hold_until = deadline
            self._pause = q, deadline

    def _release_pause(self, q=None):
        if not self._pause or (q and self._pause[0] is not q):
            return
        owner, deadline = self._pause
        self._pause = None
        if self.r.hold_until == deadline and not self._expired(owner):
            self.r.hold_until = 0

    def _mark_interrupt(self, reason):
        """Attribute the outgoing generation once, before stop/start clears it."""
        turn = getattr(self.r, "turn", None)
        if (
            turn is not None
            and getattr(self.r, "busy", False)
            and not getattr(turn, "result", None)
            and not getattr(turn, "interrupt_reason", None)
            and getattr(turn, "generation", None) == getattr(self.r, "generation", None)
        ):
            turn.interrupt_reason = reason

    def _interrupt(self, q):
        if not self._model_led or self._superseded(q) or self._duplicate(q):
            return
        confirmation = bare_confirmation(q.transcript)
        if confirmation is True:
            return
        if confirmation is not False and not interrupts_operation(q.transcript):
            return
        # A prohibition also has to fence older requests still waiting for a
        # tool call. They do not own a runtime generation yet.
        self._barrier(q.issued - 1)
        if q.aside and getattr(self.r, "question", None):
            self.r.question = None
        if getattr(self.r, "busy", False) and not getattr(
            getattr(self.r, "turn", None), "result", None
        ):
            self._release_pause(q)
            self._mark_interrupt(interruption_kind(q.transcript))
            self.r.stop(False)
            q.generation = getattr(self.r, "generation", None)
            q.interrupted = True
            self.note("voice_interrupted")

    @staticmethod
    def _publish_additions(owner, turn):
        if turn is not None and owner.additions:
            turn.speech_additions = owner.additions
            turn.speech_revision = max(len(owner.additions), getattr(turn, "speech_revision", 0) + 1)
            discard = getattr(turn, "discard_predictions", None)
            if callable(discard):
                discard()
            if isinstance(getattr(turn, "speech_changed", None), asyncio.Event):
                turn.speech_changed.set()

    def _join_speech(self, q):
        """Attach consecutive user speech to its live owner. Never copy a tool or a model reply."""
        owner = self._speech_owner
        if (
            not owner
            or owner.answered
            or owner.ignored
            or owner.issued <= self._cutoff
            or owner.issued >= q.issued
            or self._expired(owner)
            or q.created - owner.last_part_at
            > (
                24.0
                if owner.dispatched
                and self.turn is not None
                and getattr(self.r, "busy", False)
                and explicit_operation(q.transcript)
                else self.ADDITION_SECONDS
            )
            or not continuation_piece(q.transcript, (owner.additions or (owner.transcript,))[-1])
        ):
            return False
        if owner.dispatched:
            if (
                self._last_dispatch is not owner
                or not getattr(self.r, "busy", False)
                or self.turn is None
                or self.turn is not getattr(self.r, "turn", None)
                or getattr(self.turn, "result", None)
            ):
                return False
        elif owner.blocked:
            return False
        q.aside = q.blocked = True
        q.ready.set()
        q.output_boundary.set()
        q.discard_calls()
        self._release_pause(q)
        if owner.additions and words(owner.additions[-1]) == words(q.transcript):
            return True
        owner.additions = (*owner.additions, q.transcript)
        owner.last_part_at = time.perf_counter()
        self.note("speech_extended")
        if owner.dispatched:
            self._publish_additions(owner, self.turn)
            if not owner.replanning and not owner.blocked:
                # The newer response owns the wire now. Do not wait 3.2s for
                # calls belonging to a response that cannot receive them.
                owner.discard_calls()
                owner.end_calls()
        else:
            owner.output_boundary.set()
            self._defer(owner)
        return True

    def _duplicate(self, q):
        return (
            self._last_dispatch
            and words(q.transcript) == words(self._last_dispatch.transcript)
            and time.perf_counter() - self._last_dispatch_at < self.DUPLICATE_SECONDS
        )

    def _needs_task(self, q):
        if self._model_led:
            if q.additions or q.clarification_reply:
                return True
            if q.aside or (q.ignored and not q.interrupted and not explicit_operation(q.transcript)):
                return False
            # A final ASR can be the last event on the wire. Start the existing
            # bounded timer for a clear request even if response.created is lost.
            if realtime_mode(self.r) and explicit_operation(q.transcript):
                return True
            return bool(q.ended or q.response or q.interrupted) and needs_semantic_review(
                self.r, q.transcript, q.response, interrupted=q.interrupted
            )
        if information_only(q.transcript):
            return False
        return requires_execution(self.r, q.transcript) or (
            bool(q.response) and needs_action_review(q.transcript, q.response)
        )

    def _defer(self, q):
        if (
            q.intent
            or q.requested
            or q.blocked
            or q.answered
            or q.dispatched
            or self._superseded(q)
            or (q.rescue is not None and not q.rescue.done())
        ):
            return
        q.rescue = self._watch(self._rescue(q))

    def _unverified(self, q):
        q.blocked = q.answered = True
        q.response = ""
        self.note("unverified_outcome")
        if q.aside and getattr(self.r, "busy", False):
            self.notify("aside", "当前任务仍在执行，这一项还未核实。")
            return
        self.notify("error", "没有收到可核验的操作结果，无法确认已完成。")

    async def _settle_speech(self, q):
        # An overlapping onset may be noise. Give it a short opportunity to
        # clear, but never promote a superseded turn while speech is unresolved.
        latest = self._asr
        if (
            self._model_led
            and latest
            and latest.issued > q.issued
            and not latest.ready.is_set()
            and not q.blocked
        ):
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(latest.ready.wait(), 0.4)

    async def _rescue(self, q):
        # Only a complete command without its own pending model call may be promoted.
        model_led = self._model_led
        if model_led and not q.ended:
            # A spoken preamble can be followed by real calls. Prefer those, but
            # do not strand the request if the end-of-response event is missing.
            started = time.perf_counter()
            while not q.output_boundary.is_set():
                limit = started + SpokenPlan.CALL_TIMEOUT
                if not q.streaming_call:
                    limit = min(limit, max(started, q.activity_at) + 0.90)
                remaining = limit - time.perf_counter()
                if remaining <= 0:
                    break
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(remaining):
                        await q.output_boundary.wait()
        elif not model_led:
            await asyncio.sleep(0.18 if act_on_context(self.r, q.transcript) else 0.45)
        await self._settle_speech(q)
        if (
            q.dispatched
            or q.answered
            or q.intent
            or q.requested
            or q.blocked
            or not self.running
            or not self.r.armed
            or self._superseded(q)
            or (model_led and not self._needs_task(q))
        ):
            return
        if (not model_led and not getattr(self.r, "enhance", False)) or not callable(
            getattr(self.r, "start", None)
        ):
            self._unverified(q)
            return
        if self._duplicate(q):
            q.blocked = True
            return
        self._release_pause(q)
        self._barrier(q.issued - 1)
        q.dispatched = True
        q.blocked = True
        self._last_dispatch = q
        self._last_dispatch_at = time.perf_counter()
        self.notify("notice", "正在根据你的目标选择下一步")
        self._mark_interrupt(interruption_kind(q.transcript))
        self.r.start(None, text=q.transcript)
        q.generation = getattr(self.r, "generation", None)
        self.turn = getattr(self.r, "turn", None)
        if realtime_mode(self.r) and self.turn is not None:
            self.turn.seed_handoff_reason = "no_action" if q.ended else "tool_timeout"
        if self.turn is not None and q.final_at:
            self.turn.asr_final_at = q.final_at
        self._publish_additions(q, self.turn)
        if model_led:
            _prepare_next(self.turn)

    async def promote(self, q):
        try:
            await asyncio.wait_for(q.ready.wait(), timeout=3.5)
        except TimeoutError:
            q.blocked = True
            if self.running and q.issued > self._cutoff:
                self.notify("notice", "没有收到完整的语音文字，未替换当前任务。")
        await self._settle_speech(q)
        if (
            q.blocked
            or q.dispatched
            or q.answered
            or q.aside
            or self._superseded(q)
            or not self.running
            or not self.r.armed
            or not meaningful(q.transcript, model_led=getattr(self.r, "model_led", False))
        ):
            await self._decline(q)
            return
        if not q.requested and not q.intent:
            return
        if self._duplicate(q):
            self.note("duplicate_utterance")
            await self._decline(q)
            return
        self._release_pause(q)
        self._barrier(q.issued - 1)
        self._last_dispatch = q
        self._last_dispatch_at = time.perf_counter()
        q.dispatched = True
        self.note("intent_confirmed")
        if q.intent:
            existing = self.ear.take(q)
            if existing:
                task, turn = existing
                self.note("matched_existing_launch")
            else:
                self.note("local_dispatch")
                self._mark_interrupt("new_intent")
                task = self.r.start(None, Direct(q.intent, q.transcript))
                turn = self.r.turn
            self.turn = turn
            await task
            if q.blocked or self.r.turn is not turn:
                return
            self.last_result = turn.result
            self.history.append({"actions": list(turn.trail), "result": turn.result})
            q.direct_result = {
                "ok": bool(turn.result),
                "verified": turn.result or self.r.error,
                "message": "本地执行已结束。简短回复实际结果，不得再次调用工具。",
            }
            while not q.calls.empty():
                batch = q.calls.get_nowait()
                if batch and not q.ended:
                    await self.output(batch, q.direct_result)
            return
        provider = SpokenPlan(self, q)
        self._mark_interrupt(interruption_kind(q.transcript))
        self.r.start(None, provider)
        q.generation = getattr(self.r, "generation", None)
        self.turn = getattr(self.r, "turn", None)
        if self.turn is not None:
            self.turn.transcript = provider.transcript
            if q.final_at:
                self.turn.asr_final_at = q.final_at
            self._publish_additions(q, self.turn)
            if self._model_led:
                _prepare_next(self.turn)

    def schedule(self, q):
        if q.worker is not None:
            return
        q.worker = self._watch(self.promote(q))

    def _watch(self, coroutine):
        job = asyncio.create_task(coroutine)
        self.pending.add(job)

        def done(t):
            self.pending.discard(t)
            if not t.cancelled() and (exc := t.exception()):
                self.notify("error", describe(exc))

        job.add_done_callback(done)
        return job

    def _route(self, kind, qid, rid):
        """Only untagged frames may implicitly follow the current response."""
        if rid and rid in self.stale_ids:
            return None
        owner = self._owners.get(rid) if rid else None
        if owner and qid and owner != qid:
            return None
        q = self.current
        if kind == "response.created":
            key = qid or owner
            if not key:
                if self._asr and (not q or self._asr.issued > q.issued):
                    key = self._asr.key
                elif q and (q.key in self._grace or q.seed_continue):
                    key = q.key
            q = self.question(key or f"response-{time.perf_counter_ns()}")
            if self.current and q.issued < self.current.issued and not self.current.blocked:
                # Delayed response.created must not steal the new stream's untagged calls.
                return None
            if (
                q.blocked
                or q.replanning
                or self._expired(q)
                or q.issued <= self._cutoff
                or (q.ended and q.key not in self._grace and not q.seed_continue)
            ):
                # The next untagged calls may belong to this blocked response.
                # Never leave an older live question as their implicit destination.
                self.current = None
                self._rid = None
                return None
            if timer := self._grace.pop(q.key, None):
                timer.cancel()
                q.grace_until = 0.0
                q.activity_at = time.perf_counter()
            q.ended = False
            q.seed_continue = False
            q.seed_frame = None
            self.current = q
            self._rid = rid
            self.note("response")
        elif not q or (qid and qid != q.key) or (owner and owner != q.key):
            return None
        elif rid and not qid and not owner:
            # A late FC tagged only with an unknown response ID must not inherit a new user.
            return None
        if rid:
            if self._rid and rid != self._rid:
                return None
            self._rid = rid
            self._owners[rid] = q.key
            if len(self._owners) > 512:
                old = next(iter(self._owners))
                self._owners.pop(old)
                self.stale_ids.discard(old)
        return q

    def _finish_after_cancel(self, q):
        self._grace.pop(q.key, None)
        q.grace_until = 0.0
        if self.running and q.ended and not q.blocked and not q.replanning and q.issued > self._cutoff:
            q.end_calls()

    def _answer(self, q):
        # A text-only response cannot establish an operation or replace a real receipt.
        if (
            q.answered
            or q.intent
            or q.ignored
            or q.requested
            or q.dispatched
            or q.blocked
            or not q.transcript
            or not q.response
            or self._superseded(q)
        ):
            return
        if self._needs_task(q):
            self._defer(q)
            return
        if self._model_led and not q.ended:
            # A text segment can precede its actual function call. Do not let a
            # premature sentence close the UI or suppress that later call.
            return
        if status_question(q.transcript):
            if q.aside and getattr(self.r, "busy", False):
                q.answered = True
                self.notify("aside", "当前任务仍在执行，还没有最终结果。")
                return
            prior = previous_task(self.r)
            if (
                prior.get("state") in ("desktop", "done", "completed")
                and not prior.get("uncertain")
                and prior.get("result")
            ):
                q.answered = True
                self.notify("aside", prior["result"])
            else:
                self._unverified(q)
            return
        if claims_completion(q.response) or promises_action(q.response):
            if q.aside and contact_check(q.transcript):
                q.answered = True
                self.notify("aside", "听得到。没有执行新的操作。")
                return
            self._unverified(q)
            return
        q.answered = True
        if (memory := getattr(self.r, "memory", None)) is not None:
            memory.remember(q.transcript, q.response, "answer", category="Realtime")
        self.notify("aside" if q.aside and getattr(self.r, "busy", False) else "answer", q.response)

    def _transcription(self, msg, stage):
        """ASR drafts are for display only. A corrected final may arrive after the first FC."""
        if stage not in ("started", "delta", "completed", "failed"):
            return
        key = msg.get("question_id") or msg.get("item_id")
        if event_id := msg.get("event_id"):
            receipt = (key, stage, event_id)
            if receipt in self._asr_events:
                return
            self._asr_events.append(receipt)
        latest = self._asr
        if self.current and (not latest or self.current.issued > latest.issued):
            latest = self.current
        if key:
            q = self.question(key)
        elif stage == "started" and (not latest or latest is self._asr or latest.ready.is_set()):
            q = self.question(f"asr-{time.perf_counter_ns()}")
        else:
            q = latest
        if not q or q.blocked or q.issued <= self._cutoff or q.ready.is_set():
            return
        if self._expired(q) or (latest and q.issued < latest.issued):
            # Do not let an old final (including "stop") reach the current task.
            q.blocked = True
            q.ready.set()
            return
        self._asr = q
        if stage == "started":
            if not q.partial and not getattr(getattr(self.r, "reply_voice", None), "speaking", False):
                self._pause_operation(q)
                self.notify("speech", "正在听")
            return
        if stage == "delta":
            # Seed sends either whole revised sentences or true incremental deltas.
            # Keep whitespace inside the buffer, including a space split across two frames.
            chunk = msg.get("delta")
            snapshot = msg.get("text") or (chunk.get("text") if isinstance(chunk, dict) else None)
            old = q.partial.strip()
            if isinstance(snapshot, str) and snapshot:
                q.partial = snapshot
            elif isinstance(chunk, str):
                if q.partial and chunk.startswith(q.partial) and len(chunk) > len(q.partial):
                    q.cumulative = True
                if q.cumulative or (q.partial == chunk and len(chunk) > 1):
                    q.partial = chunk
                else:
                    q.partial += chunk
            if (text := q.partial.strip()) and text != old and not echo(self.r, text, partial=True):
                if hasattr(self.r, "voice_draft"):
                    self.r.voice_draft(text)
                self._pause_operation(q)
                if hasattr(self.r, "anticipation"):
                    if self._model_led and isinstance(self.r.anticipation, Anticipation):
                        self.r.anticipation.warm(72)
                    else:
                        self.r.anticipation.warm()
                self.notify("partial", text)
            return
        # A draft can contain words the speaker retracted. Only the final,
        # unabridged user text may enter the planner or replace an old goal.
        final = msg.get("text")
        if not isinstance(final, str) or not final.strip():
            final = msg.get("transcript")
        q.transcript = final.strip() if stage == "completed" and isinstance(final, str) else ""
        q.final_at = time.perf_counter() if q.transcript else 0.0
        q.partial = ""
        if echo(self.r, q.transcript) and not stop_request(q.transcript):
            self._release_pause(q)
            q.blocked = True
            q.ready.set()
            self.note("ignored_playback_echo")
            return
        if meaningful(q.transcript, model_led=getattr(self.r, "model_led", False)):
            acknowledgement = self._model_led and positive_feedback(q.transcript)
            keep_owner = acknowledgement and getattr(self.r, "busy", False)
            self.notify("acknowledgement" if keep_owner else "caption", q.transcript)
            if self._model_led:
                confirmation = bare_confirmation(q.transcript)
                prior = getattr(self.r, "question", None)
                q.clarification_reply = (
                    confirmation is True
                    and isinstance(prior, tuple)
                    and len(prior) >= 3
                    and isinstance(prior[2], (int, float))
                    and 0 <= time.perf_counter() - prior[2] < 90
                    and not getattr(self.r, "busy", False)
                )
                q.aside = not q.clarification_reply and (
                    confirmation is not None
                    or acknowledgement
                    or information_only(q.transcript)
                    or (
                        getattr(self.r, "busy", False)
                        and (keep_running(q.transcript) or side_question(q.transcript))
                    )
                )
                if q.aside:
                    if acknowledgement:
                        self.note("acknowledgement")
                        if keep_owner:
                            q.answered = True
                    else:
                        self.note("status_query" if status_question(q.transcript) else "aside")
            if q.aside or q.ignored or self._duplicate(q):
                self._release_pause(q)
            if stop_request(q.transcript) and q.created >= self.last_keyboard:
                self._release_pause()
                self._barrier(q.issued)
                self._last_dispatch = None
                if getattr(self.r, "question", None):
                    self.r.question = None
                self._mark_interrupt("voice_stop")
                self.r.stop(False)
                self.notify("stopped", "任务已停止，继续聆听")
            elif (
                q.created >= self.last_keyboard
                and getattr(self.r, "check_progress", lambda _: False)(q.transcript) is True
            ):
                self._release_pause(q)
                q.blocked = True
                q.answered = True
            elif q.created >= self.last_keyboard:
                if self._model_led and not q.aside:
                    if self._join_speech(q):
                        return
                    if incomplete_phrase(q.transcript):
                        self._release_pause(q)
                        q.aside = q.blocked = True
                        q.ready.set()
                        self.note("incomplete_phrase")
                        return
                self._interrupt(q)
                if self._model_led and not q.aside and not self._duplicate(q):
                    q.last_part_at = time.perf_counter()
                    self._speech_owner = q
                if not self._model_led and hasattr(self.r, "direct"):
                    q.intent = self.r.direct(q.transcript)
                if q.intent:
                    self.schedule(q)
                elif (self._model_led or hasattr(self.r, "direct")) and self._needs_task(q):
                    self._defer(q)
        else:
            self._release_pause(q)
            q.blocked = True
            self.notify("caption_clear", "")
        q.ready.set()
        if q.response:
            self._answer(q)

    async def event(self, msg):
        kind = msg["type"]
        if kind.startswith("conversation.item.input_audio_transcription."):
            self._transcription(msg, kind.rsplit(".", 1)[-1])
            return
        rid = msg.get("response_id") or (msg.get("response") or {}).get("id")
        if kind == "session.closed":
            raise ProtocolFailure("会话已关闭")
        if not kind.startswith("response."):
            return
        # item_id on response events may identify a generated output, not the ASR item.
        q = self._route(kind, msg.get("question_id"), rid)
        if q is None or q.replanning or self._expired(q):
            return
        if kind == "response.output_audio.delta":
            # Audio may arrive before the final transcript, tool call or verification.
            # Only text accepted below or a real runtime result reaches ReplyVoice.
            return
        if not q.blocked or kind in ("response.canceled", "response.done"):
            self.player.handle(msg)
        if q.blocked or q.ended:
            return
        if kind in ("response.function_call_arguments.delta", "response.output_text.delta"):
            q.activity_at = time.perf_counter()
            if kind == "response.function_call_arguments.delta":
                if not q.streaming_call and realtime_mode(self.r):
                    q.seed_frame = self._seed_frame
                q.streaming_call = True
            return
        if kind in ("response.canceled", "response.done"):
            q.streaming_call = False
            q.output_boundary.set()
        if kind == "response.canceled":
            if self._rid:
                self.stale_ids.add(self._rid)
            q.ended = True
            if q.dispatched:
                q.grace_until = time.perf_counter() + self.CONTINUATION_SECONDS
                self._grace[q.key] = asyncio.get_running_loop().call_later(
                    self.CONTINUATION_SECONDS, self._finish_after_cancel, q
                )
            else:
                # Drop the canceled output, not the user's pending transcript.
                q.discard_calls()
                q.requested = False
                q.initial_tool = ""
                # A pending worker can still route the final transcript. Its old
                # tool batch is gone, and a newer question still invalidates it.
                if q.worker and q.worker.done():
                    q.worker = None
                if (
                    q.ready.is_set()
                    and meaningful(q.transcript, model_led=getattr(self.r, "model_led", False))
                    and not q.blocked
                ):
                    if q.intent:
                        self.schedule(q)
                    elif self._needs_task(q) and (self._model_led or hasattr(self.r, "direct")):
                        self._defer(q)
            self.note("playback_canceled")
        elif kind == "response.function_call_arguments.done":
            batch = msg.get("items") or []
            if not batch or q.blocked or q.ended or q.answered:
                return
            ids = [(q.key, i.get("call_id")) for i in batch]
            if any(identity in self._received for identity in ids):
                self.note("duplicate_call")
                return
            self._received.extend(ids)
            stamp = q.seed_frame if q.streaming_call else self._seed_frame
            q.streaming_call = False
            q.activity_at = time.perf_counter()
            if self._verbal_call(q, batch):
                return
            if not q.requested and len(batch) == 1:
                name = batch[0].get("name")
                q.initial_tool = name if isinstance(name, str) else ""
            q.requested = True
            q.output_boundary.set()
            if q.direct_result is not None:
                self._watch(self.output(batch, q.direct_result))
                return
            if realtime_mode(self.r):
                q.seed_continue = True
                q.seed_batches[id(batch)] = stamp
            q.calls.put_nowait(batch)
            self.schedule(q)
        elif kind == "response.output_text.done":
            q.activity_at = time.perf_counter()
            q.append_response(msg.get("text"))
            if q.ready.is_set():
                self._answer(q)
        elif kind == "response.done":
            if self._rid:
                self.stale_ids.add(self._rid)
            q.ended = True
            if (
                getattr(self.r, "model_led", False) is True
                and q.response
                and q.ready.is_set()
                and not q.requested
            ):
                self._answer(q)
            if q.requested:
                if not q.seed_continue:
                    q.end_calls()
            elif (
                q.ready.is_set()
                and not q.intent
                and not q.answered
                and not q.blocked
                and getattr(self.r, "model_led", False) is True
                and self._needs_task(q)
            ):
                self._defer(q)
            elif not q.blocked and not q.intent:
                self.notify("idle", "继续聆听")
            self.note("response_done")

    async def receive(self):
        while True:
            await self.event(await self.wire.receive())

    async def audio(self, source):
        deadline = time.perf_counter()
        # In assisted mode microphone capture is already buffered during setup.
        # Keep the socket paced while the first authorized frame is in flight.
        if assisted_mode(self.r) or realtime_mode(self.r):
            for _ in range(15):
                if self.first_frame_at is not None or not self.running or not self.r.armed:
                    break
                await precise_sleep(deadline - time.perf_counter())
                deadline = max(time.perf_counter() + 0.014, deadline + 0.020)
                await self.wire.send("input_audio_buffer.append", audio=b64(bytes(CHUNK)))
                self.audio_packets += 1
        async for pcm in source:
            if not self.running or not self.r.armed:
                return
            if len(pcm) != CHUNK:
                raise ProtocolFailure("音频分包长度异常")
            await precise_sleep(deadline - time.perf_counter())
            deadline = max(time.perf_counter() + 0.014, deadline + 0.020)
            if not getattr(self.r, "model_led", False):
                self.ear.feed(pcm)
            await self.wire.send("input_audio_buffer.append", audio=b64(pcm))
            self.audio_packets += 1

    async def _fresh_frame(self, turn):
        if not getattr(turn, "target", None) or self.first_frame_at is None:
            return

        def fresh():
            return self._seed_frame and self._seed_frame.matches(turn, turn.control.evidence_after)

        if fresh():
            return
        self._want_frame = True
        try:
            async with asyncio.timeout(0.68):
                while not fresh():
                    self._frame_sent.clear()
                    await self._frame_sent.wait()
                    turn.check()
        except TimeoutError:
            pass
        finally:
            self._want_frame = False

    async def video(self):
        last = -1
        misses = 0
        while self.running and self.r.armed:
            if getattr(self, "planner_active", False):
                await asyncio.sleep(0.2)  # listening only while the planner works
                continue
            try:
                started = time.perf_counter()
                frame = await self.r.screen.get(0) if self._want_frame else await self.r.screen.get()
                misses = 0
            except (RuntimeError, ValueError, OSError, ProtocolFailure):
                misses += 1
                if misses == 1:
                    self.notify("notice", "画面暂时不可用，保留语音连接并重试")
                if misses >= 8:
                    raise ProtocolFailure("持续无法读取画面，请检查窗口和显示器状态") from None
                await asyncio.sleep(0.4)
                continue
            now = time.perf_counter()
            if frame is not None and (
                self._want_frame
                or frame.serial != last
                or self.last_frame_at is None
                or now - self.last_frame_at >= 1
            ):
                stamp = SeedFrame.capture(self.r, frame, started) if realtime_mode(self.r) else None
                await self.wire.send(
                    "input_image_buffer.append",
                    frame_id=f"frame_{self.images + 1}",
                    image=b64(frame.jpeg),
                )
                self.images += 1
                self._seed_frame = stamp
                self._frame_sent.set()
                last = frame.serial
                self.last_frame_at = time.perf_counter()
                if self.first_frame_at is None:
                    self.first_frame_at = self.last_frame_at
                if self.r.busy:
                    self.parallel_frames += 1
                await precise_sleep(0.51)
            else:
                await asyncio.sleep(0.10)

    async def run(self, source=None):
        if source is not None:
            await self._run(source)
            return
        # Capture during the handshake. Keep only the tail of leading silence.
        packets = asyncio.Queue(maxsize=400)
        linked = asyncio.Event()

        async def pump():
            spoken = False
            async for packet in microphone(self.meter, self.notify):
                spoken = spoken or any(packet)
                if not linked.is_set() and not spoken and packets.qsize() >= 3:
                    packets.get_nowait()
                if packets.full():
                    packets.get_nowait()
                packets.put_nowait((time.perf_counter(), packet))

        async def buffered():
            linked.set()
            while True:
                async with asyncio.timeout(4):
                    stamp, packet = await packets.get()
                if stamp >= self.last_keyboard:
                    yield packet

        collect = asyncio.create_task(pump())
        session = asyncio.create_task(self._run(buffered()))
        generation = self.r.generation
        try:
            finished, _ = await asyncio.wait((collect, session), return_when=asyncio.FIRST_COMPLETED)
            for done in finished:
                done.result()
        except QuotaExceeded as exc:
            if exc.scope != "duration_lifetime" or not self.on_exhausted or not self.r.armed:
                raise
            # Keep a single capture stream. Never replay audio from an existing
            # cloud session or older than a keyboard command.
            if linked.is_set() or self.r.generation != generation or self.last_keyboard:
                while not packets.empty():
                    packets.get_nowait()
            local = asyncio.create_task(self.on_exhausted(exc, buffered()))
            try:
                finished, _ = await asyncio.wait((collect, local), return_when=asyncio.FIRST_COMPLETED)
                for done in finished:
                    done.result()
            finally:
                collect.cancel()
                local.cancel()
                await asyncio.gather(local, return_exceptions=True)
        finally:
            for task in (session, collect):
                task.cancel()
            await asyncio.gather(session, collect, return_exceptions=True)

    async def _run(self, source):
        self.t0 = time.perf_counter()

        async def prepare():
            await self.r.prime()
            return await self.r.preview()

        preparing = asyncio.create_task(prepare())
        try:
            await self._connect(source, preparing)
        finally:
            preparing.cancel()
            await asyncio.gather(preparing, return_exceptions=True)

    async def _connect(self, source, preparing):
        async with online(self.key) as ws:
            view = await preparing
            self.wire = Wire(ws)
            options = VirtualTurn.options_for(self.r)
            if getattr(self.r, "model_led", False):
                from .session_reasoning import PRINCIPLES, context

                pointer_mode = (
                    "system" if getattr(self.r, "system_pointer", False) is True else "background"
                )
                view = {
                    **view,
                    "pointer_mode": pointer_mode,
                    "recent": context(self.r),
                    "now": time.strftime("%Y-%m-%d %H:%M:%S"),
                }
                summarize = getattr(getattr(self.r, "memory", None), "task_brief", None)
                if callable(summarize):
                    brief = summarize()
                    if isinstance(brief, dict) and brief:
                        view["task_context"] = brief
                options = {
                    **options,
                    "instructions": PRINCIPLES
                    + "\n持续结合音频与实时画面判断目标，包括在上一次动作后用户的最新补充。旧屏幕和历史消息不能授权新动作。"
                    "已绑定目标窗口时画面即为该窗口（坐标 0..1000 对应窗口左上到右下）；未绑定时画面为整个桌面，可直接选窗口或点击目标区域。"
                    "工具返回含刷新后的屏幕和控件信息。",
                }
                if realtime_mode(self.r):
                    options["instructions"] += (
                        "\n表格原行登记文字或金额必须用 write_row，行列从 1 开始。姓名保持原文，金额写数字；禁止用绘图或创建新文件代替写数据。"
                    )
                    options["tools"] = realtime_tools(options["tools"])
                    options["instructions"] += (
                        "\n先使用当前控件编号。点击坐标时只用 point 参数。用户问数字、状态或名称时，finish 的 summary 必须直接包含用户要的实际数字、状态或名称，不可只说已打开。"
                    )
                    options["instructions"] += (
                        "\n你负责连续执行。每次只发一个函数调用，收到工具结果后，无需等待用户继续说话，"
                        "结合最新画面和返回的控件执行下一步。不能用口述代替调用。"
                        "answer 仅用于没有进行任何操作的问答。完成操作后即使用户问的是状态，"
                        "也必须调用 finish(summary,evidence)，summary 写实际答案，evidence 写画面上的具体结果。"
                    )
            await self.wire.send("session.create", **session_config(view, **options))
            await self.wire.wait_for("session.created", 10)
            self.player.open()
            self.running = True
            self.ready.set()
            self.notify("live", "实时音视频已连接")
            tasks = [
                asyncio.create_task(self.receive()),
                asyncio.create_task(self.video()),
                asyncio.create_task(self.audio(source)),
            ]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                self.running = False
                self.ear.clear()
                for timer in self._grace.values():
                    timer.cancel()
                self._grace.clear()
                self.player.close()
                if self.r.turn and self.r.turn is self.turn and self.r.busy:
                    self._mark_interrupt("voice_session_closed")
                    self.r.stop(False)
                for task in tasks + list(self.pending):
                    task.cancel()
                await asyncio.gather(*tasks, *list(self.pending), return_exceptions=True)
                self.meter(0)
                with contextlib.suppress(Exception):
                    await self.wire.send("input_audio_mute.commit")
                    await self.wire.close()
