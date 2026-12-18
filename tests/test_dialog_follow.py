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

    async def focus(turn, win):
        bind(win["hwnd"])

    turn = NS(runtime=NS(io=io, focus=focus), allowed=lambda h: {"hwnd": h}, events=[])
    turn.event = lambda kind, text: turn.events.append(text)
    return turn, state, bound


@pytest.mark.asyncio
async def test_binds_the_modal_dialog_and_returns_after_it_closes(desk):
    turn, state, bound = desk
    await virtual.VirtualTurn._follow_dialog(turn)
    assert bound == [20] and turn.dialog_owner == 10
    del state["visible"][20]  # the dialog closed
    state["enabled"][10] = True
    await virtual.VirtualTurn._follow_dialog(turn)
    assert bound == [20, 10] and turn.dialog_owner is None


@pytest.mark.asyncio
async def test_a_popup_from_another_process_is_ignored(desk):
    turn, state, bound = desk
    state["pid"][20] = 99
    await virtual.VirtualTurn._follow_dialog(turn)
    assert bound == []


def test_argument_alias_for_a_single_missing_field():
    schema = {"focus_window": {"properties": {"window": {"type": "integer"}}, "required": ["window"]}}
    fixed = planner._alias_arguments({"name": "focus_window", "arguments": {"window_id": 2}}, schema)
    assert fixed["arguments"] == {"window": 2}
    kept = planner._alias_arguments({"name": "focus_window", "arguments": {"window_id": "2"}}, schema)
    assert kept["arguments"] == {"window_id": "2"}


@pytest.mark.asyncio
async def test_follows_even_after_the_binding_was_released(desk):
    turn, state, bound = desk
    turn.runtime.io.target = 0
    turn._bound_hwnd = 10
    await virtual.VirtualTurn._follow_dialog(turn)
    assert bound == [20] and turn.dialog_owner == 10


def snap_turn(elements):
    return NS(
        target={"hwnd": 1},
        elements=elements,
        runtime=NS(screen=NS(rect=(0, 0, 1001, 1001))),
    )


def test_a_near_miss_snaps_to_the_link():
    turn = snap_turn({4: {"runtime_id": [1, 4], "role": "hyperlink", "name": "第 3 页", "x": 530, "y": 560}})
    assert virtual.VirtualTurn.snap_point(turn, {"x": 500, "y": 565}) == 4


def test_never_snaps_onto_a_submit_button():
    turn = snap_turn({4: {"runtime_id": [1, 4], "role": "button", "name": "提交报名", "x": 530, "y": 560}})
    assert virtual.VirtualTurn.snap_point(turn, {"x": 505, "y": 560}) is None


def test_ambiguous_neighbours_do_not_snap():
    turn = snap_turn(
        {
            4: {"runtime_id": [1, 4], "role": "hyperlink", "name": "第 2 页", "x": 470, "y": 560},
            5: {"runtime_id": [1, 5], "role": "hyperlink", "name": "第 3 页", "x": 530, "y": 560},
        }
    )
    assert virtual.VirtualTurn.snap_point(turn, {"x": 500, "y": 560}) is None


def test_a_dialog_answer_is_a_one_shot_step():
    turn = NS(elements={1: {"role": "button", "name": "是(Y)"}, 2: {"role": "button", "name": "是否继续阅读"}},
              runtime=NS(screen=NS(rect=None)))
    assert planner._one_shot_step(turn, "click_control", {"id": 1})
    assert not planner._one_shot_step(turn, "click_control", {"id": 2})


def test_commit_keys_group_resubmissions_but_not_other_rows():
    turn = NS(
        target={"title": "城市徒步活动报名"},
        elements={
            1: {"role": "button", "name": "提交报名", "runtime_id": [1]},
            2: {"role": "button", "name": "删除", "runtime_id": [2]},
            3: {"role": "button", "name": "删除", "runtime_id": [3]},
            4: {"role": "button", "name": "下一页", "runtime_id": [4]},
        },
        runtime=NS(screen=NS(rect=None)),
    )
    assert planner.commit_key(turn, "click_control", {"id": 1}) == ("城市徒步活动报名", "提交报名")
    assert planner.commit_key(turn, "click_control", {"id": 2}) != planner.commit_key(turn, "click_control", {"id": 3})
    assert planner.commit_key(turn, "click_control", {"id": 4}) is None


