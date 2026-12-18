"""Controller integration under a closed, synthetic desktop. No I/O providers."""

import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from galfdesk import planner, turn_view
from galfdesk.feedback import Watch
from galfdesk.runtime import Call
from galfdesk.virtual import VirtualRuntime, VirtualTurn

NOTES = dict(hwnd=11, pid=12, title="资料", exe="notes.exe")
EDITOR = dict(hwnd=21, pid=22, title="编辑器", exe="editor.exe")


def forbidden(*a, **kw):
    pytest.fail("external call from controller simulation")


@pytest_asyncio.fixture
async def runtime(monkeypatch):
    for attr in ("request_json", "load_ark", "_post"):
        monkeypatch.setattr(planner, attr, forbidden)
    monkeypatch.setattr(turn_view, "evidence_frame", AsyncMock(return_value=(None, "none")))
    io = NS(
        target=0, close=Mock(), last_value_verified=False, window_info=forbidden, foreground=forbidden
    )
    rt = VirtualRuntime(Mock(), forbidden, forbidden, native=io, model_led=True, allowed={})
    rt.screen.get = rt.screen.window.get = forbidden
    rt.inject = rt.focus = forbidden
    rt.leave_panel = AsyncMock()
    rt.armed = True
    monkeypatch.setattr(VirtualTurn, "observe", AsyncMock(return_value={"active": "模拟应用"}))
    monkeypatch.setattr(VirtualTurn, "dispatch_control", AsyncMock(return_value="已派发"))
    try:
        yield rt
    finally:
        await rt.shutdown()


def command(name, **args):
    return {"name": name, "arguments": args}


async def send(t, tool, *, scope="none", direct=False, **args):
    item = command(tool, **args)
    if not direct:
        t.control.begin_plan(
            {**item, "completion": "verified" if tool == "finish" else "continue", "remaining": ""},
            scope,
        )
    try:
        return await t.apply([Call(f"test-{len(t.seen)}", tool, json.dumps(args))])
    finally:
        t.control.decision = None


@pytest.mark.asyncio
async def test_wrong_window_corrected_then_presentation_keeps_second_goal(runtime, monkeypatch):
    goal = "先让我看资料，再把编辑器最大化"
    criteria = ["资料窗口可见", "编辑器最大化"]
    t = VirtualTurn(runtime, runtime.generation, text=goal)
    t.snapshot = {"active": "初始窗口", "controls": []}
    t.recover_view = AsyncMock(return_value=True)

    async def present(app, window):
        if window != 1:
            raise ValueError("窗口编号未找到")
        t.target = NOTES
        t.presentation_receipt = (11, 12, "active")
        t.presentation_pending = False
        return "资料已切到前台"

    async def change(action, app):
        assert (action, app) == ("maximize", "编辑器")
        t.target = EDITOR
        t.window_receipt = action
        return "编辑器已最大化"

    async def observe():
        return {
            "active": (t.target or {}).get("title", "初始窗口"),
            "user_view": "active" if t.target else None,
            "controls": [],
        }

    t.present_target = AsyncMock(side_effect=present)
    t.change_window = AsyncMock(side_effect=change)
    t.observe = AsyncMock(side_effect=observe)
    proposals = []
    for tool, remaining in (
        (command("present_window", window=99, after="finish"), criteria[1]),
        (command("present_window", window=1, after="finish"), criteria[1]),
        (command("window_state", app="编辑器", action="maximize"), ""),
        (
            command(
                "finish",
                summary="已展示资料并最大化编辑器",
                evidence="资料窗口前台可见，编辑器状态已核实为最大化",
            ),
            "",
        ),
    ):
        proposals.append(
            dict(
                tool,
                objective=goal,
                criteria=criteria,
                relation="new",
                remaining=remaining,
                atomic=False,
                completion="verified" if tool["name"] == "finish" else "continue",
            )
        )
    model = AsyncMock(side_effect=proposals)
    monkeypatch.setattr(planner, "request_json", model)
    await planner.Planner(goal).run(t, None)
    assert model.await_count == 4 and t.result["mode"] == "desktop"
    assert t.trail == [
        ("present_window", False),
        ("present_window", True),
        ("window_state", True),
        ("finish", True),
    ]
    t.change_window.assert_awaited_once()
    repair = model.await_args_list[1].args[1]
    assert repair["effect_log"][-1]["effect"] == "failed"
    next_step = model.await_args_list[2].args[1]
    assert next_step["current_request"] == goal and next_step["remaining"] == criteria[1]
    assert next_step["check_outcome"] and next_step["effect_log"][-1]["effect"] == "confirmed"
    assert next_step["view"]["active"] == "资料"
    final = model.await_args_list[-1].args[1]
    assert final["view"]["active"] == "编辑器" and final["effect_log"][-1]["tool"] == "window_state"
    assert t.verification_method == "reviewed"


