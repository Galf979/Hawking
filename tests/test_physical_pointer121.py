"""In-memory pointer simulator. No OS input, screen capture, hooks or application access."""

from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from galfdesk import physical_pointer as p

RECT = (-1000, 0, 1000, 800)
START = (-920, 55)
TARGET = (-450, 300)
END = (-150, 450)
WIN = dict(hwnd=13, pid=14, title="Synthetic", exe="client.exe")


def forbidden(*args, **kw):
    pytest.fail("no OS input, hooks or focus changes allowed in this test")


@pytest.fixture
def scene(monkeypatch):
    state = NS(
        cursor=START,
        window=WIN.copy(),
        front=13,
        owner=14,
        hit=13,
        rect=RECT,
        rev=6,
        held=set(),
        abort=False,
        gap=None,
        moves=[],
        events=[],
        checks=[],
        after_emit=None,
    )
    io = state.io = NS(
        target=13,
        _created=100,
        foreground=lambda: state.front,
        window_rect=lambda _: state.rect,
        window_info=lambda _: state.window.copy(),
        window_at=lambda x, y: state.hit,
        _emit=forbidden,
        activate=forbidden,
        start_monitor=forbidden,
    )

    def identify(win):
        return NS(hwnd=win["hwnd"], pid=win["pid"], exe=win["exe"], created=100)

    def point(x, y):
        if (x, y) == state.gap:
            raise ValueError("gap")
        return ("move", (x, y))

    def emit(*events, release=False):
        for event in events:
            if event[0] == "move":
                state.cursor = event[1]
                state.moves.append(event[1])
            else:
                state.events.append((event[0], event[1], release, state.cursor))
            if state.after_emit:
                state.after_emit(event)

    state.device = NS(
        _point=point, _emit=emit, close=Mock(), start_monitor=forbidden, activate=forbidden
    )
    monkeypatch.setattr(p.native, "NativeDesktop", lambda: state.device)
    monkeypatch.setattr(p.native, "_physical", nullcontext)
    monkeypatch.setattr(p.native, "_mouse", lambda flag, data=0: (flag, data))
    monkeypatch.setattr(p.native, "_send", forbidden)
    monkeypatch.setattr(p.native, "_at", lambda _: 17)
    monkeypatch.setattr(p, "win32process", NS(GetWindowThreadProcessId=lambda _: (15, state.owner)))
    monkeypatch.setattr(
        p,
        "win32api",
        NS(
            GetCursorPos=lambda: state.cursor,
            GetAsyncKeyState=lambda key: 0x8000 if key in state.held else 0,
        ),
    )
    monkeypatch.setattr(
        p, "displays", NS(revision=lambda: state.rev, usable=lambda rev: rev == state.rev)
    )
    monkeypatch.setattr(p.window_ops, "_identify", identify)
    monkeypatch.setattr(p, "time", NS(sleep=Mock()))
    state.check = lambda: state.checks.append(state.cursor)

    def run(action="click", xy=TARGET, **params):
        params.setdefault("cancelled", lambda: state.abort)
        params.setdefault("check", state.check)
        p.perform(io, WIN, RECT, action, xy, **params)

    state.run = run
    return state


@pytest.mark.parametrize(("button", "count"), [("left", 1), ("right", 1), ("left", 2)])
def test_lands_before_click_and_does_not_restore_or_activate(scene, button, count):
    scene.run(button=button, count=count)
    assert scene.cursor == TARGET and len(scene.moves) > 3
    assert scene.moves[-1] == TARGET and scene.moves == sorted(scene.moves)
    assert scene.checks == [START] + [TARGET] * count
    pair = p.native._BUTTONS[button]
    assert scene.events == [(flag, 0, False, TARGET) for flag in pair] * count
    scene.device.close.assert_called_once()


def test_move_and_scroll_use_final_physical_position_and_wheel_convention(scene):
    scene.run("move")
    assert scene.cursor == TARGET and not scene.events
    scene.run("scroll", xy=END, steps=2)
    assert scene.events == [(p.C.MOUSEEVENTF_WHEEL, -240, False, END)]
    assert scene.cursor == END


