"""Native Qwen Realtime for keyboard and duplex speech, with one live response owner."""

import asyncio
import base64
import time
from collections import deque
from dataclasses import dataclass, field

from . import live
from . import qwen_tasks as tasks
from . import qwen_wire as protocol
from .claim_guard import interruption_kind
from .contract import contains_key
from .media import CHUNK
from .runtime import ProtocolFailure
from .seed import precise_sleep
from .virtual import VirtualTurn


class QwenText:
    def __init__(self, text):
        self.goal = self.transcript = text

    async def run(self, turn, audio):
        turn.transcript = self.goal
        turn.end_input = time.perf_counter()
        if live.stop_request(self.goal):
            turn.result = {"mode": "stop", "summary": "已停止当前任务"}
            return
        if contains_key(self.goal):
            raise ProtocolFailure("不能将密钥作为桌面指令。")
        cfg = protocol.session(tasks.instructions(turn), turn.model_options["tools"])
        async with protocol.online(cfg) as wire:
            self.wire = wire
            view = await tasks.capture(turn)
            await wire.commit_image(view.jpeg)
            await wire.message(self.goal)
            await wire.send("response.create")
            await tasks.execute(turn, wire, self, view)

    async def next(self, turn):
        return await self.wire.decision()

    async def ack(self, turn, calls, body):
        for cid, _, _ in calls:
            turn.check()
            await self.wire.receipt(cid, body)

    async def advance(self, turn, calls, body, view):
        await self.ack(turn, calls, body)
        await self.wire.commit_image(view.jpeg)
        if not calls:
            await self.wire.message(
                "继续当前指令，只调用工具。刚才的答复无法核实。" + protocol.dumps(body)
            )
        turn.check()
        await self.wire.send("response.create")


@dataclass(eq=False)
class Utterance:
    item: str
    epoch: int
    view: tasks.View = field(default_factory=tasks.View)
    responses: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=2))
    submitted: bool = False
    closed: bool = False
    final_at: float = 0.0
    ended: bool = False
    assigned: bool = False
    parts: dict = field(default_factory=dict)
    started: float = field(default_factory=time.perf_counter)
    ended_at: float = 0.0
    generation: int | None = None

    def __post_init__(self):
        self.parts[self.item] = None


class QwenSpeech:
    def __init__(self, channel, owner, text):
        self.live = channel
        self.q = owner
        self.transcript = text

    async def run(self, turn, audio):
        turn.asr_final_at = self.q.final_at
        turn.transcript = self.transcript
        turn.end_input = self.q.final_at
        try:
            await tasks.execute(turn, self.live.wire, self, self.q.view)
        finally:
            self.q.closed = True

    async def next(self, turn):
        self.live.guard(turn, self.q)
        try:
            async with asyncio.timeout(15):
                response = await self.q.responses.get()
        except TimeoutError:
            raise ProtocolFailure("等待千问动作超时，没有重复派发。") from None
        self.live.guard(turn, self.q)
        return response

    async def _ack(self, turn, calls, body):
        for cid, _, _ in calls:
            self.live.guard(turn, self.q)
            await self.live.wire.receipt(cid, body)

    async def ack(self, turn, calls, body):
        async with self.live.wire.writer:
            await self._ack(turn, calls, body)

    async def advance(self, turn, calls, body, view):
        channel = self.live
        await turn.runtime.before_action(turn)
        async with channel.wire.writer:
            self.live.guard(turn, self.q)
            await self._ack(turn, calls, body)
            await channel.wire.commit_image(view.jpeg)
            if view.jpeg:
                channel.last_frame = view
            if not calls:
                await channel.wire.message("只继续用户当前任务，核对最新回执。" + protocol.dumps(body))
            self.live.guard(turn, self.q)
            channel.expect(self.q)
            await channel.wire.send("response.create")