@pytest.mark.asyncio
@pytest.mark.parametrize("second_goal", [False, True])
async def test_present_after_finish_cannot_hide_a_second_criterion(runtime, second_goal):
    t = VirtualTurn(
        runtime, runtime.generation, text="展示资料" + ("并切换视图" if second_goal else "")
    )
    t.relation = "new"
    t.criteria = ["资料可见"] + (["已切换视图"] if second_goal else [])

    async def present(app, window):
        t.target = NOTES
        t.presentation_pending = False
        t.presentation_receipt = (11, 12, "active")
        return "资料已切到前台"

    t.present_target = present
    t.observe = AsyncMock(return_value={"active": "资料", "user_view": "active"})
    args = {"window": 1, "after": "finish"}
    decision = {
        **command("present_window", **args),
        "relation": "new",
        "atomic": True,
        "remaining": "",
        "criteria": t.criteria,
    }
    t.control.begin_plan(decision, "none")
    reply = await t.apply([Call("present", "present_window", json.dumps(args))])
    t.observe.assert_awaited_once()
    assert reply["observation"]["effect"] == "confirmed"
    if second_goal:
        assert t.result is None and reply["goal_complete"] is False and reply["replan"]
    else:
        assert t.result["mode"] == "desktop" and t.verification_method == "native"


@pytest.mark.asyncio
async def test_move_or_unsupported_claim_is_not_proof(runtime):
    t = VirtualTurn(runtime, runtime.generation, text="把条目展开")
    assert (await send(t, "move", x=120, y=180, scope="window"))["ok"]
    reply = await send(t, "finish", summary="已展开", scope="window")
    assert not reply["ok"] and t.result is None
    reply = await send(t, "finish", summary="已展开", evidence="已移动指针")
    assert not reply["ok"] and t.result is None
    t.dispatch_control.assert_awaited_once()


@pytest.mark.asyncio
async def test_content_needs_target_visual_review_not_a_desktop_frame(runtime):
    t = VirtualTurn(runtime, runtime.generation, text="画一条线")
    t.target = EDITOR
    t._stroke = AsyncMock(return_value="笔迹请求完成")
    await send(t, "draw_path", points="10,20 40,60", scope="window")
    assert t.control.need_visual and t.result is None
    claim = dict(summary="已画线", evidence="画布上有一条细线")
    assert not (await send(t, "finish", scope="desktop", **claim))["ok"]
    assert t.result is None
    assert (await send(t, "finish", scope="window", **claim))["ok"]
    assert t.verification_method == "reviewed"
    t._stroke.assert_awaited_once()


@pytest.mark.asyncio
async def test_other_window_frame_cannot_verify_the_original_product(runtime):
    t = VirtualTurn(runtime, runtime.generation, text="画一条线并检查画布")
    t.target = EDITOR
    runtime.io.target = EDITOR["hwnd"]
    t.windows = {1: EDITOR, 2: NOTES}
    t.identity = Mock(side_effect=lambda win, active=False: win["hwnd"])
    t.observe = AsyncMock(side_effect=lambda: {"active": t.target["title"]})

    async def focus(turn, win):
        turn.target = win
        runtime.io.target = win["hwnd"]

    runtime.focus = focus
    t._stroke = AsyncMock(return_value="笔迹请求完成")
    assert (await send(t, "draw_path", points="10,20 40,60", scope="window"))["ok"]
    assert (await send(t, "focus_window", window=2))["ok"]
    assert t.target == NOTES
    claim = dict(summary="已画线", evidence="画布上有一条细线")
    wrong_target = await send(t, "finish", scope="window", **claim)
    assert not wrong_target["ok"] and t.result is None
    assert (await send(t, "focus_window", window=1))["ok"]
    assert (await send(t, "finish", scope="window", **claim))["ok"]
    assert t.verification_method == "reviewed"
    t._stroke.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [{}, {"mode": "insert"}, {"mode": "replace", "text": "更改后的文本"}])
