"""A document editor takes several distinct writes; form fields and exact repeats stay guarded.

Synthetic planner only. No real screenshot, application or outbound request.
"""

import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import planner


def step(tool, **kwargs):
    return {"name": tool, "arguments": kwargs}


@pytest.fixture
def session(monkeypatch):
    turn = NS(
        target={"hwnd": 1234, "pid": 9},
        elements={
            1: {"runtime_id": [42, 1], "role": "document", "name": "文档区"},
            2: {"runtime_id": [42, 2], "role": "edit", "name": "姓名"},
        },
        runtime=NS(
            enhance=True,
            question=None,
            screen=NS(
                window=NS(hwnd=1234, get=AsyncMock(return_value=NS(jpeg=b"synthetic"))), in_web=False
            ),
        ),
        snapshot={"active": "模拟编辑器"},
        schema={name: {"properties": {}} for name in ("click_control", "write_text", "finish")},
        trail=[],
        uncertain=set(),
        result=None,
        pending_change=None,
        check=Mock(),
        event=Mock(),
        recover_view=AsyncMock(return_value=True),
        observe=AsyncMock(return_value={"active": "模拟编辑器"}),
        sent=[],
        last_failure="",
        last_failure_name="",
    )

    async def execute(batch):
        (command,) = batch
        args = json.loads(command.arguments)
        turn.sent.append((command.name, args))
        if command.name == "finish":
            turn.result = {"mode": "finish"}
        turn.trail.append((command.name, True))
        return {"ok": True, "feedback": "已输入"}

    turn.apply = AsyncMock(side_effect=execute)
    response = AsyncMock()
    monkeypatch.setattr(planner, "request_json", response)
    monkeypatch.setattr(planner, "load_ark", lambda: pytest.fail("unexpected credentials read"))
    monkeypatch.setattr(planner, "_post", lambda *a: pytest.fail("unexpected outbound request"))
    return turn, response


def texts(turn):
    return [args["text"] for name, args in turn.sent if name == "write_text"]


@pytest.mark.asyncio
async def test_document_takes_distinct_edits_but_not_an_identical_repeat(session):
    turn, response = session
    response.side_effect = [
        step("write_text", id=1, text="苹果\n香蕉\n牛奶", mode="insert"),
        step("write_text", id=1, text="\n面包\n鸡蛋", mode="insert"),
        step("write_text", id=1, text="\n面包\n鸡蛋", mode="insert"),
        step("write_text", id=1, text="苹果\n香蕉\n酸奶\n面包\n鸡蛋", mode="replace"),
        step("finish", summary="已写好"),
    ]
    await planner.Planner("写一个购物清单").continue_task(turn)
    assert texts(turn) == ["苹果\n香蕉\n牛奶", "\n面包\n鸡蛋", "苹果\n香蕉\n酸奶\n面包\n鸡蛋"]
    assert turn.result["mode"] == "finish"


@pytest.mark.asyncio
async def test_notes_carry_facts_to_later_steps(session):
    turn, response = session
    response.side_effect = [
        {**step("click_control", id=2), "notes": ["第 2 页：运动 无线耳机 S1 ¥149", "Air 3 ¥699"]},
        {**step("click_control", id=1), "notes": "第 2 页：运动 无线耳机 S1 ¥149"},
        {**step("click_control", id=1), "notes": ["密码 sk-abcdefghijklmnop1234"]},
        step("finish", summary="已比较"),
    ]
    await planner.Planner("找到最便宜的无线耳机").continue_task(turn)
    payloads = [call.args[1] for call in response.call_args_list]
    assert "notes" not in payloads[0]
    assert payloads[1]["notes"] == ["第 2 页：运动 无线耳机 S1 ¥149", "Air 3 ¥699"]
    assert payloads[3]["notes"] == ["第 2 页：运动 无线耳机 S1 ¥149", "Air 3 ¥699"]


