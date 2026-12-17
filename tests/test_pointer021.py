"""Synthetic windows, UIA locators, button state and gesture clock. No desktop I/O."""

import json
from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from test_physical_pointer121 import END, START, TARGET, WIN
from test_physical_pointer121 import scene as scene

from galfdesk import background, desktop
from galfdesk import physical_pointer as p
from galfdesk import pointer_events as pe
from galfdesk import screen_input as si
from galfdesk.runtime import Call


def parse(**data):
    return desktop.parse(
        Call("id", "pointer_gesture", json.dumps(data)), {"pointer_gesture": pe.TOOL["parameters"]}
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"action": "down", "x": 0, "y": 0},
        {"action": "up"},
        {"action": "drag", "path": "only text"},
        {"action": "drag", "x": 10, "end_x": 20, "end_y": 20},
        {"action": "select", "path": "0,0 25,25"},
        {"action": "select", "x": 0, "y": 0, "end_x": 1, "end_y": 2, "button": "middle"},
        {"action": "hold", "x": 1, "y": 1, "duration_ms": 1801},
        {"action": "hold", "x": 1, "y": 1, "duration_ms": True},
        {"action": "move", "x": 999, "y": -1},
        {"action": "click", "x": True, "y": 1},
        {"action": "click", "x": 50, "y": 50, "button": "leftdown"},
        {"action": "click", "x": 50, "y": 50, "modifiers": "win"},
        {"action": "click", "x": 50, "y": 50, "modifiers": "ctrl+alt"},
        {"action": "drag", "x": 50, "y": 50, "end_x": 50, "end_y": 50},
        {"action": "drag", "path": "0,0 1001,100"},
        {"action": "drag", "path": "0,0 0,0"},
        {"action": "drag", "path": "1,2 " * 49},
        {"action": "hover", "x": 30, "y": 40, "window": 2},
        {"action": "relative", "dx": -50, "dy": 0, "x": 5, "y": 3},
        {"action": "relative", "dx": 0, "dy": 0},
        {"action": "relative", "dx": 32768, "dy": 0},
        {"action": "scroll", "steps": 0},
        {"action": "hscroll", "steps": -21},
        {"action": "scroll", "steps": 5, "x": 1},
        {"action": "scroll", "steps": 1, "button": "middle"},
        {"action": "click", "x": 1, "y": 10, "destination_window": 37},
    ],
)
def test_reject_invalid_and_unscoped_parameters(kwargs):
    with pytest.raises(ValueError):
        parse(**kwargs)


