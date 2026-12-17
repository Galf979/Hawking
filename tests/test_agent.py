"""Offline tests: no credentials or network beyond the private loopback server."""

import asyncio
import base64
import json
import time

import numpy as np
import pytest
from PySide6.QtWidgets import QApplication

from galfdesk.config import auth_headers, problem
from galfdesk.contract import INITIAL, MODULES, NEW_TITLE, ORIGINAL, validate
from galfdesk.demo import start_demo
from galfdesk.media import CHUNK, Screen, SpeechGate, owned_pixels
from galfdesk.panel import Takeover
from galfdesk.player import Player, State
from galfdesk.runtime import Call, ProtocolFailure, Runtime, Turn
from galfdesk.sandbox import Sandbox
from galfdesk.seed import Session, Stats, Wire


@pytest.fixture(scope="session")
def app():
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.fixture
def runtime(app):
    area = Sandbox()
    area.resize(570, 610)
    area.show()
    app.processEvents()
    screen = Screen(area)
    r = Runtime(area, screen, lambda *a: None, delay=0.005, grace=0.14)
    yield r
    screen.close()
    area.close()
    app.processEvents()


def call(n, name, **kwargs):
    return Call(str(n), name, json.dumps(kwargs))


@pytest.mark.parametrize(
    "tool,data",
    [
        ("shell", {}),
        ("click", {"target": "desktop"}),
        ("press", {"key": "alt+f4", "target": "search"}),
        ("type_text", {"text": "abc\n", "target": "title"}),
        ("type_text", {"text": "a" * 61, "target": "title"}),
        ("type_text", {"text": "sk-" + "a" * 15, "target": "search"}),
        ("click_at", {"x": 1001, "y": 15}),
        ("click_at", {"x": True, "y": 25}),
        ("scroll", {"steps": 0}),
        ("scroll", {"steps": 1, "window": "outside"}),
        ("finish", {"mode": "rename", "module": "module_3"}),
        ("rename_selected", {"module": "module_6", "text": "something"}),
    ],
)
def test_boundary(tool, data):
    with pytest.raises(ValueError):
        validate(tool, json.dumps(data))


def test_credentials():
    assert problem("sk-sp-" + "a" * 15)
    assert problem("x" * 18 + "\n")
    assert problem("http://other.example")
    assert tuple(auth_headers("a" * 22)) == ("X-Api-Key",)
    pair = auth_headers("0000000000:" + "b" * 22)
    assert "X-Api-Key" not in pair and pair["X-Api-Resource-Id"] == "volc.speech.dialog"


def test_playback_not_driven_by_asr():
    p = Player(audible=True)
    p.handle({"type": "response.created", "response_id": "a"})
    p.handle({"type": "response.output_audio.delta", "delta": base64.b64encode(bytes(960)).decode()})
    p.handle({"type": "conversation.item.input_audio_transcription.completed", "text": "改口"})
    assert p.state == State.SPEAKING and len(p.buffer) == 960
    p.handle({"type": "response.canceled", "response_id": "a"})
    assert p.state == State.LISTENING and not p.buffer
    p.handle({"type": "response.output_audio.delta", "delta": "AAE="})
    assert not p.buffer
    p.handle({"type": "response.created", "response_id": "b"})
    p.handle({"type": "response.done", "response_id": "b"})
    assert p.state == State.LISTENING


def test_stillness_and_motion():
    g = Takeover()
    assert not any(g.moved(i % 4, 2, 1 + i * 0.01) for i in range(60))
    assert not g.moved(110, 40, 2.2)
    assert g.moved(150, 35, 2.24)


def test_silence_is_not_speech():
    gate = SpeechGate()
    assert all(gate.process(bytes(CHUNK))[0] == "idle" for _ in range(100))
    with pytest.raises(ValueError):
        gate.process(b"bad")