def test_notes_are_bounded():
    turn = NS()
    for i in range(30):
        planner._remember_notes(turn, [f"事实 {i}", "x" * 400, 5])
    assert len(turn._plan_notes) == planner._NOTES
    assert all(len(n) <= 140 for n in turn._plan_notes)
    assert turn._plan_notes[-1] == "事实 29"


@pytest.mark.asyncio
async def test_form_field_still_takes_one_write(session):
    turn, response = session
    response.side_effect = [
        step("write_text", id=2, text="王小明", mode="replace"),
        step("write_text", id=2, text="李四", mode="replace"),
        step("finish", summary="已填写"),
    ]
    await planner.Planner("姓名填王小明").continue_task(turn)
    assert texts(turn) == ["王小明"]


@pytest.mark.parametrize("chord", ["ctrl+shift+n", "ctrl+e", "alt+enter", "ctrl+3"])
def test_common_shortcuts_are_allowed(chord):
    from galfdesk import keyboard_events

    assert keyboard_events.validate_sequence(chord) == (chord,)


@pytest.mark.parametrize("chord", ["ctrl+d", "alt+f4", "ctrl+q", "ctrl+shift+delete", "ctrl+shift+esc"])
def test_destructive_shortcuts_stay_blocked(chord):
    from galfdesk import keyboard_events

    with pytest.raises(ValueError):
        keyboard_events.validate_sequence(chord)


def _moving_view(turn, label):
    """Each click changes a visible readout, as a calculator display does."""
    turn.elements[3] = {"runtime_id": [42, 3], "role": "button", "name": label}
    clicks = []
    original = turn.apply.side_effect

    async def execute(batch):
        result = await original(batch)
        clicks.append(1)
        turn.snapshot = {"active": "模拟", "controls": [{"role": "text", "name": "7" * len(clicks)}]}
        return result

    turn.apply.side_effect = execute
    turn.observe = AsyncMock(side_effect=lambda: turn.snapshot)


def clicks(turn):
    return [name for name, _ in turn.sent].count("click_control")


@pytest.mark.asyncio
async def test_plain_button_repeats_once_the_view_moves_on(session):
    turn, response = session
    _moving_view(turn, "七")
    again = {**step("click_control", id=3), "again": True}
    response.side_effect = [step("click_control", id=3), again, again, step("finish", summary="777")]
    await planner.Planner("连按三次七").continue_task(turn)
    assert clicks(turn) == 3


@pytest.mark.asyncio
async def test_unchanged_view_blocks_a_repeat(session):
    turn, response = session
    turn.elements[3] = {"runtime_id": [42, 3], "role": "button", "name": "七"}
    response.side_effect = [step("click_control", id=3)] * 2 + [step("finish", summary="7")]
    await planner.Planner("按七").continue_task(turn)
    assert clicks(turn) == 1


@pytest.mark.asyncio
async def test_submit_never_repeats(session):
    turn, response = session
    _moving_view(turn, "提交报名")
    again = {**step("click_control", id=3), "again": True}
    response.side_effect = [step("click_control", id=3), again, step("finish", summary="已提交")]
    await planner.Planner("提交").continue_task(turn)
    assert clicks(turn) == 1


@pytest.mark.parametrize("keys", ["1 2 8 add 2 5 6 enter", "3 multiply 4 divide 2", "1 decimal 5", "1 * 2"])
def test_number_entry_sequences(keys):
    from galfdesk import keyboard_events, native

    chords = keyboard_events.validate_sequence(keys)
    assert all(native._keys(k) for k in chords)


@pytest.mark.asyncio
async def test_repeat_needs_a_declared_intent(session):
    turn, response = session
    _moving_view(turn, "七")
    response.side_effect = [step("click_control", id=3)] * 2 + [step("finish", summary="7")]
    await planner.Planner("按七").continue_task(turn)
    assert clicks(turn) == 1


@pytest.mark.asyncio
async def test_toggle_never_repeats(session):
    turn, response = session
    _moving_view(turn, "展开详情")
    again = {**step("click_control", id=3), "again": True}
    response.side_effect = [step("click_control", id=3), again, step("finish", summary="已展开")]
    await planner.Planner("展开详情").continue_task(turn)
    assert clicks(turn) == 1