@pytest.fixture
def actor(monkeypatch):
    win = dict(WIN)
    runtime = NS(
        system_pointer=True,
        armed=True,
        io=NS(foreground=lambda: win["hwnd"], window_at=lambda x, y: win["hwnd"]),
    )
    t = NS(
        runtime=runtime,
        rectangle=(-400, 20, 1001, 1001),
        target=win,
        check=Mock(),
        dispatch_check=Mock(),
        identity=Mock(),
        hit=Mock(),
        confirm=AsyncMock(),
    )
    monkeypatch.setattr(si.displays, "current", lambda: None)
    monkeypatch.setattr(pe.native, "_physical", nullcontext)
    monkeypatch.setattr(pe, "win32api", NS(GetCursorPos=lambda: (10, 40)))
    monkeypatch.setattr(si, "perform", AsyncMock())
    return t


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("data", "method", "xy", "options"),
    [
        (dict(action="relative", dx=-80, dy=55), "move", (-70, 95), {"origin": (10, 40)}),
        (dict(action="move", x=0, y=1000), "move", (-400, 1020), {}),
        (dict(action="hover", x=300, y=100, duration_ms=80), "hover", (-100, 120), {"duration_ms": 80}),
        (
            dict(action="hold", x=300, y=100, duration_ms=1250),
            "hold",
            (-100, 120),
            {"duration_ms": 1250},
        ),
        (dict(action="scroll", steps=2), "scroll", (100, 520), {"steps": 2}),
        (dict(action="hscroll", x=25, y=16, steps=-3), "hscroll", (-375, 36), {"steps": -3}),
        (
            dict(action="double", x=100, y=20, button="middle", modifiers="ctrl"),
            "click",
            (-300, 40),
            {"button": "middle", "count": 2, "modifiers": "ctrl"},
        ),
        (
            dict(action="select", x=12, y=20, end_x=100, end_y=800),
            "drag",
            (-388, 40),
            {"end": (-300, 820)},
        ),
        (
            dict(action="drag", path="10,10 100,100 110,25", modifiers="shift"),
            "stroke",
            (-390, 30),
            {"modifiers": "shift", "points": ((-390, 30), (-300, 120), (-290, 45))},
        ),
        (
            dict(action="drag", x=0, y=0, path="400,400", end_x=500, end_y=500),
            "stroke",
            (-400, 20),
            {"points": ((-400, 20), (0, 420), (100, 520))},
        ),
    ],
)
async def test_execute_uses_one_bound_primitive(actor, data, method, xy, options):
    reply = await pe.execute(actor, parse(**data))
    assert "派发" in reply and "完成" not in reply
    actor.confirm.assert_awaited_once()
    si.perform.assert_awaited_once_with(actor, method, xy, **options)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason", ["unbound", "unarmed", "background", "covered", "outside", "revised"]
)
async def test_relative_movement_has_no_side_effect_on_invalid_origin(actor, reason):
    if reason == "unbound":
        actor.target = None
    if reason == "unarmed":
        actor.runtime.armed = False
    if reason == "background":
        actor.runtime.system_pointer = False
    if reason == "covered":
        actor.runtime.io.window_at = lambda *args: 991
    if reason == "revised":
        actor.dispatch_check.side_effect = [None, InterruptedError("changed")]
    with pytest.raises((ValueError, InterruptedError)):
        await pe.execute(
            actor, {"action": "relative", "dx": -600 if reason == "outside" else -5, "dy": 0}
        )
    si.perform.assert_not_awaited()


def test_relative_motion_rejects_pointer_drift(scene):
    with pytest.raises(ValueError, match="偏离"):
        scene.run("move", origin=(START[0] + 1, START[1]))
    assert not scene.moves and not scene.events


@pytest.mark.parametrize("amount", [-3, 4])
def test_horizontal_wheel_has_native_direction(scene, amount):
    scene.run("hscroll", steps=amount)
    assert scene.cursor == TARGET and scene.events == [(0x1000, 120 * amount, False, TARGET)]


def test_hover_does_not_click(scene):
    scene.run("hover", duration_ms=50)
    assert scene.cursor == TARGET and not scene.events


@pytest.fixture
def chord(scene, monkeypatch):
    monkeypatch.setattr(p.native, "_key", lambda key, flags=0: (10000 + key, flags))
    scene.timeline = []

    def log(event):
        flag, val = event
        if flag == "move":
            return
        if flag >= 10000:
            key = flag - 10000
            if val & p.C.KEYEVENTF_KEYUP:
                scene.held.discard(key)
            else:
                scene.held.add(key)
            scene.timeline.append((key, "up" if val else "down"))
        else:
            scene.timeline.append((flag, "mouse"))
            for kind, pair in p.native._BUTTONS.items():
                if flag == pair[0]:
                    scene.held.add(p._BUTTON_KEYS[kind])
                if flag == pair[1]:
                    scene.held.discard(p._BUTTON_KEYS[kind])

    scene.after_emit = log
    return scene


