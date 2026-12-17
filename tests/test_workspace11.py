"""Isolated workspace receipts. No native windows, global input or network."""

import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import planner, window_ops, workspace
from galfdesk.runtime import Call
from galfdesk.virtual import VirtualRuntime, VirtualTurn


@pytest.mark.parametrize(
    "missing,other,visible,scoped,ok",
    [
        (0, 0, True, False, True),
        (1, 0, True, False, False),
        (0, 1, True, False, False),
        (0, 0, False, False, False),
        (0, 0, True, True, False),
    ],
)
def test_verify_original_set_and_surface(missing, other, visible, scoped, ok):
    report = workspace.Report(4, 4 - missing, other, missing, visible, scoped)
    assert report.verified == ok
    assert ("已显示桌面" in report.summary()) == ok


def test_generation_change_between_windows(monkeypatch):
    dispatched = []
    monkeypatch.setattr(workspace, "_same", lambda io, ident: True)
    monkeypatch.setattr(workspace.gui, "IsIconic", lambda h: False)
    monkeypatch.setattr(workspace, "_minimize", lambda h, a: dispatched.append((h, a)))
    with pytest.raises(InterruptedError):
        workspace._send_once(None, {17: 1, 18: 2}, lambda: bool(dispatched))
    assert dispatched == [(17, workspace.C.SW_MINIMIZE)]


def test_moved_or_already_minimized_windows_do_not_receive_messages(monkeypatch):
    send = Mock()
    monkeypatch.setattr(workspace, "_same", lambda io, ident: ident != 1)
    monkeypatch.setattr(workspace.gui, "IsIconic", lambda h: h == 18)
    monkeypatch.setattr(workspace, "_minimize", send)
    workspace._send_once(None, {17: 1, 18: 2, 19: 3}, lambda: False)
    send.assert_called_once_with(19, workspace.C.SW_MINIMIZE)


@pytest.mark.asyncio
async def test_never_retry_with_newly_appeared_window(monkeypatch):
    initial = {17: object()}
    unexpected = workspace.Report(1, 1, 1, 0, False, False)
    monkeypatch.setattr(workspace, "inventory", Mock(return_value=(initial, 0)))
    monkeypatch.setattr(workspace, "_send_once", Mock())
    monkeypatch.setattr(workspace, "_read", Mock(return_value=unexpected))
    r = NS(armed=True, screen=NS(allowed=None, excluded=set()), io=object(), before_action=AsyncMock())
    t = NS(runtime=r, first_action=None, check=Mock())
    assert await workspace.reveal(t) == unexpected
    assert workspace._send_once.call_count == 1
    assert workspace._send_once.call_args.args[1] == initial


@pytest.mark.asyncio
@pytest.mark.parametrize("complete", [True, False])
async def test_real_scope_required_before_workspace_success(monkeypatch, complete):
    r = VirtualRuntime(Mock(), None, Mock(), allowed={}, model_led=True)
    r.armed = True
    t = VirtualTurn(r, r.generation, text="显示桌面，不关闭任何软件")
    monkeypatch.setattr(workspace, "authorize", AsyncMock(return_value=True))
    rep = workspace.Report(3, 3, 0 if complete else 1, 0, complete, False)
    monkeypatch.setattr(workspace, "reveal", AsyncMock(return_value=rep))
    t.observe = AsyncMock(return_value={"desktop_result": rep.facts()})
    try:
        reply = await t.apply([Call("all", "show_desktop", json.dumps({"after": "finish"}))])
        assert t.result["mode"] == ("desktop" if complete else "stop")
        if complete:
            assert t.verification_method == "native" and reply["observation"]["effect"] == "confirmed"
        else:
            assert reply["verified"] is False and "未收起" in t.result["summary"]
        assert workspace.reveal.await_count == 1
    finally:
        await r.shutdown()


@pytest.mark.asyncio
async def test_limited_goal_blocks_global_action(monkeypatch):
    r = VirtualRuntime(Mock(), None, Mock(), model_led=True)
    r.armed = True
    t = VirtualTurn(r, r.generation, text="只收起右边那个")
    monkeypatch.setattr(planner, "request_json", AsyncMock(return_value={"scope": "subset"}))
    monkeypatch.setattr(workspace, "reveal", AsyncMock())
    t.observe = AsyncMock(return_value={})
    try:
        reply = await t.apply([Call("global", "show_desktop", "{}")])
        assert not reply["ok"] and reply.get("replan")
        workspace.reveal.assert_not_awaited()
        assert "show_desktop" in t.control.rejected
    finally:
        await r.shutdown()


@pytest.mark.asyncio
async def test_unknown_name_requires_observed_id_no_repeat(monkeypatch):
    r = VirtualRuntime(Mock(), None, Mock(), model_led=True, allowed={})
    r.armed = True
    t = VirtualTurn(r, r.generation, text="把左边的程序最小化")
    t.resolve_target = AsyncMock(side_effect=ValueError("未识别的应用"))
    t.observe = AsyncMock(return_value={})
    win = {"hwnd": 35, "pid": 733, "exe": "Example.exe", "title": "窗口"}
    t.windows = {9: win}
    monkeypatch.setattr(r.io,"window_info",Mock(return_value=win))
    monkeypatch.setattr(window_ops, "select_observed", AsyncMock(return_value=win))
    monkeypatch.setattr(window_ops, "set_window_state", AsyncMock(return_value=win))
    try:
        for n in (1, 2):
            a = await t.apply([Call(str(n), "window_state", '{"app":"Example","action":"minimize"}')])
            assert not a["ok"]
        assert t.resolve_target.await_count == 1
        reply = await t.apply([Call("3", "window_state", '{"window":9,"action":"minimize"}')])
        assert reply["ok"]
        assert t.state_window == win
        window_ops.set_window_state.assert_awaited_once()
    finally:
        await r.shutdown()