@pytest.mark.parametrize(
    "request_text,chord,allowed",
    [
        ("把所有 txt 文件移到归档里", "ctrl+x", True),
        ("把所有 txt 文件移到归档里", "ctrl+v", True),
        ("把报告挪到桌面", "ctrl+v", True),
        ("打开归档文件夹", "ctrl+x", False),
        ("不要移动文件，只看看", "ctrl+x", False),
    ],
)
def test_move_requests_authorize_one_cut_and_paste(request_text, chord, allowed):
    from galfdesk import keyboard_events

    t = NS(text=request_text, speech_additions=())
    if allowed:
        assert keyboard_events.authorize(t, (chord,)) in ("cut", "paste")
    else:
        with pytest.raises(ValueError):
            keyboard_events.authorize(t, (chord,))


@pytest.mark.asyncio
async def test_textarea_is_an_editor(session):
    turn, response = session
    turn.elements[4] = {"runtime_id": [42, 4], "role": "edit", "name": "输入框", "multiline": True}
    response.side_effect = [
        step("write_text", id=4, text="苹果\n香蕉\n牛奶", mode="replace"),
        step("write_text", id=4, text="苹果\n香蕉\n酸奶", mode="replace"),
        step("finish", summary="已改好"),
    ]
    await planner.Planner("写清单再改一行").continue_task(turn)
    assert texts(turn) == ["苹果\n香蕉\n牛奶", "苹果\n香蕉\n酸奶"]


def _form(turn):
    turn.elements.update(
        {
            5: {"runtime_id": [42, 5], "role": "edit", "name": "输入框"},
            6: {"runtime_id": [42, 6], "role": "edit", "name": "输入框"},
            7: {"runtime_id": [42, 7], "role": "button", "name": "提交报名"},
            8: {"runtime_id": [42, 8], "role": "checkbox", "name": "同意"},
        }
    )


@pytest.mark.asyncio
async def test_a_batch_runs_with_one_model_call(session):
    turn, response = session
    _form(turn)
    batch = {
        "objective": "填表",
        "actions": [
            step("write_text", id=2, text="王小明"),
            step("write_text", id=5, text="3"),
            step("click_control", id=8),
        ],
    }
    response.side_effect = [batch, step("finish", summary="已填写")]
    await planner.Planner("填表").continue_task(turn)
    assert [n for n, _ in turn.sent] == ["write_text", "write_text", "click_control", "finish"]
    assert response.await_count == 2


@pytest.mark.asyncio
async def test_a_failed_step_drops_the_rest_of_the_batch(session):
    turn, response = session
    _form(turn)
    original = turn.apply.side_effect

    async def execute(batch):
        result = await original(batch)
        if len(turn.sent) == 1:
            turn.trail[-1] = (turn.trail[-1][0], False)
            return {"ok": False, "feedback": "未找到输入框"}
        return result

    turn.apply.side_effect = execute
    batch = {"actions": [step("write_text", id=2, text="王小明"), step("write_text", id=5, text="3")]}
    response.side_effect = [batch, step("finish", summary="停止")]
    await planner.Planner("填表").continue_task(turn)
    assert [n for n, _ in turn.sent] == ["write_text", "finish"]


@pytest.mark.asyncio
async def test_submit_ends_a_batch(session):
    turn, response = session
    _form(turn)
    batch = {
        "actions": [
            step("write_text", id=2, text="王小明"),
            step("click_control", id=7),
            step("write_text", id=5, text="3"),
        ]
    }
    response.side_effect = [batch, step("finish", summary="已提交")]
    await planner.Planner("填表并提交").continue_task(turn)
    assert [n for n, _ in turn.sent] == ["write_text", "click_control", "finish"]