@pytest.mark.parametrize(
    "bad",
    ["focus", "pid", "title", "geometry", "binding", "birth", "covered", "foreign", "gap", "outside"],
)
def test_unsafe_target_fails_before_motion(scene, bad):
    if bad == "focus":
        scene.front = 44
    elif bad == "pid":
        scene.window["pid"] = 44
    elif bad == "title":
        scene.window["title"] = "Another"
    elif bad == "geometry":
        scene.rect = (-800, 0, 800, 800)
    elif bad == "binding":
        scene.io.target = 44
    elif bad == "birth":
        scene.io._created = 44
    elif bad == "covered":
        scene.hit = 44
    elif bad == "foreign":
        scene.owner = 44
    elif bad == "gap":
        scene.gap = TARGET
    with pytest.raises(ValueError):
        scene.run(xy=(10, 50) if bad == "outside" else TARGET)
    assert not scene.moves and not scene.events


@pytest.mark.parametrize("key", [p.C.VK_SHIFT, p.C.VK_LBUTTON, p.C.VK_ESCAPE, ord("X")])
def test_held_input_never_starts_motion(scene, key):
    scene.held.add(key)
    with pytest.raises(InterruptedError):
        scene.run()
    assert not scene.moves and not scene.events


@pytest.mark.parametrize("reason", ["picture", "focus", "cover", "cancel", "layout", "key", "cursor"])
def test_last_check_cannot_race_a_new_target_or_an_interruption(scene, reason):
    def changed():
        if scene.cursor != TARGET:
            return
        if reason == "picture":
            raise ValueError("stale screenshot")
        if reason == "focus":
            scene.front = 30
        if reason == "cover":
            scene.hit = 33
        if reason == "cancel":
            scene.abort = True
        if reason == "layout":
            scene.rev += 1
        if reason == "key":
            scene.held.add(p.C.VK_ESCAPE)
        if reason == "cursor":
            scene.cursor = (-800, 66)

    with pytest.raises((ValueError, InterruptedError)):
        scene.run(check=changed)
    assert not scene.events
    if reason == "cursor":
        assert scene.cursor == (-800, 66)


def test_user_movement_during_approach_never_recaptured(scene):
    def moved(_):
        scene.cursor = (-757, 71)

    scene.after_emit = moved
    with pytest.raises(ValueError):
        scene.run()
    assert len(scene.moves) == 1 and scene.cursor == (-757, 71) and not scene.events


def test_after_first_click_failure_cannot_be_treated_as_a_safe_retry(scene):
    def covered(event):
        if event[0] == p.C.MOUSEEVENTF_LEFTUP:
            scene.hit = 72

    scene.after_emit = covered
    with pytest.raises(InterruptedError):
        scene.run(count=2)
    assert [e[0] for e in scene.events] == list(p.native._BUTTONS["left"])


def test_drag_preflight_rejects_narrow_overlay_without_mouse_down(scene):
    scene.io.window_at = lambda x, y: 30 if -305 <= x <= -295 else 13
    with pytest.raises(ValueError):
        scene.run("drag", end=END)
    assert not scene.events


@pytest.mark.parametrize("interrupt", [False, True])
def test_drag_releases_only_owned_button_even_when_cancelled(scene, interrupt):
    def after(event):
        if event[0] == p.C.MOUSEEVENTF_LEFTDOWN:
            scene.held.add(p.C.VK_LBUTTON)
        elif event[0] == "move" and interrupt and scene.held:
            scene.abort = True

    scene.after_emit = after
    if interrupt:
        with pytest.raises(InterruptedError):
            scene.run("drag", end=END)
        assert scene.cursor != END
    else:
        scene.run("drag", end=END)
        assert scene.cursor == END
    assert scene.events == [
        (p.C.MOUSEEVENTF_LEFTDOWN, 0, False, TARGET),
        (p.C.MOUSEEVENTF_LEFTUP, 0, True, scene.cursor),
    ]


@pytest.mark.parametrize(
    ("action", "params"),
    [
        ("open", {}),
        ("click", {"count": True}),
        ("drag", {}),
        ("scroll", {"steps": 0}),
        ("move", {"xy": (100, 1.5)}),
        ("click", {"steps": 3}),
    ],
)
def test_invalid_arguments_have_no_effect(scene, action, params):
    with pytest.raises(ValueError):
        scene.run(action, **params)
    assert not scene.moves and not scene.events
