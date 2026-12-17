"""Test only the dispatch boundary. Never touches a real application or pointer."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from galfdesk import screen_input as si
from galfdesk import visual_navigation as nav
from galfdesk.virtual import VirtualRuntime, VirtualTurn


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action,kind,params",
    [
        ("click_point", "click", dict(x=500, y=300)),
        ("click_control", "click", dict(id=1, button="double")),
        ("move", "move", dict(x=45, y=62)),
        ("drag", "drag", dict(x=25, y=210, end_x=310, end_y=400)),
        ("scroll", "scroll", dict(steps=1)),
    ],
)
async def test_visible_mode_routes_input_without_background_click(monkeypatch, action, kind, params):
    r = VirtualRuntime(Mock(), None, Mock(), model_led=True, allowed={}, system_pointer=True)
    r.armed = True
    t = VirtualTurn(r, r.generation)
    t.target = dict(hwnd=15, pid=22)
    t.rectangle = (-1200, 0, 1000, 500)
    t.hit = lambda xy: xy
    t.elements = {1: dict(role="button", x=-900, y=70)}
    t.confirm = AsyncMock()
    r.inject = AsyncMock()
    call = AsyncMock()
    monkeypatch.setattr(si, "perform", call)
    try:
        await t.dispatch_control(action, params)
        call.assert_awaited_once()
        assert call.await_args.args[1] == kind
        r.inject.assert_not_awaited()
        if action == "click_control":
            assert call.await_args.args[2] == (-900, 70) and call.await_args.kwargs["count"] == 2
    finally:
        await r.shutdown()


def test_displaced_target_is_stale_but_same_pixels_are_stable():
    a = np.zeros((42, 70), dtype=np.uint8)
    patch = a.copy()
    patch[:28] = 220
    assert si._different(a, patch)
    assert not si._different(a, a.copy())


@pytest.mark.parametrize("change", ["password", "wrong_pid", "changed_id", "readonly", "ok"])
def test_only_confirmed_same_editor(monkeypatch, change):
    field = NS(
        CurrentProcessId=52 if change != "wrong_pid" else 53,
        CurrentIsPassword=change == "password",
        CurrentIsOffscreen=False,
        CurrentIsEnabled=True,
        CurrentClassName="Edit",
        CurrentControlType=4,
        GetRuntimeId=lambda: (3, 6),
    )
    lib = NS(UIA_EditControlTypeId=4, UIA_ComboBoxControlTypeId=8)
    api = NS(
        GetFocusedElement=lambda: field,
        ElementFromHandle=lambda h: field,
        CompareElements=lambda a, b: a is b,
    )
    win = dict(hwnd=1, pid=52)
    monkeypatch.setattr(
        si.accessibility,
        "_pattern",
        lambda *args: NS(CurrentIsReadOnly=change == "readonly", CurrentValue="Test"),
    )
    if change == "ok":
        assert si._editor(api, lib, win, (3, 6), "Test") == ((3, 6), True)
    else:
        with pytest.raises(ValueError):
            si._editor(api, lib, win, (3, 8) if change == "changed_id" else (3, 6), "Test")


def test_visual_navigation_does_not_admit_disagreement_or_submission():
    rect = (0, 0, 1001, 1001)
    decision = {"label": "导航", "purpose": "navigate", "x": 440, "y": 355}
    assert nav.agrees(decision, (440, 355), rect)
    assert not nav.agrees(decision, (120, 290), rect)
    assert not nav.agrees(dict(decision, label="发送"), (440, 355), rect)
    assert not nav.agrees(dict(decision, purpose="other"), (440, 355), rect)