@pytest.mark.asyncio
async def test_queued_steps_follow_their_control_after_renumbering(session):
    turn, response = session
    _form(turn)
    original = turn.apply.side_effect

    async def execute(batch):
        result = await original(batch)
        # The page re-renders and numbers controls differently.
        turn.elements = {
            11: {"runtime_id": [42, 6], "role": "edit", "name": "输入框"},
            12: {"runtime_id": [42, 5], "role": "edit", "name": "输入框"},
            2: {"runtime_id": [42, 2], "role": "edit", "name": "姓名"},
        }
        return result

    turn.apply.side_effect = execute
    batch = {"actions": [step("write_text", id=2, text="王小明"), step("write_text", id=5, text="3")]}
    response.side_effect = [batch, step("finish", summary="已填写")]
    await planner.Planner("填表").continue_task(turn)
    assert turn.sent[1] == ("write_text", {"id": 12, "text": "3"})


@pytest.mark.asyncio
async def test_top_level_tool_fields_are_hoisted(session):
    turn, response = session
    turn.schema["finish"] = {"properties": {"summary": {}, "evidence": {}}}
    response.side_effect = [
        step("write_text", id=2, text="王小明"),
        {"name": "finish", "summary": "已填写", "evidence": "姓名框为王小明", "objective": "填写"},
    ]
    await planner.Planner("姓名填王小明").continue_task(turn)
    assert turn.sent[-1] == ("finish", {"summary": "已填写", "evidence": "姓名框为王小明"})
    assert response.await_count == 2


def _grid(monkeypatch, cells_ok=True):
    from galfdesk import screen_input

    keys = []
    device = NS(press=lambda k: keys.append(("press", k)), type_text=lambda t: keys.append(("type", t)))
    monkeypatch.setattr(screen_input.accessibility, "_query", lambda fn, *a: cells_ok)
    monkeypatch.setattr(screen_input, "_responsive", lambda hwnd: True)
    return screen_input, device, keys


def test_spreadsheet_block_is_typed_cell_by_cell(monkeypatch):
    screen_input, device, keys = _grid(monkeypatch)
    screen_input._grid_text({"hwnd": 1}, "星辰科技\t1690\n蓝海物流\t1012\n", device, lambda: None)
    assert keys == [
        ("type", "星辰科技"), ("press", "tab"), ("type", "1690"), ("press", "enter"),
        ("type", "蓝海物流"), ("press", "tab"), ("type", "1012"), ("press", "enter"),
    ]


def test_spreadsheet_block_stops_when_focus_leaves_the_grid(monkeypatch):
    screen_input, device, keys = _grid(monkeypatch, cells_ok=False)
    with pytest.raises(ValueError):  # nothing typed: an ordinary step failure
        screen_input._grid_text({"hwnd": 1}, "甲\t1", device, lambda: None)
    assert keys == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "shape",
    [
        lambda steps: {"name": "actions", "arguments": {"actions": steps}},
        lambda steps: {"name": "actions", "arguments": steps},
    ],
)
async def test_batch_variants_are_understood(session, shape):
    turn, response = session
    _form(turn)
    steps = [step("write_text", id=2, text="王小明"), step("write_text", id=5, text="3")]
    response.side_effect = [shape(steps), step("finish", summary="已填写")]
    await planner.Planner("填表").continue_task(turn)
    assert [n for n, _ in turn.sent] == ["write_text", "write_text", "finish"]


def test_equals_key_types_the_equal_sign():
    from galfdesk import keyboard_events, native

    chords = keyboard_events.validate_sequence("1 2 8 add 2 5 6 equals multiply 3 enter")
    assert "plus" in chords and chords[-1] == "enter"
    assert native._keys("plus") == [0xBB]


def test_add_to_cart_is_one_shot():
    assert planner._ONE_SHOT.search("加入购物车 运动 无线耳机 S1")