def test_own_surface_only(runtime):
    screen = runtime.screen

    class Cover:
        def grab(self, coords):
            return np.zeros((140, 180, 4), dtype=np.uint8)

        def close(self):
            pass

    screen.reader = Cover()
    pixels = owned_pixels(runtime.area)
    f = screen.process(pixels, {"left": 0, "width": 180, "height": 140, "top": 0})
    assert f.source == "窗口渲染"
    assert len(f.jpeg) < 110000 and f.jpeg[:2] == b"\xff\xd8"
    assert screen.process(pixels, {}).serial == f.serial
    runtime.area.search.setText("论文计划")
    assert screen.process(owned_pixels(runtime.area), {}).serial > f.serial


@pytest.mark.asyncio
async def test_rename_through_loopback(runtime, monkeypatch):
    app = QApplication.instance()
    # The simulated peer sleeps while planning. Measure the actual outbound wire,
    # not when the receiver eventually drains its queue.
    sent = []
    send = Wire.send

    async def timed_send(self, kind, **fields):
        await send(self, kind, **fields)
        if kind == "input_image_buffer.append":
            sent.append(time.perf_counter())

    monkeypatch.setattr(Wire, "send", timed_send)
    # Keep the scenario running through two distinct 500 ms video slots, even on fast hosts.
    done, peer = start_demo(runtime, pause=0.11, pcm=bytes(CHUNK * 30))
    while not done.done():
        app.processEvents()
        await asyncio.sleep(0.01)
    await done
    assert not runtime.error
    assert runtime.last == {
        "mode": "rename",
        "module": "module_3",
        "title": NEW_TITLE,
        "steps": 7,
        "writes": 1,
    }
    assert peer.closed and len(peer.answers) == 7 and all(peer.answers)
    assert len(peer.packets) == 30 and len(peer.frames) >= 2
    assert len(sent) == len(peer.frames)
    assert min(np.diff(sent)) >= 0.5
    assert 0.016 < np.mean(np.diff(peer.packets)) < 0.026
    assert runtime.area.titles == dict(
        zip(MODULES, INITIAL[:2] + [NEW_TITLE] + INITIAL[3:], strict=True)
    )


@pytest.mark.asyncio
async def test_barge_in_before_save(runtime):
    old, peer = start_demo(runtime, pause=0.02)
    async with asyncio.timeout(4):
        while not runtime.turn.pending:
            QApplication.processEvents()
            assert not old.done(), runtime.error
            await asyncio.sleep(0.004)
    obsolete = runtime.turn
    assert runtime.area.title.text() == NEW_TITLE and runtime.area.writes == 0
    new, second = start_demo(runtime, True, pause=0.01)
    assert runtime.area.title.text() == ORIGINAL
    with pytest.raises(asyncio.CancelledError):
        await obsolete.apply([call(91, "click", target="save")])
    await asyncio.gather(old, new, return_exceptions=True)
    assert runtime.last["mode"] == "select" and runtime.area.writes == 0
    assert runtime.area.selected == "module_3" and runtime.area.titles["module_3"] == ORIGINAL
    assert peer.canceled and peer.closed and second.closed


@pytest.mark.asyncio
async def test_cancel_in_shortcut(runtime):
    area = runtime.area
    area.open_paper()
    area.select(2)
    QApplication.processEvents()
    t = Turn(runtime, 0)
    task = asyncio.create_task(t.apply([call(1, "rename_selected", module="module_3", text="新标题")]))
    async with asyncio.timeout(1):
        await t.pending_event.wait()
    runtime.stop()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert area.writes == 0 and area.title.text() == ORIGINAL


@pytest.mark.asyncio
async def test_no_retry_after_generation_change(runtime):
    t = Turn(runtime, 0)
    runtime.stop()
    runtime.fence.clear()
    with pytest.raises(asyncio.CancelledError):
        await t.apply([call(1, "type_text", target="search", text="废弃")])
    assert runtime.area.search.text() == ""


