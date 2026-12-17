"""Clock-driven pointer tests. Hit tests are synthetic and no desktop pixels are captured."""

from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication

from galfdesk import ghost

ANCHOR = (360, 34)
TARGET = (820, 320)
HWND = 73


@pytest.fixture
def overlay(monkeypatch):
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    state = SimpleNamespace(time=130.0, owner=lambda x, y: HWND, positions=[])
    monkeypatch.setattr(ghost.displays, "current", lambda: None)
    monkeypatch.setattr(ghost, "_physical", nullcontext)
    monkeypatch.setattr(ghost, "time", SimpleNamespace(perf_counter=lambda: state.time))
    monkeypatch.setattr(ghost.NativeDesktop, "window_at", lambda x, y: state.owner(x, y))
    monkeypatch.setattr(ghost.NativeDesktop, "window_rect", lambda h: (700, 210, 240, 220))
    pointer = ghost.Ghost()
    pointer._managed = False
    monkeypatch.setattr(pointer, "_anchor", lambda: ANCHOR)
    monkeypatch.setattr(pointer, "show", lambda: None)

    def position(x, y):
        state.positions.append((x, y))
        return True

    monkeypatch.setattr(pointer, "_locate", position)

    def tick(delta):
        state.time += delta
        pointer._tick()

    state.tick = tick
    try:
        yield pointer, state
    finally:
        pointer.hide()
        pointer.close()
        pointer.deleteLater()


def test_hold_then_delayed_fade(overlay):
    pointer, state = overlay
    pointer.hold(True)
    assert pointer._pos == ANCHOR
    pointer.aim(*TARGET, "click", HWND)
    state.tick(0.06)
    assert ANCHOR[0] < pointer._pos[0] < TARGET[0]
    state.tick(0.061)
    assert pointer._pos == TARGET
    state.tick(31)
    pointer.hold(True)
    assert pointer._timer.isActive() and pointer._opacity == 1 and pointer._pos == TARGET
    pointer.hold(False)
    state.tick(1.6)
    assert pointer._opacity == 1
    pointer.hold(False)
    state.tick(0.25)
    assert 0 < pointer._opacity < 1
    state.tick(0.17)
    assert pointer._pos is None and not pointer._timer.isActive()


def test_occluded_target_docks_then_returns(overlay):
    pointer, state = overlay
    pointer.hold(True)
    pointer.aim(*TARGET, "write", HWND)
    state.tick(0.2)
    state.owner = lambda x, y: HWND if x > 910 else 9
    state.tick(0.1)
    assert pointer._docked and pointer._pos[0] > 910
    assert state.owner(*pointer._pos) == HWND
    state.owner = lambda x, y: 9
    state.tick(0.1)
    assert pointer._docked and pointer._pos == ANCHOR
    state.owner = lambda x, y: HWND
    state.tick(0.1)
    assert not pointer._docked
    state.tick(0.06)
    assert ANCHOR[0] < pointer._pos[0] < TARGET[0]
    state.tick(0.061)
    assert pointer._pos == TARGET


def test_fully_hidden_or_lost_window_has_no_click_tip(overlay, monkeypatch):
    pointer, state = overlay
    state.owner = lambda x, y: 0

    def gone(_):
        raise ValueError("window unavailable")

    monkeypatch.setattr(ghost.NativeDesktop, "window_rect", gone)
    pointer.aim(*TARGET, "click", HWND)
    state.tick(0.21)
    assert pointer._docked and pointer._pos == ANCHOR
    state.tick(2)
    assert not pointer._timer.isActive()


def test_constant_speed_trace_and_new_target(overlay):
    pointer, state = overlay
    pointer.hold(True)
    flight = pointer.trace([(100, 100), (100, 100), (200, 100), (200, 400)], hwnd=HWND, duration=1.0)
    state.tick(flight)
    assert pointer._pos == (100, 100)
    state.tick(0.25)
    assert pointer._pos == (200, 100)
    state.tick(0.5)
    assert pointer._pos == (200, 300)
    pointer.aim(-500, 90, "click", HWND)
    assert pointer._start == pytest.approx((200, 300))
    state.tick(0.2)
    assert pointer._pos == (-500, 90)
    pointer.hide()
    assert pointer._pos is None and not pointer._path and not pointer._timer.isActive()