def _paste(monkeypatch, copied):
    from galfdesk import keyboard_events

    monkeypatch.setattr(keyboard_events, "clipboard_sequence", lambda: 77)
    turn = NS(text="把文件移到归档里", speech_additions=(), _copy_attempted=True, _copied_stamp=copied,
              runtime=NS(screen=NS(in_web=False)))
    pressed = []
    device = NS(press=pressed.append)

    def editor(win):
        raise ValueError("未确认普通可编辑输入框")

    keyboard_events.dispatch_chords(
        turn, {"hwnd": 1}, {"keys": "ctrl+v", "_clip_stamp": 77}, device, lambda: None, lambda w: "list", editor
    )
    return pressed


def test_own_cut_may_be_pasted_into_a_folder_view(monkeypatch):
    assert _paste(monkeypatch, copied=77) == ["ctrl+v"]


def test_user_clipboard_still_needs_a_text_field(monkeypatch):
    with pytest.raises(ValueError):
        _paste(monkeypatch, copied=None)


def test_later_steps_may_omit_the_goal(monkeypatch):
    from galfdesk import session_reasoning

    monkeypatch.setattr(session_reasoning, "_action", lambda turn, data: True)
    turn = NS(model_objective="填表并提交", criteria=["已提交"], remaining="填城市", trail=[])
    session_reasoning.update_objective(turn, {"name": "write_text", "remaining": "点提交"})
    assert turn.model_objective == "填表并提交" and turn.criteria == ["已提交"]
    assert turn.remaining == "点提交"


def test_status_only_reply_becomes_an_observation():
    toolset = {"observe": [], "write_text": ["text"]}
    cmd = planner._status_only({"remaining": "点保存", "notes": ["输入框为 6"]}, toolset)
    assert cmd["name"] == "observe" and cmd["arguments"] == {}
    assert planner._status_only({"remaining": "x"}, {"write_text": []}).get("name") is None


@pytest.mark.asyncio
async def test_an_unconfirmed_step_is_looked_at_once_then_work_goes_on(session):
    turn, response = session
    turn.runtime.model_led = True
    from galfdesk.desktop import SPEC

    names = ("click_control", "write_text", "finish", "observe")
    turn.schema = {name: SPEC[name] for name in names}
    turn.model_options = {"tools": [{"name": n, "description": n} for n in names]}
    outcomes = iter([{"ok": False, "feedback": "已派发点击，结果未确认"}])

    async def execute(batch):
        (command,) = batch
        args = json.loads(command.arguments)
        turn.sent.append((command.name, args))
        if command.name == "finish":
            turn.result = {"mode": "finish"}
        turn.trail.append((command.name, True))
        return next(outcomes, {"ok": True, "feedback": "已输入"})

    turn.apply = AsyncMock(side_effect=execute)
    response.side_effect = [
        {**step("click_control", id=2), "objective": "写一段话", "criteria": ["文档里有这段话"]},
        step("write_text", id=1, text="继续写"),
        step("finish", summary="已写好"),
    ]
    await planner.Planner("写一段话").continue_task(turn)
    assert [name for name, _ in turn.sent] == ["click_control", "write_text", "finish"]
    assert turn.observe.await_count >= 1  # looked before acting again


@pytest.mark.asyncio
async def test_an_unconfirmed_send_is_never_resent_by_another_route(session):
    turn, response = session
    turn.runtime.model_led = True
    from galfdesk.virtual import SYSTEM_SCHEMA

    names = ("click_control", "write_text", "press", "observe", "stop", "finish")
    turn.schema = {name: SYSTEM_SCHEMA[name] for name in names}
    turn.model_options = {"tools": [{"name": n, "description": n} for n in names]}
    turn.elements[3] = {"runtime_id": [42, 3], "role": "button", "name": "发送"}
    outcomes = iter([{"ok": False, "feedback": "已派发点击，结果未确认"}])

    async def execute(batch):
        (command,) = batch
        turn.sent.append((command.name, json.loads(command.arguments)))
        if command.name in ("finish", "stop"):
            turn.result = {"mode": command.name}
        turn.trail.append((command.name, True))
        return next(outcomes, {"ok": True, "feedback": "已执行"})

    turn.apply = AsyncMock(side_effect=execute)
    response.side_effect = [
        {**step("click_control", id=3), "objective": "发消息", "criteria": ["消息已发出"]},
        step("press", keys="enter"),
        step("press", keys="enter"),
        step("stop", summary="发送结果不确定，请你确认"),
    ]
    try:
        await planner.Planner("把消息发出去").continue_task(turn)
    except Exception:
        pass  # a stalled, observe-only turn may end with a failure; it must not resend
    assert ("press", {"keys": "enter"}) not in turn.sent
    assert turn._restricted_one_shot is True