@pytest.mark.asyncio
async def test_a_form_is_never_submitted_twice_in_one_task():
    from unittest.mock import AsyncMock, Mock

    r = virtual.VirtualRuntime(Mock(), None, Mock(), model_led=True, allowed={}, system_pointer=True)
    r.armed = True
    t = virtual.VirtualTurn(r, r.generation)
    t.target = {"hwnd": 5, "pid": 6, "title": "城市徒步活动报名"}
    t.elements = {1: {"role": "button", "name": "提交报名", "runtime_id": [1], "x": 10, "y": 10}}
    t.operate = AsyncMock(return_value="已点击")
    r.before_action = AsyncMock()
    try:
        assert await t.run_action("click_control", {"id": 1}) == "已点击"
        t.elements[1] = {**t.elements[1], "runtime_id": [9]}  # the form again, after going back
        with pytest.raises(ValueError, match="不会再提交"):
            await t.run_action("click_control", {"id": 1})
        assert t.operate.await_count == 1
    finally:
        await r.shutdown()


def test_a_number_is_typed_as_text():
    from galfdesk import keyboard_events

    assert keyboard_events.validate_text(3) == "3"
    assert keyboard_events.validate_text(2.5) == "2.5"
    with pytest.raises(ValueError):
        keyboard_events.validate_text(True)


@pytest.mark.asyncio
async def test_the_realtime_path_pauses_once_before_submitting_with_unticked_boxes():
    from unittest.mock import AsyncMock, Mock

    r = virtual.VirtualRuntime(Mock(), None, Mock(), model_led=True, allowed={}, system_pointer=True)
    r.armed = True
    t = virtual.VirtualTurn(r, r.generation)
    t.target = {"hwnd": 5, "pid": 6, "title": "报名"}
    t.text = "帮我报名，勾选同意活动须知，然后提交"
    t.elements = {
        1: {"role": "button", "name": "提交报名", "runtime_id": [1], "x": 10, "y": 10, "in_document": True},
        2: {"role": "checkbox", "name": "我已阅读并同意活动须知", "checked": False, "in_document": True},
    }
    t.operate = AsyncMock(return_value="已点击")
    r.before_action = AsyncMock()
    try:
        with pytest.raises(ValueError, match="还没勾选"):
            await t.run_action("click_control", {"id": 1})
        assert await t.run_action("click_control", {"id": 1}) == "已点击"  # insisted: once per view
        assert t.operate.await_count == 1
    finally:
        await r.shutdown()


def test_ticking_the_consent_box_is_not_held_by_the_submit_review():
    turn = NS(
        text="勾选同意活动须知，然后提交",
        target={"title": "报名"},
        elements={
            5: {"role": "button", "name": "提交报名", "in_document": True},
            10: {"role": "checkbox", "name": "我已阅读并同意活动须知", "checked": False, "in_document": True},
        },
        runtime=NS(screen=NS(rect=None)),
    )
    assert planner.unticked_boxes(turn, "click_control", {"id": 10}) == []
    assert planner.unticked_boxes(turn, "click_control", {"id": 5}) == ["我已阅读并同意活动须知"]


def test_adding_the_same_product_again_is_the_same_commit():
    turn = NS(target={"title": "数码商城"}, elements={14: {"role": "button", "name": "加入购物车 运动 无线耳机 S1", "runtime_id": [7]}},
              runtime=NS(screen=NS(rect=None)))
    first = planner.commit_key(turn, "click_control", {"id": 14})
    turn.elements[14] = {**turn.elements[14], "runtime_id": [99]}  # the page was reloaded
    assert planner.commit_key(turn, "click_control", {"id": 14}) == first


