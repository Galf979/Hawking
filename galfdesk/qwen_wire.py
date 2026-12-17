"""Bailian native Realtime WebSocket. No provider retries, redirects or message logs."""

import asyncio
import base64
import json
import logging
import time
from contextlib import asynccontextmanager

from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus, WebSocketException

from .qwen_config import endpoint, load_qwen
from .runtime import ProtocolFailure

VAD = {"type": "server_vad", "threshold": 0.5, "silence_duration_ms": 400}
PCM = {
    "input": {"format": {"type": "pcm", "sample_rate": 16000, "sample_format": "s16le", "channels": 1}}
}
SILENCE = base64.b64encode(bytes(6400)).decode("ascii")
_LOG = logging.Logger("galf.qwen.transport")
_LOG.disabled = True


class _Direct(connect):
    def process_redirect(self, exc):
        # Never send an Authorization header to a second origin.
        return exc


def dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def session(instructions, tools=(), *, voice=False):
    return dict(
        modalities=["text"],
        audio=PCM,
        instructions=instructions,
        tools=list(tools),
        turn_detection=VAD if voice else None,
        input_audio_transcription={"model": "qwen3-asr-flash-realtime"} if voice else None,
    )


def output(response):
    if not isinstance(response, dict) or response.get("status") != "completed":
        raise ProtocolFailure("千问回复未完整结束，未执行不完整的操作。")
    calls = []
    text = []
    for item in response.get("output") or ():
        if item.get("status", "completed") != "completed":
            raise ProtocolFailure("千问工具响应被打断，已丢弃。")
        if item.get("type") == "function_call":
            if not all(
                isinstance(item.get(k), str) and item[k] for k in ("call_id", "name", "arguments")
            ):
                raise ProtocolFailure("千问工具参数不完整，未执行。")
            calls.append((item["call_id"], item["name"], item["arguments"]))
        elif item.get("type") == "message":
            for part in item.get("content", []):
                if part.get("type") == "text" and isinstance(part.get("text"), str):
                    text.append(part["text"])
    return calls, "".join(text).strip()


class Wire:
    def __init__(self, socket, voice=False):
        self.socket = socket
        self.voice = voice
        self.writer = asyncio.Lock()
        self.consumed = set()
        self.images = 0
        self.audio_packets = 0

    async def send(self, kind, **fields):
        await self.socket.send(dumps(dict(type=kind, **fields)))

    async def receive(self):
        msg = json.loads(await self.socket.recv())
        if msg.get("type") == "error":
            error = msg.get("error") or {}
            detail = str(error.get("message", "")).lower() if isinstance(error, dict) else ""
            if any(
                term in detail for term in ("quota", "balance", "arrear", "rate limit", "insufficient")
            ):
                raise ProtocolFailure("百炼额度不足或触发限流。没有切换其他服务。")
            if "audio buffer" in detail:
                raise ProtocolFailure("千问未接受音视频缓冲区，未重复操作。")
            raise ProtocolFailure("千问实时服务返回错误，本轮未重放。")
        return msg

    async def expect(self, kind):
        async with asyncio.timeout(10):
            for _ in range(256):
                event = await self.receive()
                if event.get("type") == kind:
                    return event
        raise ProtocolFailure("千问未返回预期事件。")

    async def decision(self):
        async with asyncio.timeout(15):
            created = (await self.expect("response.created"))["response"]["id"]
            while True:
                event = await self.receive()
                if event["type"] == "response.done" and event["response"]["id"] == created:
                    return event["response"]

    async def message(self, text):
        await self.send(
            "conversation.item.create",
            item={"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]},
        )

    async def receipt(self, call_id, body):
        await self.send(
            "conversation.item.create",
            item={"type": "function_call_output", "call_id": call_id, "output": dumps(body)},
        )

    async def image(self, jpeg):
        await self.send("input_image_buffer.append", image=base64.b64encode(jpeg).decode("ascii"))
        self.images += 1

    async def commit_image(self, jpeg):
        """An image is committed with audio, not an input_image in a text item.
        Serialize this short exchange with the mic writer. It queues live PCM locally.
        """
        if jpeg:
            if self.voice:
                await self.send("session.update", session={"turn_detection": None})
            await self.send("input_audio_buffer.append", audio=SILENCE)
            await self.image(jpeg)
            await self.send("input_audio_buffer.commit")
            if self.voice:
                await self.send("session.update", session={"turn_detection": VAD})


@asynccontextmanager
async def online(config, key=None, *, voice=False):
    key = key or load_qwen()
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        raise ProtocolFailure("请先在本机配置百炼 API Key。")
    try:
        url = endpoint()
    except ValueError as exc:
        raise ProtocolFailure("请配置北京百炼业务空间 DASHSCOPE_WORKSPACE_ID。") from exc
    try:
        async with _Direct(
            url,
            additional_headers={"Authorization": "Bearer " + key},
            logger=_LOG,
            open_timeout=9,
            close_timeout=0.5,
            compression=None,
            max_size=4 * 1024 * 1024,
        ) as ws:
            wire = Wire(ws, voice)
            await wire.expect("session.created")
            await wire.send("session.update", session=config)
            await wire.expect("session.updated")
            yield wire
    except InvalidStatus as exc:
        status = exc.response.status_code
        raise ProtocolFailure(f"百炼握手失败 HTTP {status}，请核对北京空间、密钥和模型权限。") from None
    except (WebSocketException, OSError, ValueError) as exc:
        if isinstance(exc, TimeoutError):
            raise ProtocolFailure("千问实时服务响应超时，未自动重发。") from None
        raise ProtocolFailure("千问实时连接中断或协议异常，未切换其他模型。") from None


async def request_json(system, payload, jpeg, limit, seconds):
    """Read-only subrequests (e.g. scope or a drawing design) use the same Qwen model."""
    from .diagnostics import record_model

    start = time.perf_counter()
    try:
        async with asyncio.timeout(seconds + 1):
            async with online(session(system + "\n仅返回一个 JSON 对象。")) as wire:
                await wire.commit_image(jpeg)
                await wire.message(dumps(payload))
                await wire.send("response.create")
                calls, text = output(await wire.decision())
                if calls or not text or len(text) > max(limit * 10, 2048):
                    raise ProtocolFailure("千问未给出有效的结构化结果。")
                if text.startswith("```"):
                    text = text.split("\n", 1)[-1].rstrip("`").strip()
                result = json.loads(text)
                if not isinstance(result, dict):
                    raise ProtocolFailure("千问未返回所需对象。")
                return result
    finally:
        record_model((time.perf_counter() - start) * 1000)
