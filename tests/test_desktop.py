"""Offline desktop policy and scheduling tests. No physical input or real screenshot."""

import asyncio
import json
import os

import numpy as np
import pytest
import pytest_asyncio

from galfdesk import accessibility
from galfdesk.desktop import DesktopRuntime, DesktopTurn, application, parse
from galfdesk.desktop_screen import DesktopScreen, normal, point
from galfdesk.runtime import Call, ProtocolFailure
from galfdesk.seed import session_config


def call(name, **args):
    return Call("001", name, json.dumps(args, ensure_ascii=False))


class Local:
    def __init__(self):
        self.hwnd = 123
        self.hit = 123
        self.title = "无标题"
        self.io = []
        self.element = {"name": "输入框", "x": 66, "y": 88, "role": "edit"}
        self.exe = "notepad.exe"
        self.hook = None

    def virtual_rect(self):
        return (-1100, 0, 3700, 1600)

    def start_monitor(self, hook):
        self.hook = hook

    def close(self):
        self.hook = None

    def window_at(self, x, y):
        return self.hit

    def window_rect(self, h):
        return (0, 0, 720, 510)

    def window_info(self, h):
        return {"pid": os.getpid() + 700, "hwnd": h, "exe": self.exe, "title": self.title}

    def foreground(self):
        return self.hwnd

    def windows(self):
        return [self.window_info(123)]

    def activate(self, h):
        self.hwnd = h
        return True

    def click(self, *args):
        self.io.append(("click", args))

    def type_text(self, s):
        self.io.append(("input", s))

    def press(self, key):
        self.io.append(("press", key))

    def drag(self, *args):
        self.io.append(("drag", args))

    def move(self, *args):
        self.io.append(("move", args))


@pytest_asyncio.fixture
async def turn(monkeypatch):
    io = Local()

    async def allow(_):
        return True

    async def image(_):
        return np.zeros((20, 20, 3), np.uint8)

    r = DesktopRuntime(lambda *_: None, allow, lambda: None, native=io)
    r.arm()
    monkeypatch.setattr(accessibility, "controls", lambda *args: [io.element.copy()])
    monkeypatch.setattr(accessibility, "password_focused", lambda: False)
    monkeypatch.setattr(r.screen, "region", image)
    t = DesktopTurn(r, r.generation)
    r.turn = t
    await t.prepare()
    yield t
    await r.shutdown()


@pytest.mark.parametrize(
    "command",
    [
        call("shell", command="anything"),
        call("click_point", x=-10, y=20),
        call("click_point", x=True, y=43),
        call("click_control", id=2, hwnd=2),
        call("click_point", x=504, y=1001),
        call("write_text", text="abc\n"),
        call("write_text", text="sk-" + "a" * 24),
        call("press", keys="win+r"),
        call("press", keys="ALT+F4"),
        call("scroll", steps=0),
        call("scroll", x=4, steps=-5),
    ],
)
def test_malformed_input_rejected(command):
    with pytest.raises(ValueError):
        parse(command)


def test_virtual_coordinates():
    rect = (-1600, -900, 4160, 2500)
    assert point(rect, 0, 0) == (-1600, -900)
    assert point(rect, 1000, 1000) == (2559, 1599)
    assert normal(rect, *point(rect, 370, 409)) == (370, 409)


def test_app_not_an_arbitrary_command():
    assert application("记事本").name == "notepad.exe"
    with pytest.raises(ValueError):
        application("C:\\Other\\app.exe --flag")


@pytest.mark.asyncio
async def test_desktop_excludes_sandbox_tools(turn):
    cfg = session_config(turn.snapshot, "操作新窗口", **turn.model_options)["session"]
    assert "论文计划" not in cfg["instructions"]
    assert "focus_window" in {t["name"] for t in cfg["tools"]}
    assert "rename_selected" not in {t["name"] for t in cfg["tools"]}


@pytest.mark.asyncio
async def test_default_requires_control_review(turn):
    r = turn.runtime
    requests = []

    async def reject(message):
        requests.append(message)
        return False

    r.approve = reject
    with pytest.raises(ProtocolFailure):
        await turn.run_action("write_text", {"id": 1, "text": "hello"})
    assert requests and "hello" in requests[0] and not r.io.io


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["window", "cover", "control", "pixel"])
async def test_stale_approval_cannot_click(turn, kind):
    r = turn.runtime

    async def change(message):
        if kind == "window":
            r.io.title = "切换其他文档"
        if kind == "cover":
            r.io.hit = 981
        if kind == "control":
            r.io.element["x"] += 1
        if kind == "pixel":

            async def new(_):
                return np.full((20, 20, 3), 155, np.uint8)

            r.screen.region = new
        return True

    r.approve = change
    with pytest.raises(ValueError):
        await turn.run_action("click_control", {"id": 1})
    assert not r.io.io


@pytest.mark.asyncio
async def test_send_and_return_still_need_consent(turn):
    r = turn.runtime
    r.autonomous = True
    r.io.element.update(name="发送", role="button")
    await turn.observe()

    async def reject(message):
        return False

    r.approve = reject
    with pytest.raises(ProtocolFailure):
        await turn.run_action("click_control", {"id": 1})
    with pytest.raises(ProtocolFailure):
        await turn.run_action("press", {"keys": "enter"})
    assert not r.io.io


@pytest.mark.asyncio
async def test_password_and_shell_blocked(turn, monkeypatch):
    r = turn.runtime
    monkeypatch.setattr(accessibility, "password_focused", lambda: True)
    with pytest.raises(ProtocolFailure):
        await turn.run_action("write_text", {"text": "hello"})
    r.io.exe = "powershell.exe"
    assert not turn.allowed(123)
    r.io.exe = "keepass.exe"
    assert not turn.allowed(123)
    assert not r.io.io


@pytest.mark.asyncio
async def test_no_replay_after_input(turn):
    r = turn.runtime
    await turn.apply([call("write_text", text="中文 42", id=1)])
    assert r.io.io == [("click", (66, 88)), ("input", "中文 42")]
    with pytest.raises(ProtocolFailure):
        await turn.apply([call("write_text", text="中文 42", id=1)])
    assert len(r.io.io) == 2


@pytest.mark.asyncio
async def test_physical_takeover_cancels_queued_action(turn):
    r = turn.runtime
    r.io.hook("mouse")
    with pytest.raises(asyncio.CancelledError):
        await r.inject(turn, r.io.press, "enter")
    assert not r.io.io


@pytest.mark.asyncio
async def test_escape_disarm_even_during_approval(turn):
    r = turn.runtime
    stopped = asyncio.Event()
    r.emergency = stopped.set
    turn.approving = True
    r.io.hook("escape")
    await asyncio.wait_for(stopped.wait(), 1)
    assert not r.armed and r.fence.is_set()


@pytest.mark.asyncio
async def test_sealed_capture_never_falls_back_to_desktop(monkeypatch):
    import galfdesk.desktop_screen as ds

    device = Local()
    s = DesktopScreen(device, set(), {123: os.getpid() + 700})
    monkeypatch.setattr(ds.mss, "MSS", lambda: pytest.fail("never capture other apps"))
    monkeypatch.setattr(ds, "window_pixels", lambda h: (0, 0, np.ones((40, 50, 3), np.uint8)))
    try:
        f = await s.get()
        assert f.source == "隔离验收"
        s.allowed[123] = -1
        with pytest.raises(ProtocolFailure):
            await s.get(0)
    finally:
        await s.close()