def test_multi_step_requests_are_told_apart_from_short_commands():
    from galfdesk.live import multi_step

    assert not multi_step("打开计算器")
    assert not multi_step("在计算器里算一下 12 乘 24，再加上 0")
    assert multi_step("在这个报名页面帮我报名，姓名填王小明，城市选上海，同行人数3人，然后提交。")


@pytest.mark.asyncio
async def test_following_a_dialog_is_not_a_replaced_target(desk):
    turn, state, bound = desk
    turn.target = {"hwnd": 10, "pid": 7}
    await virtual.VirtualTurn._follow_dialog(turn)
    turn.target = {"hwnd": 20, "pid": 7}
    assert virtual.VirtualTurn.followed_dialog(turn, {"hwnd": 10, "pid": 7})
    assert not virtual.VirtualTurn.followed_dialog(turn, {"hwnd": 30, "pid": 7})


@pytest.mark.asyncio
async def test_a_submit_that_timed_out_after_the_click_still_counts():
    import time
    from unittest.mock import AsyncMock, Mock

    r = virtual.VirtualRuntime(Mock(), None, Mock(), model_led=True, allowed={}, system_pointer=True)
    r.armed = True
    t = virtual.VirtualTurn(r, r.generation)
    t.target = {"hwnd": 5, "pid": 6, "title": "报名"}
    t.elements = {1: {"role": "button", "name": "提交报名", "runtime_id": [1], "x": 10, "y": 10}}

    async def clicked_then_stalled(name, a):
        t.dispatched_at = time.perf_counter()  # the click left
        raise TimeoutError

    t.operate = AsyncMock(side_effect=clicked_then_stalled)
    r.before_action = AsyncMock()
    try:
        with pytest.raises(ValueError):
            await t.run_action("click_control", {"id": 1})  # reported as possibly done
        with pytest.raises(ValueError, match="不会再提交"):
            await t.run_action("click_control", {"id": 1})
        assert t.operate.await_count == 1
    finally:
        await r.shutdown()


def test_saving_again_after_more_edits_is_not_a_repeat_commit():
    turn = NS(target={"title": "记事本"}, elements={5: {"role": "button", "name": "保存", "runtime_id": [5]}},
              runtime=NS(screen=NS(rect=None)))
    assert planner.commit_key(turn, "click_control", {"id": 5}) is None



def test_only_boxes_the_user_named_hold_a_submit():
    assert planner.mentioned("订阅会员通讯", "勾选订阅会员通讯然后提交")
    assert planner.mentioned("我已阅读并同意活动须知", "勾选同意活动须知，然后提交")
    assert not planner.mentioned("订阅营销短信", "姓名填李华，然后提交")
    turn = NS(text="姓名填李华，然后提交", target={"title": "注册"}, runtime=NS(screen=NS(rect=None)), elements={
        5: {"role": "button", "name": "提交", "in_document": True},
        9: {"role": "checkbox", "name": "订阅营销短信", "checked": False, "in_document": True},
    })
    assert planner.unticked_boxes(turn, "click_control", {"id": 5}) == []  # never nudged to tick it


def test_an_applications_modal_dialog_is_an_operable_window(monkeypatch):
    from galfdesk import window_ops

    wins = {
        10: dict(owner=0, enabled=False, popup=20, cls="XLMAIN", title="季度汇总.xlsx - Excel"),
        20: dict(owner=10, enabled=True, popup=0, cls="#32770", title="另存为"),
        30: dict(owner=10, enabled=True, popup=0, cls="#32770", title="别的弹窗"),  # not the enabled popup
    }
    monkeypatch.setattr(window_ops.gui, "GetWindow", lambda h, kind: wins[h]["owner"] if kind == 4 else wins[h]["popup"])
    monkeypatch.setattr(window_ops.gui, "IsWindowEnabled", lambda h: wins[h]["enabled"])
    monkeypatch.setattr(window_ops.gui, "GetWindowText", lambda h: wins[h]["title"])
    monkeypatch.setattr(window_ops.win32process, "GetWindowThreadProcessId", lambda h: (1, 7))
    monkeypatch.setattr(window_ops, "_identify", lambda win, modal_owner=False: win["hwnd"] == 10 and modal_owner)
    assert window_ops._modal_dialog(20, 7, "excel.exe")
    assert not window_ops._modal_dialog(30, 7, "excel.exe")
    wins[10]["enabled"] = True  # a non-modal owned window
    assert not window_ops._modal_dialog(20, 7, "excel.exe")