@pytest.mark.asyncio
async def test_invalid_duplicate_and_changed_window(runtime):
    t = Turn(runtime, 0)
    runtime.area.search.setText("用户的修订")
    c = call(1, "type_text", target="search", text="模型的旧指令")
    assert not (await t.apply([c]))["ok"]
    assert runtime.area.search.text() == "用户的修订"
    with pytest.raises(ProtocolFailure):
        await t.apply([c])
    assert not (await t.apply([call(2, "click", target="paper")]))["ok"]
    assert not (await t.apply([call(3, "click_at", x=0, y=0)]))["ok"]
    with pytest.raises(ProtocolFailure):
        await t.apply([call(4, "scroll", steps=9000)])


@pytest.mark.asyncio
async def test_no_change_and_no_batch(runtime):
    t = Turn(runtime, 0)
    assert not (await t.apply([call(1, "click", target="find"), call(2, "click", target="paper")]))[
        "ok"
    ]
    assert runtime.area.page == "library"
    assert (await t.apply([call(3, "click", target="search")]))["ok"]
    assert not (await t.apply([call(4, "click", target="search")]))["ok"]


@pytest.mark.asyncio
async def test_finish_requires_actual_readback(runtime):
    area = runtime.area
    area.open_paper()
    area.select(2)
    QApplication.processEvents()
    t = Turn(runtime, 0)
    assert not (
        await t.apply([call(1, "finish", mode="rename", module="module_3", expected_title=NEW_TITLE)])
    )["ok"]
    assert not (await t.apply([call(2, "finish", mode="select", module="module_4")]))["ok"]
    assert t.result is None
    assert (await t.apply([call(3, "finish", mode="select", module="module_3")]))["ok"]


def test_keyboard_and_scroll(runtime):
    area = runtime.area
    area.execute("type_text", {"target": "search", "text": "论文计划"})
    area.execute("press", {"target": "search", "key": "enter"})
    QApplication.processEvents()
    area.execute("click", {"target": "paper"})
    area.listing.setFixedHeight(170)
    QApplication.processEvents()
    area.execute("scroll", {"steps": 2})
    assert area.listing.verticalScrollBar().value() > 0
    area.execute("scroll", {"steps": -3})
    assert area.listing.verticalScrollBar().value() == 0
    assert "module_3" in area.centers()
    area.execute("click", {"target": "module_3"})
    area.execute("type_text", {"target": "title", "text": "重写"})
    area.execute("press", {"target": "title", "key": "escape"})
    assert area.title.text() == ORIGINAL


@pytest.mark.asyncio
async def test_server_cancel_fences_delayed_tool(runtime):
    class FakeWire:
        def __init__(self):
            self.events = asyncio.Queue()

        async def receive(self):
            return await self.events.get()

        async def send(self, *a, **k):
            pytest.fail("stale output sent")

    w = FakeWire()
    t = Turn(runtime, 0)
    session = Session(w, t, Stats(), False)
    t.end_input = time.perf_counter()
    session.sent_input.set()
    await w.events.put({"type": "response.created", "response_id": "r"})
    await w.events.put(
        {
            "type": "response.function_call_arguments.done",
            "response_id": "r",
            "items": [{"call_id": "a", "name": "click", "arguments": '{"target":"find"}'}],
        }
    )
    await w.events.put({"type": "response.canceled", "response_id": "r"})
    with pytest.raises(ProtocolFailure):
        await session.receive()
    await asyncio.sleep(0.03)
    assert runtime.fence.is_set() and runtime.area.page == "library"


@pytest.mark.asyncio
async def test_disconnect_does_not_replay(runtime):
    class Closed:
        async def run(self, turn, source):
            await turn.apply([call(1, "type_text", target="search", text="论文计划")])
            raise OSError("socket closed")

    await runtime.start(None, Closed())
    assert runtime.error and not runtime.last
    assert len(runtime.turn.seen) == 1
    assert runtime.area.writes == 0