def test_stroke_on_one_point_and_interruption(overlay):
    pointer, state = overlay
    pointer.trace([])
    assert not pointer._timer.isActive()
    pointer.trace([TARGET, TARGET], hwnd=HWND, duration=1)
    state.tick(0.13)
    assert pointer._pos == TARGET
    pointer.hold(True)
    state.tick(4)
    assert pointer._timer.isActive()
    pointer.hide()
    assert not pointer._held and not pointer._timer.isActive()


def test_no_focus_or_input_routing(overlay):
    pointer, _ = overlay
    assert pointer.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus
    assert pointer.windowFlags() & Qt.WindowType.WindowTransparentForInput
    assert pointer.focusPolicy() == Qt.FocusPolicy.NoFocus
    assert pointer.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    assert pointer.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    assert ghost._STYLES & ghost.wc.WS_EX_NOACTIVATE and ghost._STYLES & ghost.wc.WS_EX_TRANSPARENT
    if pointer._native:
        style = ghost.win32gui.GetWindowLong(int(pointer.winId()), ghost.wc.GWL_EXSTYLE)
        assert style & ghost._STYLES == ghost._STYLES


def test_variable_travel_and_deduplicated_destination(overlay):
    pointer, state = overlay
    pointer.hold(True)
    assert pointer.aim(*ANCHOR, "click", HWND) == 0
    near = pointer.aim(380, 34, "move", HWND)
    assert 0.016 < near < 0.045
    state.tick(0.05)
    far = pointer.aim(4000, 100, "move", HWND)
    assert near < far <= 0.115
    state.tick(0.04)
    assert pointer.aim(4000, 100, "click", HWND) == pytest.approx(far - 0.04)
    state.tick(far)
    assert pointer._pos == (4000, 100)
    assert pointer.aim(4000, 100, "click", HWND) == 0
    assert ghost.flight_seconds(200, 2.0) == ghost.flight_seconds(100, 1.0)


def test_retarget_between_rendered_frames_preserves_motion(overlay):
    pointer, state = overlay
    pointer.aim(680, 34, "move", HWND)
    state.tick(0.015)
    state.time += 0.007
    x, y = pointer._sample(0.022)
    vx = (x - pointer._sample(0.021)[0]) / 0.001
    assert x > pointer._pos[0]
    travel = pointer.aim(1320, 34, "move", HWND)
    assert pointer._start == pytest.approx((x, y))
    assert pointer._tangent[0] / travel == pytest.approx(vx, rel=0.04)
    state.tick(travel + 0.05)
    assert pointer._pos == (1320, 34)
    assert pointer._timer.interval() > ghost._ACTIVE_MS