@pytest.mark.asyncio
async def test_a_refused_repeat_key_does_not_ban_other_keys(session):
    turn, response = session
    turn.runtime.model_led = True
    from galfdesk.virtual import SYSTEM_SCHEMA

    names = ("click_control", "write_text", "press", "observe", "stop", "finish")
    turn.schema = {name: SYSTEM_SCHEMA[name] for name in names}
    turn.model_options = {"tools": [{"name": n, "description": n} for n in names]}
    response.side_effect = [
        {**step("press", keys="f2"), "objective": "重命名", "criteria": ["已改名"]},
        step("press", keys="f2"),  # an exact repeat: refused
        step("press", keys="esc"),  # another key is still allowed
        step("stop", summary="停"),
    ]
    try:
        await planner.Planner("把文件改个名").continue_task(turn)
    except Exception:
        pass
    keys = [args.get("keys") for name, args in turn.sent if name == "press"]
    assert keys == ["f2", "esc"]


@pytest.mark.asyncio
async def test_a_selection_edit_typed_into_the_focused_editor_is_allowed(session):
    turn, response = session
    turn.focus_rid = (42, 1)  # the view marked the document editor as focused
    response.side_effect = [
        step("write_text", id=1, text="苹果\n香蕉\n牛奶", mode="insert"),
        step("write_text", text="酸奶"),  # typed over a selection, no id
        step("write_text", text="酸奶"),  # an exact repeat stays refused
        step("finish", summary="已改好"),
    ]
    await planner.Planner("写清单再把牛奶改成酸奶").continue_task(turn)
    assert texts(turn) == ["苹果\n香蕉\n牛奶", "酸奶"]


@pytest.mark.asyncio
async def test_a_form_with_unticked_boxes_is_reviewed_once_before_submit(session):
    turn, response = session
    turn.runtime.model_led = True
    from galfdesk.virtual import SYSTEM_SCHEMA

    names = ("click_control", "write_text", "observe", "stop", "finish")
    turn.schema = {name: SYSTEM_SCHEMA[name] for name in names}
    turn.model_options = {"tools": [{"name": n, "description": n} for n in names]}
    turn.elements[3] = {"runtime_id": [42, 3], "role": "checkbox", "name": "我已阅读并同意活动须知",
                        "checked": False, "in_document": True}
    turn.elements[4] = {"runtime_id": [42, 4], "role": "button", "name": "提交报名", "in_document": True}
    seen = []

    async def ask(system, payload, jpeg, *a, **k):
        seen.append(list(payload.get("feedback") or []))
        return replies.pop(0)

    replies = [
        {**step("click_control", id=4), "objective": "报名", "criteria": ["已提交"]},
        step("click_control", id=4),  # still no confirmation: refused again
        {**step("click_control", id=4), "again": True},
        step("finish", summary="已提交"),
    ]
    response.side_effect = ask
    await planner.Planner("帮我报名，勾选同意活动须知后提交").continue_task(turn)
    assert [n for n, _ in turn.sent].count("click_control") == 1
    assert any("还没勾选" in f for f in seen[1]) and any("还没勾选" in f for f in seen[2])