def test_middle_double_click_bracketed_by_modifier_pair(chord):
    chord.run("click", button="middle", count=2, modifiers="ctrl+shift")
    down, up = p.native._BUTTONS["middle"]
    assert chord.timeline == [
        (p.C.VK_CONTROL, "down"),
        (p.C.VK_SHIFT, "down"),
        (down, "mouse"),
        (up, "mouse"),
        (down, "mouse"),
        (up, "mouse"),
        (p.C.VK_SHIFT, "up"),
        (p.C.VK_CONTROL, "up"),
    ]
    assert not chord.held


@pytest.mark.parametrize("kind", ["hold", "stroke", "drag"])
@pytest.mark.parametrize("reason", ["cancel", "cover", "typed", "move"])
def test_partial_gesture_always_releases_in_reverse(chord, kind, reason):
    logged = chord.after_emit
    down, up = p.native._BUTTONS["right"]

    def update(event):
        logged(event)
        if event[0] == down:
            if reason == "cancel":
                chord.abort = True
            if reason == "cover":
                chord.hit = 999
            if reason == "typed":
                chord.held.add(p.C.VK_ESCAPE)
            if reason == "move":
                chord.cursor = (1, 1)

    chord.after_emit = update
    opts = {"drag": {"end": END}, "stroke": {"points": [TARGET, END]}, "hold": {}}[kind]
    with pytest.raises(InterruptedError):
        chord.run(kind, button="right", modifiers="ctrl+shift", duration_ms=75, **opts)
    assert chord.timeline[-3:] == [(up, "mouse"), (p.C.VK_SHIFT, "up"), (p.C.VK_CONTROL, "up")]
    assert chord.held == ({p.C.VK_ESCAPE} if reason == "typed" else set())


def test_cancel_between_modifier_keys_releases_only_owned_input(chord):
    logged = chord.after_emit

    def cancel(ev):
        logged(ev)
        if ev[0] == 10000 + p.C.VK_CONTROL:
            chord.abort = True

    chord.after_emit = cancel
    with pytest.raises(InterruptedError):
        chord.run("click", modifiers="ctrl+shift")
    assert chord.timeline == [(p.C.VK_CONTROL, "down"), (p.C.VK_CONTROL, "up")]
    assert not chord.held


def test_moved_origin_inside_valid_window_is_not_recaptured(chord):
    with pytest.raises(ValueError):
        chord.run("move", origin=END)
    assert not chord.moves and not chord.events


def test_duration_and_polyline_cross_check(chord, monkeypatch):
    clock = NS(now=1.0)

    def sleep(d):
        clock.now += d

    monkeypatch.setattr(p, "time", NS(sleep=sleep))
    monkeypatch.setattr(p, "perf_counter", lambda: clock.now)
    mid = (-600, 350)
    chord.run("stroke", START, points=[START, mid, END], duration_ms=440, modifiers="shift")
    assert mid in chord.moves and chord.moves[-1] == END
    assert clock.now == pytest.approx(1.44, abs=0.001)
    assert not chord.held


@pytest.fixture
def child(monkeypatch):
    state = NS(leaf=255, root=13, pid=99, born=23, valid=True, cls="EmbeddedSurface")
    monkeypatch.setattr(si, "_at", lambda point: state.leaf)
    monkeypatch.setattr(si, "win32process", NS(GetWindowThreadProcessId=lambda h: (73, state.pid)))
    monkeypatch.setattr(
        si,
        "gui",
        NS(
            IsChild=lambda root, leaf: root == state.root,
            GetAncestor=lambda leaf, mode: state.root,
            IsWindowVisible=lambda h: True,
            IsWindowEnabled=lambda h: True,
            GetClassName=lambda h: state.cls,
            GetWindowLong=lambda h, k: p.C.WS_CHILD if k == p.C.GWL_STYLE else 0,
        ),
    )
    monkeypatch.setattr(background, "_birth", lambda pid: state.born)
    monkeypatch.setattr(si.accessibility, "_query", lambda *args: state.valid)
    return state