async def test_unconfirmed_write_cannot_be_replayed_by_another_provider(runtime, monkeypatch, retry):
    t = VirtualTurn(runtime, runtime.generation, text="只填一次")
    t.target = EDITOR
    runtime.io.target = 21
    edit = {"role": "edit", "name": "输入框", "runtime_id": (44, 21)}
    t.elements = {1: edit}
    t.snapshot = {"active": "编辑器", "controls": []}
    t.observe = AsyncMock(return_value=t.snapshot)
    pending = NS(name="write_text", poll=AsyncMock(return_value=""))
    monkeypatch.setattr(Watch, "begin", AsyncMock(return_value=pending))
    first = await send(t, "write_text", id=1, text="示例", scope="window")
    assert first["verified"] is False and first["observation"]["effect"] == "unconfirmed"
    t.elements = {7: edit}
    second = await send(t, "write_text", direct=True, **{"id": 7, "text": "示例", **retry})
    assert not second["ok"] and t.result is None
    t.dispatch_control.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [{}, {"button": "left"}])
async def test_handoff_deduplicates_semantic_click_across_renumbering(runtime, monkeypatch, retry):
    t = VirtualTurn(runtime, runtime.generation, text="展开条目一次")
    t.target = EDITOR
    runtime.io.target = 21
    item = dict(role="button", name="展开", runtime_id=(3, 17))
    t.elements = {3: item}
    monkeypatch.setattr(
        Watch, "begin", AsyncMock(return_value=NS(poll=AsyncMock(return_value="内容已变化")))
    )
    assert (await send(t, "click_control", direct=True, id=3))["ok"]
    t.elements = {9: item}
    reply = await send(t, "click_control", id=9, scope="window", **retry)
    assert not reply["ok"]
    t.dispatch_control.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("direct_point", [True, False])
async def test_handoff_cannot_repeat_one_click_as_a_different_tool(runtime, monkeypatch, direct_point):
    t = VirtualTurn(runtime, runtime.generation, text="展开一次")
    t.target = EDITOR
    runtime.io.target = EDITOR["hwnd"]
    t.rectangle = runtime.screen.window.rect = (-500, 20, 1001, 1001)
    t.elements = {3: dict(role="button", name="展开", runtime_id=(3, 17), x=-380, y=200)}
    monkeypatch.setattr(
        Watch, "begin", AsyncMock(return_value=NS(poll=AsyncMock(return_value="条目已展开")))
    )
    point = ("click_point", {"x": 120, "y": 180})
    control = ("click_control", {"id": 3})
    first, second = (point, control) if direct_point else (control, point)
    assert (await send(t, first[0], direct=True, **first[1]))["ok"]
    retry = await send(t, second[0], scope="window", button="left", **second[1])
    assert not retry["ok"] and t.result is None
    t.dispatch_control.assert_awaited_once()


@pytest.mark.asyncio
async def test_new_generation_finishes_without_waiting_for_old_model(runtime, monkeypatch):
    waiting, release = asyncio.Event(), asyncio.Event()

    async def model(system, payload, jpeg, **options):
        if payload["goal"] == "旧指令":
            waiting.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                # Simulate a provider that cannot cancel a request already in flight.
                await release.wait()
            return command("write_text", text="旧指令的内容")
        return command("clarify", question="需要查看哪一项？")

    monkeypatch.setattr(planner, "request_json", model)
    old = runtime.start(None, text="旧指令")
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        current = runtime.start(None, text="新指令")
        await asyncio.wait_for(asyncio.shield(current), 1)
        assert not release.is_set() and runtime.last["mode"] == "clarify"
    finally:
        release.set()
        await asyncio.gather(old, return_exceptions=True)
    assert old.cancelled() and runtime.last["mode"] == "clarify"
    VirtualTurn.dispatch_control.assert_not_awaited()


