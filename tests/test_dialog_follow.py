"""A modal dialog disables its owner: act in the dialog, then return. Synthetic Win32 state."""

from types import SimpleNamespace as NS

import pytest

from galfdesk import planner, virtual


@pytest.fixture
def desk(monkeypatch):
    state = {"enabled": {10: False, 20: True}, "visible": {10: True, 20: True}, "pid": {10: 7, 20: 7}}
    monkeypatch.setattr(virtual.gui, "IsWindow", lambda h: h in state["visible"])
    monkeypatch.setattr(virtual.gui, "IsWindowEnabled", lambda h: state["enabled"].get(h, False))
    monkeypatch.setattr(virtual.gui, "IsWindowVisible", lambda h: state["visible"].get(h, False))
    monkeypatch.setattr(virtual.gui, "GetWindow", lambda h, kind: 20 if (h, kind) == (10, 6) else 0)
    monkeypatch.setattr(virtual.gui, "GetWindowText", lambda h: {10: "季度营收.xlsx - Excel", 20: "另存为"}[h])
    monkeypatch.setattr(virtual.win32process, "GetWindowThreadProcessId", lambda h: (1, state["pid"][h]))
    bound = []
    io = NS(target=10)

    def bind(h):
        io.target = h
        bound.append(h)

    io.bind = bind
    turn = NS(runtime=NS(io=io), allowed=lambda h: {"hwnd": h}, events=[])
    turn.event = lambda kind, text: turn.events.append(text)
    return turn, state, bound


def test_binds_the_modal_dialog_and_returns_after_it_closes(desk):
    turn, state, bound = desk
    virtual.VirtualTurn._follow_dialog(turn)
    assert bound == [20] and turn.dialog_owner == 10
    del state["visible"][20]  # the dialog closed
    state["enabled"][10] = True
    virtual.VirtualTurn._follow_dialog(turn)
    assert bound == [20, 10] and turn.dialog_owner is None


def test_a_popup_from_another_process_is_ignored(desk):
    turn, state, bound = desk
    state["pid"][20] = 99
    virtual.VirtualTurn._follow_dialog(turn)
    assert bound == []


def test_argument_alias_for_a_single_missing_field():
    schema = {"focus_window": {"properties": {"window": {"type": "integer"}}, "required": ["window"]}}
    fixed = planner._alias_arguments({"name": "focus_window", "arguments": {"window_id": 2}}, schema)
    assert fixed["arguments"] == {"window": 2}
    kept = planner._alias_arguments({"name": "focus_window", "arguments": {"window_id": "2"}}, schema)
    assert kept["arguments"] == {"window_id": "2"}


def test_follows_even_after_the_binding_was_released(desk):
    turn, state, bound = desk
    turn.runtime.io.target = 0
    turn._bound_hwnd = 10
    virtual.VirtualTurn._follow_dialog(turn)
    assert bound == [20] and turn.dialog_owner == 10