@pytest.mark.parametrize(
    "reason", ["valid", "owner", "birth", "hidden", "unauthorized", "recycled", "private"]
)
def test_foreign_surface_must_be_pinned_and_reverified(child, reason):
    links = si._EmbeddedHits(WIN, [TARGET])
    links.validate()
    assert not links.host_hit(TARGET)
    if reason == "owner":
        child.pid = 100
    if reason == "birth":
        child.born += 1
    if reason == "hidden":
        child.root = 92
    if reason == "unauthorized":
        child.valid = False
    if reason == "recycled":
        child.leaf += 1
    if reason == "private":
        child.cls = "PasswordWidget"
    if reason == "valid":
        assert links.permits(TARGET, child.pid)
    else:
        with pytest.raises(ValueError):
            links.validate()


def test_embedded_child_cannot_take_over_host_anchor(child, monkeypatch):
    original = child.leaf
    monkeypatch.setattr(si, "_at", lambda pt: original if pt.x == END[0] else WIN["hwnd"])
    monkeypatch.setattr(
        si,
        "win32process",
        NS(GetWindowThreadProcessId=lambda leaf: (9, child.pid if leaf == original else WIN["pid"])),
    )
    hits = si._EmbeddedHits(WIN, [TARGET, END])
    hits.validate()
    monkeypatch.setattr(si, "_at", lambda _: original)
    assert not hits.permits(TARGET, child.pid)
    assert hits.permits(END, child.pid)


def test_bound_hold_observes_clock_and_releases_owned_inputs(chord, monkeypatch):
    timeline = [10.0]

    def sleep(d):
        assert d <= 0.017
        timeline[0] += d

    monkeypatch.setattr(p, "time", NS(sleep=sleep))
    monkeypatch.setattr(p, "perf_counter", lambda: timeline[0])
    chord.run("hold", START, modifiers="alt", button="middle", duration_ms=790)
    down, up = p.native._BUTTONS["middle"]
    assert timeline[0] == pytest.approx(10.79, abs=0.001)
    assert chord.timeline == [
        (p.C.VK_MENU, "down"),
        (down, "mouse"),
        (up, "mouse"),
        (p.C.VK_MENU, "up"),
    ]
    assert not chord.held


def test_error_during_pressed_drag_lifts_button_and_modifier(chord):
    original = chord.device._emit

    def fail_during_motion(*events, release=False):
        if events[0][0] == "move" and p.C.VK_LBUTTON in chord.held:
            raise OSError("simulated delivery failure")
        original(*events, release=release)

    chord.device._emit = fail_during_motion
    with pytest.raises(InterruptedError):
        chord.run("drag", START, end=TARGET, modifiers="ctrl")
    assert chord.timeline[-2:] == [(p.C.MOUSEEVENTF_LEFTUP, "mouse"), (p.C.VK_CONTROL, "up")]
    assert not chord.held
    assert all(evt[2] for evt in chord.events[-2:])


@pytest.mark.parametrize("changed", ["none", "wrong_pid", "wrong_parent", "password", "outside"])
def test_embedded_provider_needs_complete_uia_parent_chain(changed):
    base = NS(CurrentProcessId=14, CurrentIsPassword=False, CurrentClassName="Root")
    node = NS(
        CurrentProcessId=99,
        CurrentIsOffscreen=False,
        CurrentIsEnabled=True,
        CurrentIsPassword=changed == "password",
        CurrentClassName="Doc",
        CurrentBoundingRectangle=NS(left=0, top=0, right=10 if changed == "outside" else 99, bottom=99),
    )
    api = NS(
        ElementFromHandle=lambda _: base,
        CompareElements=lambda x, y: x is y,
        ElementFromPoint=lambda _: node,
        RawViewWalker=NS(GetParentElement=lambda n: None if changed == "wrong_parent" else base),
    )
    assert si._embedded_control(api, NS(), WIN, (51, 43), 98 if changed == "wrong_pid" else 99) == (
        changed == "none"
    )