@pytest.mark.asyncio
async def test_only_one_verified_correction_to_the_same_editor(runtime, monkeypatch):
    t = VirtualTurn(runtime, runtime.generation, text="用青松计划 78 替换输入框的内容")
    t.target = EDITOR
    runtime.io.target = EDITOR["hwnd"]
    runtime.io.last_value_verified = True
    editor = dict(role="edit", name="项目名称", runtime_id=(3, 4))
    t.elements = {7: editor}
    monkeypatch.setattr(
        Watch, "begin", AsyncMock(return_value=NS(poll=AsyncMock(return_value="回读匹配")))
    )
    reply = await send(t, "write_text", id=7, mode="replace", text="青松计划 87")
    assert reply["ok"]
    t.elements = {12: editor}
    assert t.control.planning_context()["repairable_inputs"] == [12]
    t.control.begin_plan({"completion": "repair"}, "window")
    result = await t.apply(
        [Call("repair", "write_text", json.dumps({"id": 12, "mode": "replace", "text": "青松计划 78"}))]
    )
    assert result["ok"] and t.control.prior_value == "青松计划 87"
    assert t.control.planning_context()["repairable_inputs"] == []
    assert not (await send(t, "write_text", id=12, mode="replace", text="78"))["ok"]
    assert t.dispatch_control.await_count == 2


@pytest.mark.asyncio
async def test_multiple_readbacks_use_latest_actual_state_and_order(runtime, monkeypatch):
    from galfdesk import presentation, window_ops

    t = VirtualTurn(runtime, runtime.generation, text="先展示窗口，再调整到左侧")
    t.criteria = ["展示", "调整"]
    runtime.io.window_info = Mock(return_value=EDITOR)
    t.control.effects = [
        {"tool": "present_window", "effect": "confirmed"},
        {"tool": "window_state", "effect": "confirmed"},
    ]
    t.control.checks = [
        ("present_window", EDITOR, None, "可见"),
        ("window_state", EDITOR, "left", "靠左"),
    ]
    decision = dict(receipt_plan=["present_window", "window_state"], remaining="")
    monkeypatch.setattr(window_ops, "_read", Mock(return_value=object()))
    monkeypatch.setattr(window_ops, "_arrived", Mock(return_value=True))
    monkeypatch.setattr(presentation, "visibility", Mock(return_value="active"))
    assert await t.control._native_complete(decision)
    presentation.visibility.return_value = None
    assert not await t.control._native_complete(decision)
    assert not await t.control._native_complete(dict(receipt_plan=["window_state"], remaining=""))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "envelope, calls",
    [({}, 2), ({"completion": "continue"}, 3), ({"remaining": "保存工作簿"}, 3)],
)
async def test_finish_declares_completion_unless_the_envelope_contradicts_it(
    runtime, monkeypatch, envelope, calls
):
    goal = "把编辑器最大化"
    t = VirtualTurn(runtime, runtime.generation, text=goal)
    t.snapshot = {"active": "初始窗口", "controls": []}
    t.recover_view = AsyncMock(return_value=True)

    async def change(action, app):
        t.target = EDITOR
        t.window_receipt = action
        return "编辑器已最大化"

    async def observe():
        return {"active": (t.target or {}).get("title", "初始窗口"), "user_view": "active" if t.target else None, "controls": []}

    t.change_window = AsyncMock(side_effect=change)
    t.observe = AsyncMock(side_effect=observe)
    finish = dict(command("finish", summary="已最大化编辑器", evidence="编辑器状态已核实为最大化"), **envelope)
    proposals = [
        dict(
            command("window_state", app="编辑器", action="maximize"),
            objective=goal, criteria=["编辑器最大化"], relation="new", remaining="", completion="continue",
        ),
        finish,
        dict(command("finish", summary="已最大化编辑器", evidence="编辑器状态已核实为最大化"), completion="verified"),
    ]
    model = AsyncMock(side_effect=proposals)
    monkeypatch.setattr(planner, "request_json", model)
    await planner.Planner(goal).run(t, None)
    assert t.result["mode"] == "desktop" and model.await_count == calls
    if calls == 3:  # the refusal names the contradicting field, not "verify everything again"
        told = json.dumps(model.await_args_list[2].args[1], ensure_ascii=False)
        assert ("completion" in told or "remaining 还写着" in told) and "逐项核实目标" not in told