@pytest.mark.asyncio
async def test_two_model_timeouts_in_a_row_do_not_end_a_long_task(session):
    turn, response = session
    turn.runtime.model_led = True
    from galfdesk.virtual import SYSTEM_SCHEMA

    names = ("click_control", "write_text", "observe", "stop", "finish")
    turn.schema = {name: SYSTEM_SCHEMA[name] for name in names}
    turn.model_options = {"tools": [{"name": n, "description": n} for n in names]}
    response.side_effect = [
        {**step("write_text", id=1, text="第一段"), "objective": "写文档", "criteria": ["有两段"]},
        planner.DecisionError("timeout"),
        planner.DecisionError("timeout"),
        step("write_text", id=1, text="第二段"),
        step("finish", summary="写好了"),
    ]
    await planner.Planner("写两段话").continue_task(turn)
    assert texts(turn) == ["第一段", "第二段"]


@pytest.mark.asyncio
async def test_a_wrong_write_may_be_replaced_once_with_the_users_words(session):
    turn, response = session
    response.side_effect = [
        step("write_text", id=2, text="report", mode="replace"),
        step("write_text", id=2, text="年度报告.docx", mode="replace"),
        step("write_text", id=2, text="年度报告.docx", mode="replace"),  # an exact repeat
        step("finish", summary="已改名"),
    ]
    await planner.Planner("把 report.docx 重命名为 年度报告.docx").continue_task(turn)
    assert texts(turn) == ["report", "年度报告.docx"]


@pytest.mark.asyncio
async def test_a_step_that_never_reached_the_app_may_be_tried_again(session):
    turn, response = session
    outcomes = iter([{"ok": False, "feedback": "尚无可核实的新画面，未点击，请重新观察"}])

    async def execute(batch):
        (command,) = batch
        turn.sent.append((command.name, json.loads(command.arguments)))
        if command.name == "finish":
            turn.result = {"mode": "finish"}
        turn.trail.append((command.name, True))
        return next(outcomes, {"ok": True, "feedback": "已输入"})

    turn.apply = AsyncMock(side_effect=execute)
    response.side_effect = [
        step("write_text", id=2, text="星海科技"),
        step("write_text", id=2, text="星海科技"),
        step("finish", summary="已填写"),
    ]
    await planner.Planner("公司填星海科技").continue_task(turn)
    assert texts(turn) == ["星海科技", "星海科技"]  # the first never reached the page


@pytest.mark.asyncio
async def test_a_name_box_takes_a_new_address_each_time(session):
    turn, response = session
    turn.elements[6] = {"runtime_id": [42, 6], "role": "combobox", "name": "组合框", "label": "名称框"}
    response.side_effect = [
        step("write_text", id=6, text="A2", submit="enter"),
        step("write_text", id=6, text="D1", submit="enter"),
        step("write_text", id=6, text="D1", submit="enter"),  # going to D1 again is harmless
        step("finish", summary="已定位"),
    ]
    await planner.Planner("在 D1 写表头").continue_task(turn)
    assert texts(turn) == ["A2", "D1", "D1"]


@pytest.mark.asyncio
async def test_reselecting_an_item_the_view_lost_needs_no_declaration(session):
    turn, response = session
    _moving_view(turn, "会议纪要.txt")
    turn.elements[3]["role"] = "listitem"  # not selected now: the folder was left and re-entered
    response.side_effect = [step("click_control", id=3), step("click_control", id=3), step("finish", summary="已选中")]
    await planner.Planner("选中会议纪要.txt").continue_task(turn)
    assert clicks(turn) == 2


@pytest.mark.asyncio
async def test_ctrl_click_on_a_selected_item_still_needs_a_declaration(session):
    turn, response = session
    _moving_view(turn, "会议纪要.txt")
    turn.elements[3].update(role="listitem", selected=True)
    response.side_effect = [step("click_control", id=3, modifiers="ctrl")] * 2 + [step("finish", summary="已选中")]
    await planner.Planner("选中会议纪要.txt").continue_task(turn)
    assert clicks(turn) == 1