class QwenDuplex:
    """One receiver owns the response map. Audio, frame producer and desktop run independently."""

    def __init__(self, runtime, key, notify, meter=lambda _: None):
        self.r = runtime
        self.key = key
        self.notify = notify
        self.meter = meter
        self.running = False
        self.ready = asyncio.Event()
        self.audio_ready = asyncio.Event()
        self.wire = None
        self.current = None
        self.owner = None
        self.epoch = 0
        self.pending = deque()
        self.active = {}
        self.done_ids = deque(maxlen=256)
        self.audio_ids = deque(maxlen=256)
        self.last_frame = tasks.View()
        self.last_caption = None
        self.paused_until = 0
        self.parallel_frames = 0

    @property
    def images(self):
        return self.wire.images if self.wire else 0

    @property
    def audio_packets(self):
        return self.wire.audio_packets if self.wire else 0

    def unpause(self):
        if self.paused_until and self.r.hold_until == self.paused_until:
            self.r.hold_until = 0
        self.paused_until = 0

    def invalidate(self):
        from .speaker_gate import flush

        flush()
        self.epoch += 1
        for owner in (self.owner, self.current):
            if owner:
                owner.closed = True
        self.owner = self.current = None
        self.unpause()

    def guard(self, turn, owner):
        turn.check()
        if not self.running or owner.closed or owner is not self.owner or owner.epoch != self.epoch:
            raise asyncio.CancelledError

    def check_expiry(self):
        q = self.current
        if not q or q.submitted or q.closed:
            return
        now = time.perf_counter()
        if (q.ended_at and now - q.ended_at > 6) or now - q.started > 45:
            self.invalidate()
            if self.r.busy:
                self.r.stop(False)
            self.notify("error", "未能对齐本轮语音和模型回复，已丢弃过期动作。")

    def expect(self, owner):
        if len(self.pending) >= 16:
            raise ProtocolFailure("千问会话响应积压，已停止本次连接。")
        self.pending.append(owner)

    def ready_to_start(self, q):
        if q.ended and q.assigned and all(v is not None for v in q.parts.values()):
            self.accept(q, "".join(q.parts.values()).strip())

    def accept(self, q, text):
        if q.closed or q.submitted or self.current is not q:
            return
        q.submitted = True
        q.final_at = q.final_at or time.perf_counter()
        self.unpause()
        if (
            not live.meaningful(text, model_led=True)
            or contains_key(text)
            or (not live.stop_request(text) and live.echo(self.r, text))
            or (
                self.last_caption
                and self.last_caption[0] == live.words(text)
                and time.perf_counter() - self.last_caption[1] < 1.6
                and not live.stop_request(text)
            )
        ):
            q.closed = True
            self.notify("caption_clear", "")
            return
        self.notify("caption", text)
        self.last_caption = (live.words(text), q.final_at)
        old = getattr(self.r, "turn", None)
        if live.stop_request(text):
            if old and self.r.busy:
                old.interrupt_reason = "voice_stop"
            self.invalidate()
            self.r.stop(False)
            self.notify("stopped", "已停止当前任务，继续聆听")
            return
        if self.r.busy and self.r.check_progress(text) is True:
            q.closed = True
            return
        if self.owner:
            self.owner.closed = True
        if old and self.r.busy:
            old.interrupt_reason = interruption_kind(text)
        self.owner = q
        self.r.start(None, QwenSpeech(self, q, text))
        q.generation = self.r.generation

    async def event(self, msg):
        kind = msg.get("type", "")
        item = msg.get("item_id")
        if kind == "input_audio_buffer.speech_started" and item:
            if item in self.audio_ids:
                return
            self.audio_ids.append(item)
            # Server VAD may split a single request at punctuation, with one
            # response for several item IDs. Merge only before a response starts.
            q = self.current
            if (
                q
                and not (q.assigned or q.submitted or q.closed)
                and time.perf_counter() - q.started < 25
                and len(q.parts) < 14
            ):
                q.item = item
                q.parts[item] = None
                q.ended = False
                q.ended_at = 0
            else:
                if q and not q.submitted:
                    q.closed = True
                self.current = Utterance(item, self.epoch, self.last_frame)
            if self.r.busy:
                self.paused_until = time.monotonic() + 30
                self.r.hold_until = self.paused_until
            self.notify("speech", "")
            return
        if kind == "response.created":
            rid = (msg.get("response") or {}).get("id")
            if not rid or rid in self.active or rid in self.done_ids:
                return
            if not self.pending:
                return
            owner = self.pending.popleft()
            if owner.closed or owner.epoch != self.epoch or not owner.ended:
                return
            self.active[rid] = owner
            owner.assigned = True
            self.ready_to_start(owner)
            return
        if kind == "response.done":
            body = msg.get("response", {})
            rid = body.get("id")
            owner = self.active.pop(rid, None)
            if rid:
                self.done_ids.append(rid)
            if not owner or owner.closed or owner.epoch != self.epoch:
                return
            if owner.responses.full():
                raise ProtocolFailure("工具响应重复，已停止。")
            owner.responses.put_nowait(body)
            return
        # Silence used to commit a visual observation is not a user turn.
        q = self.current
        if not q or item not in q.parts or q.closed or q.epoch != self.epoch:
            return
        if kind == "input_audio_buffer.speech_stopped":
            if item == q.item and not q.ended:
                q.ended = True
                q.ended_at = time.perf_counter()
                q.view = self.last_frame
                if q not in self.pending:
                    self.expect(q)
        elif kind == "conversation.item.input_audio_transcription.delta" and not q.submitted:
            text = msg.get("text") or msg.get("delta") or msg.get("stash") or ""
            if item != q.item or q.parts[item] is not None:
                return
            if isinstance(text, str):
                text = "".join(v for v in q.parts.values() if v) + text
            if (
                isinstance(text, str)
                and text
                and not contains_key(text)
                and not live.echo(self.r, text, partial=True)
            ):
                self.notify("partial", text)
        elif kind == "conversation.item.input_audio_transcription.completed":
            text = msg.get("transcript")
            if q.submitted or q.parts[item] is not None:
                return
            text = text.strip() if isinstance(text, str) else ""
            q.parts[item] = text
            q.final_at = time.perf_counter()
            if live.stop_request(text):
                self.accept(q, text)
            else:
                self.ready_to_start(q)
        elif kind == "conversation.item.input_audio_transcription.failed":
            q.closed = True
            self.unpause()
            self.notify("caption_clear", "")

    async def receive(self):
        while self.running:
            await self.event(await self.wire.receive())

    async def audio(self, source):
        deadline = time.perf_counter()
        async for packet in source:
            if not self.running or not self.r.armed:
                return
            if len(packet) != CHUNK:
                raise ProtocolFailure("千问需要单声道 16 kHz PCM。")
            await precise_sleep(deadline - time.perf_counter())
            deadline = max(time.perf_counter() + 0.014, deadline + 0.020)
            async with self.wire.writer:
                await self.wire.send(
                    "input_audio_buffer.append", audio=base64.b64encode(packet).decode("ascii")
                )
                self.wire.audio_packets += 1
                self.audio_ready.set()

    async def video(self):
        await self.audio_ready.wait()
        last = 0.0
        while self.running and self.r.armed:
            self.check_expiry()
            candidate = self.r.turn if self.r.busy else None
            try:
                if not candidate:
                    if self.r.screen.desktop is not None and self.r.screen.allowed is None:
                        foreground = self.r.io.foreground()
                        if (
                            foreground
                            and foreground not in self.r.screen.excluded
                            and foreground != self.r.io.target
                        ):
                            await self.r.prime()
                    candidate = VirtualTurn(self.r, self.r.generation)
                    h = self.r.io.target
                    candidate.target = candidate.allowed(h) if h else None
                    if candidate.target:
                        candidate.rectangle = self.r.screen.rect
                frame = await tasks.capture(candidate)
                if not frame.jpeg:
                    self.last_frame = tasks.View()
                if frame.jpeg and (
                    frame.window != self.last_frame.window
                    or frame.jpeg != self.last_frame.jpeg
                    or time.perf_counter() - last >= 2.0
                ):
                    async with self.wire.writer:
                        candidate.check()
                        await self.wire.image(frame.jpeg)
                        self.last_frame = frame
                        last = time.perf_counter()
                        if self.r.busy:
                            self.parallel_frames += 1
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
            except (OSError, ValueError, RuntimeError, ProtocolFailure):
                self.last_frame = tasks.View()
            await asyncio.sleep(0.92)

    async def run(self, source=None):
        if not self.r.qwen_only or not self.r.armed:
            raise ProtocolFailure("请先选择千问模式。")
        await self.r.prime()
        preview = VirtualTurn(self.r, self.r.generation)
        preview.snapshot = await preview.observe()
        cfg = protocol.session(tasks.instructions(preview), preview.model_options["tools"], voice=True)
        async with protocol.online(cfg, self.key, voice=True) as wire:
            self.wire = wire
            self.running = True
            self.ready.set()
            self.notify("live", "千问实时语音已连接")
            async with self.r.feed.active():
                jobs = [
                    asyncio.create_task(coro)
                    for coro in (
                        self.receive(),
                        self.audio(
                            source if source is not None else live.microphone(self.meter, self.notify)
                        ),
                        self.video(),
                    )
                ]
                try:
                    done, _ = await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
                    for job in done:
                        job.result()
                finally:
                    self.running = False
                    if self.owner and self.r.busy and self.owner.generation == self.r.generation:
                        self.r.stop(False)
                    self.invalidate()
                    for job in jobs:
                        job.cancel()
                    await asyncio.gather(*jobs, return_exceptions=True)
                    self.meter(0)