def test_a_box_the_user_asked_to_turn_off_does_not_hold_the_save():
    request = "在设置页切到通知选项卡，关掉邮件通知，打开短信通知，把免打扰开始时间改成 22:00，然后保存。"
    assert not planner.wanted_on("邮件通知", request) and planner.wanted_on("短信通知", request)
    assert not planner.wanted_on("邮件通知", "把邮件通知关掉再保存")
    assert not planner.wanted_on("Email alerts", "turn off email alerts and save")
    assert planner.wanted_on("订阅会员通讯", "姓名填李华，勾选订阅会员通讯，最后提交")


def test_again_inside_a_tools_arguments_belongs_to_the_decision():
    cmd = planner._hoist_again({"name": "click_control", "arguments": {"id": 9, "again": True}})
    assert cmd["again"] is True and cmd["arguments"] == {"id": 9}
    turn = NS(
        elements={9: {"role": "button", "name": "保存", "runtime_id": [9]}},
        target={"title": "设置", "hwnd": 5},
        snapshot={"active": "设置", "page_title": "设置", "controls": []},
    )
    step, queue = planner._split_batch(
        turn, {"name": "click_control", "actions": [{"name": "click_control", "arguments": {"id": 9, "again": True}}]}
    )
    assert step["again"] is True and step["arguments"] == {"id": 9} and queue == []


def test_decision_fields_inside_a_tools_arguments_are_hoisted():
    schema = {"finish": {"properties": {"summary": {}, "evidence": {}}, "required": ["summary"]}}
    cmd = planner._hoist_again(
        {"name": "finish", "arguments": {"summary": "已完成", "evidence": "B5 为 1371.25", "completion": "verified"}},
        schema,
    )
    assert cmd["completion"] == "verified" and cmd["arguments"] == {"summary": "已完成", "evidence": "B5 为 1371.25"}
    # a field the tool itself defines stays where it is
    own = {"note": {"properties": {"notes": {}}}}
    assert planner._hoist_again({"name": "note", "arguments": {"notes": "x"}}, own)["arguments"] == {"notes": "x"}


def test_a_cut_batch_names_the_steps_that_did_not_run():
    turn = NS(
        elements={
            41: {"role": "listitem", "name": "会议纪要.txt", "runtime_id": [41]},
            1: {"role": "listitem", "name": "归档", "runtime_id": [1]},
        },
        target={"title": "整理测试", "hwnd": 5},
        snapshot={"active": "整理测试", "page_title": "", "controls": []},
    )
    step, queue = planner._split_batch(turn, {"actions": [
        {"name": "click_control", "arguments": {"id": 41}},
        {"name": "press", "arguments": {"keys": "ctrl+x"}},
        {"name": "click_control", "arguments": {"id": 1, "button": "double"}},
        {"name": "press", "arguments": {"keys": "ctrl+v"}},
    ]})
    assert len(queue) == 2  # cut, then the double click; the paste waits for the new view
    last, dropped = turn._dropped_steps
    assert last == "双击“归档”" and dropped == ["按 ctrl+v"]


def test_failure_reasons_map_to_fixed_categories():
    assert planner.failure_kind("落点或前台已变化，未点击，请重新观察") == "point_changed"
    assert planner.failure_kind("实际落点被其他窗口遮挡，未继续操作") == "point_occluded"
    assert planner.failure_kind("已写入前 4 行，之后焦点不在表格单元格") == "partial_input"
    assert planner.failure_kind("目标应用未及时响应，动作可能已部分生效") in ("partial_input", "app_busy")
    assert planner.failure_kind("内容已核实") is None