def test_a_single_line_field_is_replaced_unless_told_otherwise():
    turn = NS(elements={
        6: {"role": "spinner", "name": "数值框", "runtime_id": [6]},
        7: {"role": "edit", "name": "备注", "multiline": True, "runtime_id": [7]},
        8: {"role": "document", "name": "正文", "runtime_id": [8]},
        9: {"role": "edit", "name": "搜索", "runtime_id": [9]},
    })
    assert planner._default_mode(turn, "write_text", {"id": 6, "text": "2"})["mode"] == "replace"
    assert planner._default_mode(turn, "write_text", {"id": 9, "text": "耳机"})["mode"] == "replace"
    assert "mode" not in planner._default_mode(turn, "write_text", {"id": 7, "text": "自带午餐"})
    assert "mode" not in planner._default_mode(turn, "write_text", {"id": 8, "text": "第二段"})
    assert planner._default_mode(turn, "write_text", {"id": 9, "text": "x", "mode": "insert"})["mode"] == "insert"
    assert "mode" not in planner._default_mode(turn, "write_text", {"text": "=SUM(D2:D11)"})  # a cell


@pytest.mark.asyncio
async def test_a_key_pressed_again_after_other_work_needs_no_declaration(session):
    turn, response = session
    _moving_view(turn, "七")
    turn.elements[4] = {"runtime_id": [42, 4], "role": "button", "name": "加"}
    response.side_effect = [
        step("click_control", id=3), step("click_control", id=4), step("click_control", id=3), step("finish", summary="7+7"),
    ]
    await planner.Planner("算七加七").continue_task(turn)
    assert clicks(turn) == 3


@pytest.mark.asyncio
async def test_a_checkbox_clicked_again_after_other_work_still_needs_a_declaration(session):
    turn, response = session
    _moving_view(turn, "邮件通知")
    turn.elements[3].update(role="checkbox", checked=False)
    turn.elements[4] = {"runtime_id": [42, 4], "role": "checkbox", "name": "短信通知", "checked": True}
    response.side_effect = [
        step("click_control", id=3), step("click_control", id=4), step("click_control", id=3), step("finish", summary="已设置"),
    ]
    await planner.Planner("关掉邮件通知，打开短信通知").continue_task(turn)
    assert clicks(turn) == 2


def test_repeat_rules_by_control_kind():
    view = ("v",)
    turn = NS(elements={
        1: {"role": "button", "name": "上移到“整理测试”"},
        2: {"role": "checkbox", "name": "邮件通知", "checked": False},
        3: {"role": "button", "name": "提交报名"},
    }, snapshot={"active": "x", "controls": [{"role": "button", "name": "changed"}]}, target={"hwnd": 1})
    assert planner._repeatable(turn, "click_control", {"id": 1}, view, False, since=1)
    assert not planner._repeatable(turn, "click_control", {"id": 1}, view, False, since=0)
    assert not planner._repeatable(turn, "click_control", {"id": 2}, view, False, since=3)
    assert planner._repeatable(turn, "click_control", {"id": 2}, view, True, since=0)
    assert not planner._repeatable(turn, "click_control", {"id": 3}, view, True, since=3)


def test_repeat_after_other_work_even_when_the_view_came_back_the_same():
    turn = NS(elements={1: {"role": "button", "name": "下一页"}},
              snapshot={"active": "x", "controls": []}, target={"hwnd": 1})
    same = planner._view_key(turn)
    assert planner._repeatable(turn, "click_control", {"id": 1}, same, False, since=2)
    assert not planner._repeatable(turn, "click_control", {"id": 1}, same, True, since=0)  # blind re-send
    assert planner._repeatable(turn, "press", {"keys": "ctrl+v"}, same, False, since=0)  # stamp-guarded


@pytest.mark.asyncio
async def test_the_same_cell_name_may_be_typed_into_the_name_box_again(session):
    turn, response = session
    turn.elements[5] = {"runtime_id": [42, 5], "role": "combobox", "name": "组合框", "label": "名称框"}
    response.side_effect = [
        step("write_text", id=5, text="A1", mode="replace", submit="enter"),
        step("write_text", id=5, text="A1", mode="replace", submit="enter"),
        step("finish", summary="ok"),
    ]
    await planner.Planner("回到 A1").continue_task(turn)
    assert [n for n, _ in turn.sent].count("write_text") == 2
