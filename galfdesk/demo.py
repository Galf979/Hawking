"""Deterministic loopback peer. No credentials, ASR or model inference in this mode."""

import asyncio
import base64
import contextlib
import json
import time
from dataclasses import dataclass, field

from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from .contract import NEW_TITLE
from .media import CHUNK, prerecorded
from .seed import Seed, dumps


def next_action(view, select_only):
    if view["page"] != "document":
        if view["query"] != "论文计划":
            return "type_text", {"target": "search", "text": "论文计划"}
        if "paper" not in view["controls"]:
            return "click", {"target": "find"}
        return "click", {"target": "paper"}
    if view["selected"] != "module_3":
        if "module_3" not in view["controls"]:
            return "scroll", {"steps": -2 if view["scroll"] else 2}
        x, y = view["controls"]["module_3"]
        return "click_at", {"x": x, "y": y}
    if select_only:
        return "finish", {"mode": "select", "module": "module_3"}
    if view["draft"] != NEW_TITLE:
        return "type_text", {"target": "title", "text": NEW_TITLE}
    if view["titles"]["module_3"] != NEW_TITLE:
        return "click", {"target": "save"}
    return "finish", {"mode": "rename", "module": "module_3", "expected_title": NEW_TITLE}


@dataclass
class Loopback:
    select_only: bool = False
    pause: float = 0.01
    packets: list = field(default_factory=list)
    frames: list = field(default_factory=list)
    answers: list = field(default_factory=list)
    actions: list = field(default_factory=list)
    closed: bool = False
    canceled: bool = False
    error: str = ""

    @contextlib.asynccontextmanager
    async def connect(self):
        async with serve(
            self.handle, "127.0.0.1", 0, compression=None, close_timeout=1, origins=[None]
        ) as server:
            port = server.sockets[0].getsockname()[1]
            async with connect(
                f"ws://127.0.0.1:{port}", proxy=None, compression=None, close_timeout=1
            ) as ws:
                yield ws

    async def handle(self, ws):
        try:
            await self.exchange(ws)
        except ConnectionClosed:
            return
        except Exception as exc:
            self.error = type(exc).__name__
            with contextlib.suppress(ConnectionClosed):
                await ws.send(dumps({"type": "error", "status_code": 40000}))

    async def exchange(self, ws):
        async def emit(t, **fields):
            await ws.send(dumps({"type": t, **fields}))

        async def ask():
            nonlocal current
            await asyncio.sleep(self.pause)
            name, args = next_action(view, self.select_only)
            self.actions.append(name)
            current = f"call_{len(self.actions)}"
            await emit(
                "response.function_call_arguments.done",
                response_id="r1",
                items=[{"call_id": current, "name": name, "arguments": dumps(args)}],
            )

        current = None
        ids = set()
        view = {}
        committed = False
        async for frame in ws:
            msg = json.loads(frame)
            if msg["event_id"] in ids:
                raise ValueError("重复上行事件")
            ids.add(msg["event_id"])
            t = msg["type"]
            if t == "session.create":
                session = msg["session"]
                if (
                    session["model"] != "1.3.0.0"
                    or session["audio"]["input"]["format"] != {"type": "pcm", "rate": 16000}
                    or msg["extension"]["video"] != {"frame_format": "JPEG", "frame_rate": 2}
                    or not all(tool.get("name") and "parameters" in tool for tool in session["tools"])
                ):
                    raise ValueError("会话参数有误")
                view = json.loads(session["instructions"].splitlines()[-1])
                await emit("session.created", session={"id": "loopback"})
            elif t == "input_audio_buffer.append":
                if len(base64.b64decode(msg["audio"], validate=True)) != CHUNK:
                    raise ValueError("音频格式有误")
                self.packets.append(time.perf_counter())
            elif t == "input_image_buffer.append":
                jpg = base64.b64decode(msg["image"], validate=True)
                if not jpg.startswith(b"\xff\xd8") or len(jpg) >= 190000:
                    raise ValueError("图像格式有误")
                self.frames.append(time.perf_counter())
            elif t == "input_audio_buffer.commit":
                committed = True
                await emit("input_audio_buffer.committed")
            elif t == "input_audio_mute.commit":
                if not self.packets or not self.frames or not committed:
                    raise ValueError("音视频未就绪")
                await emit("response.created", response={"id": "r1"})
                await ask()
            elif t == "conversation.item.create":
                (item,) = msg["items"]
                if (
                    item["type"] != "message"
                    or item["role"] != "tool"
                    or item["call_id"] != current
                    or item["content"][0]["type"] != "input_text"
                ):
                    raise ValueError("工具回传未配对")
                result = json.loads(item["content"][0]["text"])
                self.answers.append(result["ok"])
                view = result["view"]
                if self.actions[-1] in ("finish", "stop") and result["ok"]:
                    await emit("response.done", response={"id": "r1"})
                else:
                    await ask()
            elif t == "response.cancel":
                self.canceled = True
                await emit("response.canceled", response_id="r1")
            elif t == "session.close":
                self.closed = True
                await emit("session.closed")
                return
            else:
                raise ValueError("未知事件")


def start_demo(runtime, select=False, *, pause=0.18, pcm=None):
    peer = Loopback(select, pause)
    source = prerecorded(pcm if pcm is not None else bytes(CHUNK * 10))
    return runtime.start(source, Seed(peer=peer)), peer