def test_register_and_book_buttons_are_submits():
    for label in ("注册", "立即注册", "立即报名", "预约", "申请退款", "Sign up", "Register"):
        assert planner._ONE_SHOT.search(label) and planner._SUBMIT.search(label), label
    assert not planner._ONE_SHOT.search("订阅会员通讯")  # a box, not a submit
    turn = NS(
        text="兴趣爱好勾选阅读和旅行，然后注册",
        target={"title": "会员注册"},
        runtime=NS(screen=NS(rect=None)),
        elements={
            1: {"role": "button", "name": "注册", "in_document": True},
            2: {"role": "checkbox", "name": "阅读", "checked": False, "in_document": True},
            3: {"role": "checkbox", "name": "旅行", "checked": True, "in_document": True},
        },
    )
    assert planner.unticked_boxes(turn, "click_control", {"id": 1}) == ["阅读"]


def test_a_word_inside_other_text_is_not_a_box_to_tick():
    request = (
        "兴趣爱好勾选阅读和旅行，订阅会员通讯，紧急联系人李明，自我介绍写“喜欢户外和摄影”，然后点注册。"
    )
    assert planner.wanted_on("阅读", request) and planner.wanted_on("旅行", request)
    assert planner.wanted_on("订阅会员通讯", request)
    assert not planner.wanted_on("摄影", request)


@pytest.mark.asyncio
async def test_answering_a_dialog_is_a_result_not_a_lost_window(desk, monkeypatch):
    from galfdesk import feedback

    turn, state, bound = desk
    await virtual.VirtualTurn._follow_dialog(turn)
    assert turn.dialog_owner == 10
    del state["visible"][20]  # OK in the circular-reference warning closed it
    state["enabled"][10] = True
    assert feedback.closed_dialog(turn, 20, 7) == "对话框已关闭，回到“季度营收.xlsx - Excel”，请按最新画面继续"
    turn.runtime.io.target = 20
    turn.target = {"hwnd": 20, "pid": 7}
    turn.allowed = lambda h: None if h == 20 else {"hwnd": h}
    turn.check = lambda: None
    watch = feedback.Watch(20, 7, "Microsoft Excel", frozenset(), None, "click_control", False)
    monkeypatch.setattr(feedback.asyncio, "sleep", _no_wait)
    assert (await watch.poll(turn)).startswith("对话框已关闭")


async def _no_wait(_):
    return None


@pytest.mark.asyncio
async def test_a_window_lost_without_a_followed_dialog_still_stops(desk, monkeypatch):
    from galfdesk import feedback
    from galfdesk.runtime import ProtocolFailure

    turn, state, bound = desk
    turn.runtime.io.target = 20
    turn.allowed = lambda h: None
    turn.check = lambda: None
    del state["visible"][20]
    watch = feedback.Watch(20, 7, "另存为", frozenset(), None, "click_control", False)
    monkeypatch.setattr(feedback.asyncio, "sleep", _no_wait)
    with pytest.raises(ProtocolFailure):
        await watch.poll(turn)


@pytest.mark.asyncio
async def test_a_dialog_that_opens_the_next_one_is_followed_there(desk, monkeypatch):
    from galfdesk import feedback

    turn, state, bound = desk
    await virtual.VirtualTurn._follow_dialog(turn)  # Save As
    del state["visible"][20]
    state["visible"][30] = True
    state["enabled"][30] = True
    state["pid"][30] = 7
    monkeypatch.setattr(virtual.gui, "GetWindow", lambda h, kind: 30 if (h, kind) == (10, 6) else 0)
    monkeypatch.setattr(
        virtual.gui, "GetWindowText", lambda h: {10: "季度营收.xlsx - Excel", 30: "确认另存为"}[h]
    )
    assert "又弹出了对话框“确认另存为”" in feedback.closed_dialog(turn, 20, 7)
    await virtual.VirtualTurn._follow_dialog(turn)
    assert bound == [20, 30] and turn.dialog_owner == 10
