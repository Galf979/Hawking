"""No monitor setting is changed. Synthetic mixed-DPI layouts exercise the real conversions."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import displays
from galfdesk.native import NativeDesktop
from galfdesk.virtual import VirtualRuntime, VirtualTurn


def layout(v=9):
    return displays.build(
        (
            displays.Display(4, (-1920, 80, 0, 1160), (-1920, 80, 0, 1120), 1.5, (-1920, 80)),
            displays.Display(5, (0, 0, 2560, 1600), (0, 0, 2560, 1540), 1.25, (0, 0), True),
            displays.Display(6, (2560, -360, 6400, 1800), (2560, -360, 6400, 1720), 2, (2560, -360)),
        ),
        v,
    )


def test_cache_scope_and_gaps(monkeypatch):
    data = layout()
    monkeypatch.setattr(displays, "_layout", data)
    assert NativeDesktop.virtual_rect() == (-1920, -360, 8320, 2160)
    assert data.at(-1, 79) is None and data.at(-1, 80).handle == 4
    assert data.at(2559, 350) is data.primary
    assert data.at(2560, 350).handle == 6 and not data.at(6400, 400)
    assert data.at(0, -1) is None
    assert data.for_rect((2450, 200, 550, 400)).scale == 2
    assert data.for_rect((-2500, -1200, 50, 50)) is None
    assert data.primary.to_qt(2560, 1600) == (2048, 1280)
    assert data.primary.to_qt(2560, 1540) == (2048, 1232)


@pytest.mark.parametrize(
    "which,pt",
    [(4, (-1820, 125)), (4, (-200, 970)), (5, (1354, 607)), (6, (2600, -179)), (6, (5531, 1678))],
)
def test_origins_do_not_scale_with_dpr(which, pt):
    d = layout().by_handle(which)
    assert all(abs(a - b) <= 1 for a, b in zip(d.physical(*d.to_qt(*pt)), pt, strict=True))


def test_change_evicts_old_generation_even_for_identical_resolution(monkeypatch):
    monkeypatch.setattr(displays, "_layout", layout())
    monkeypatch.setattr(displays, "_changing", False)
    watcher = NS(changed=Mock())
    assert displays.usable(9)
    displays.DisplayWatch.publish(watcher, None)
    assert not displays.usable(0) and not displays.usable(9)
    displays.DisplayWatch.publish(watcher, layout(10))
    assert not displays.usable(9) and displays.usable(10)


@pytest.mark.asyncio
async def test_old_click_does_not_reach_target_after_display_change(monkeypatch):
    monkeypatch.setattr(displays, "_layout", layout())
    monkeypatch.setattr(displays, "_changing", False)
    io = NS(target=101, click=Mock(), move=Mock(), drag=Mock(), close=Mock())
    io.click.__name__ = "click"

    def switch(*args):
        monkeypatch.setattr(displays, "_layout", layout(10))
        return 0

    r = VirtualRuntime(Mock(), None, Mock(), native=io, allowed={101: 10}, pointer=switch)
    r.armed = True
    t = VirtualTurn(r, r.generation)
    try:
        with pytest.raises(ValueError, match="重新观察"):
            await r.inject(t, io.click, 309, 144, focus=101)
        io.click.assert_not_called()
    finally:
        await r.shutdown()


@pytest.mark.asyncio
async def test_plain_question_uses_no_screen_or_tool(monkeypatch):
    r = VirtualRuntime(Mock(), None, Mock(), allowed={})
    r.armed = True
    r.leave_panel = AsyncMock(side_effect=AssertionError())
    answer = AsyncMock(return_value={"answer": "你好！"})
    monkeypatch.setattr("galfdesk.planner.request_json", answer)
    try:
        await r.start(None, text="你好，你是谁？")
        assert r.last == {"mode": "answer", "summary": "你好！"}
        assert answer.await_args.args[2] is None
        r.leave_panel.assert_not_awaited()
    finally:
        await r.shutdown()