def _image(scale, phase, trail=()):
    image = QImage(168, 168, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    image.setDevicePixelRatio(scale)
    p = QPainter(image)
    ghost.draw_pointer(p, QPointF(52 / scale, 64 / scale), phase, "click", trail=trail)
    p.end()
    return image


@pytest.mark.parametrize("scale", [1.0, 1.25, 1.5, 1.75, 2.0, 3.0])
def test_hotspot_and_footprint_across_dpi(scale):
    idle = _image(scale, -1)
    assert idle == _image(scale, -1, [QPointF(5, 8)])
    down = _image(scale, 0.066)
    assert idle != down
    for image in (idle, down):
        assert image.pixelColor(52, 64).alpha() > 180
        solid = image.createAlphaMask()
        assert not solid.isNull()
        for x, y in [(10, 64), (52, 18), (52, round(64 + 24 * scale)), (round(52 + 20 * scale), 64)]:
            assert image.pixelColor(x, y).alpha() == 0


def test_short_click_survives_a_same_pixel_followup_with_no_wait(overlay):
    pointer, state = overlay
    pointer.hold(True)
    assert pointer.aim(*ANCHOR, "click", HWND) == 0.0
    assert ghost._tap_weight(pointer._tap_phase) > 0.6
    assert _image(1.25, 0) != _image(1.25, -1)
    state.tick(0.002)
    assert pointer.aim(*ANCHOR, "move", HWND) == 0.0
    assert ghost._tap_weight(pointer._tap_phase) > 0.6
    state.tick(0.023)
    assert pointer.aim(*ANCHOR, "write", HWND) == 0.0
    assert ghost._tap_weight(pointer._tap_phase) == pytest.approx(1.0)
    state.tick(0.15)
    assert ghost._tap_weight(pointer._tap_phase) == 0
    assert pointer._pos == ANCHOR


def test_sharp_turn_does_not_bow_into_neighbouring_targets(overlay):
    pointer, state = overlay
    duration = pointer.aim(1250, 34, "move", HWND)
    state.tick(duration * 0.4)
    x, y = pointer._precise
    second = pointer.aim(round(x), 720, "move", HWND)
    assert pointer._start == pytest.approx((x, y))
    for k in range(1, 20):
        px, py = pointer._sample(k * second / 20)
        assert abs(x - px) < 3.6 * pointer.devicePixelRatioF()
        assert y <= py <= 720
    state.tick(second)
    assert pointer._pos == (round(x), 720)


def test_covering_a_target_glides_to_dock_and_cancels_click(overlay):
    pointer, state = overlay
    duration = pointer.aim(*TARGET, "click", HWND)
    state.tick(duration + 0.01)
    assert ghost._tap_weight(pointer._tap_phase) > 0
    state.owner = lambda x, y: HWND if x > 910 else 9
    state.tick(0.007)
    assert pointer._docked and TARGET[0] <= pointer._pos[0] < 910
    assert ghost._tap_weight(pointer._tap_phase) == 0
    state.tick(0.12)
    assert pointer._pos[0] > 910
    state.owner = lambda x, y: HWND
    state.tick(0.008)
    state.tick(0.14)
    assert not pointer._docked and pointer._pos == TARGET
    assert ghost._tap_weight(pointer._tap_phase) == 0


def test_fractional_motion_at_125_percent_retains_quarter_pixel_steps():
    centers = []
    for step in range(5):
        img = QImage(64, 64, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)
        img.setDevicePixelRatio(1.25)
        p = QPainter(img)
        ghost.draw_pointer(p, QPointF((11 + 0.25 * step) / 1.25, 12 / 1.25))
        p.end()
        cols = [sum(img.pixelColor(x, y).alpha() for y in range(6, 46)) for x in range(42)]
        centers.append(sum(n * a for n, a in enumerate(cols)) / sum(cols))
    assert [b - a for a, b in zip(centers[:-1], centers[1:], strict=True)] == pytest.approx(
        [0.25] * 4, abs=0.025
    )


def test_edge_flip_hysteresis(overlay, monkeypatch):
    pointer, _ = overlay
    pointer._native = True
    monkeypatch.setattr(ghost.win32gui, "SetWindowPos", lambda *args: None)
    monkeypatch.setattr(ghost.win32api, "MonitorFromPoint", lambda *args: 1)
    monkeypatch.setattr(ghost.win32api, "GetMonitorInfo", lambda _: {"Monitor": (0, 0, 1440, 900)})
    monkeypatch.setattr(pointer, "devicePixelRatioF", lambda: 1.25)
    monkeypatch.setattr(pointer, "winId", lambda: 91)
    for gap, orientation in [(12, 1), (6, -1), (8, -1), (7, -1), (14, -1), (19, 1)]:
        assert ghost.Ghost._locate(pointer, 1440 - gap, 900 - gap)
        assert (pointer._flip_x, pointer._flip_y) == (orientation, orientation)
    pointer._native = False


@pytest.fixture
def screens(overlay, monkeypatch):
    pointer, state = overlay
    primary = ghost.displays.Display(1, (0, 0, 1920, 1080), (0, 48, 1920, 1080), 1.25, (0, 0), True)
    other = ghost.displays.Display(2, (-2560, 180, 0, 1620), (-2560, 180, 0, 1580), 1.5, (-2560, 180))
    state.screens = (primary, other)
    state.layout = ghost.displays.build(state.screens, 19)
    monkeypatch.setattr(ghost.displays, "current", lambda: state.layout)

    def no_probe(*args):
        pytest.fail("cached monitor layout must not be replaced by per-frame probing")

    monkeypatch.setattr(ghost.win32api, "MonitorFromPoint", no_probe)
    monkeypatch.setattr(ghost.win32api, "GetMonitorInfo", no_probe)
    monkeypatch.setattr(ghost.win32api, "EnumDisplayMonitors", no_probe)
    monkeypatch.setattr(ghost.QApplication, "topLevelWidgets", lambda: [])
    monkeypatch.setattr(ghost.win32gui, "SetWindowPos", lambda *args: state.positions.append(args))
    monkeypatch.setattr(pointer, "devicePixelRatioF", lambda: 1.25)
    monkeypatch.setattr(pointer, "winId", lambda: 42)
    pointer._native = True
    pointer._refresh_layout()
    yield pointer, state
    pointer._native = False


def test_cached_work_area_and_island_on_negative_screen(screens, monkeypatch):
    pointer, _ = screens
    assert ghost.Ghost._anchor(pointer) == (960 + round(211 * 1.25), 48 + round(34 * 1.25))
    island = SimpleNamespace(
        metaObject=lambda: SimpleNamespace(className=lambda: "Island"),
        isVisible=lambda: True,
        winId=lambda: 992,
    )
    monkeypatch.setattr(ghost.QApplication, "topLevelWidgets", lambda: [island])
    monkeypatch.setattr(ghost.win32gui, "GetWindowRect", lambda h: (-1940, 200, -1560, 286))
    assert ghost.Ghost._anchor(pointer) == (-1560 + 18, 200 + 48)


def test_cross_monitor_location_uses_the_tip_display_during_qt_lag(screens):
    pointer, state = screens
    for x, y, dpr in [(0, 210, 1.25), (-1, 210, 1.5), (-2400, 300, 1.5), (75, 420, 1.25)]:
        assert ghost.Ghost._locate(pointer, x, y)
        hwnd, _, left, top, w, h, flags = state.positions[-1]
        assert hwnd == 42 and flags & ghost.wc.SWP_NOACTIVATE
        assert (left, top) == (x - round(ghost._TIP * dpr), y - round(ghost._TIP * dpr))
        if dpr != pointer.devicePixelRatioF():
            assert (w, h) == (round(2 * ghost._TIP * dpr),) * 2 and not flags & ghost.wc.SWP_NOSIZE
        else:
            assert flags & ghost.wc.SWP_NOSIZE
        pointer._precise = (x + 0.25, y - 0.25)
        tip, scale = pointer._hotspot(left + 1, top - 1, pointer.devicePixelRatioF())
        assert scale * pointer.devicePixelRatioF() == pytest.approx(dpr)
        assert (tip.x() * 1.25 + left + 1, tip.y() * 1.25 + top - 1) == pytest.approx(pointer._precise)
    old = len(state.positions)
    assert not ghost.Ghost._locate(pointer, -2, 70)
    assert len(state.positions) == old


def test_display_revision_clears_pending_click_and_stops_the_old_trace(screens):
    pointer, state = screens
    point = (-75, 350)
    pointer.hold(True)
    delay = pointer.aim(*point, "click", HWND)
    assert delay == pytest.approx(ghost.flight_seconds(ghost.math.dist(ANCHOR, point), 1.5))
    state.tick(0.01)
    assert pointer._tap_at is not None
    state.layout = ghost.displays.build(state.screens, 20)
    state.tick(0.01)
    assert pointer._pos is None and pointer._tap_at is None and not pointer._timer.isActive()
    pointer.trace([point, (-460, 720)], hwnd=HWND)
    assert pointer._start == ANCHOR
    state.layout = None
    state.tick(0.02)
    assert not pointer._path and pointer._display is None
    assert not ghost.Ghost._locate(pointer, *point)
    assert pointer.aim(*point, "click", HWND) == 0 and not pointer._timer.isActive()
    state.layout = ghost.displays.build(state.screens, 21)
    assert pointer.aim(*TARGET, "move", HWND) > 0
    assert pointer._start == ANCHOR
