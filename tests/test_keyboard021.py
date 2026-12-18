"""Isolated keyboard paths. No actual windows, hooks, key injection, clipboard or services."""

import json
import threading
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
import win32con as C

from galfdesk import background, native
from galfdesk import keyboard_events as kb
from galfdesk import screen_input as si
from galfdesk.desktop import parse
from galfdesk.runtime import Call
from galfdesk.virtual import SYSTEM_SCHEMA, VirtualTurn

WIN = {"hwnd": 42, "pid": 71, "exe": "test.exe", "title": "example"}
TOKEN = (44, 10)


def deny(*a, **kw):
    pytest.fail("unexpected desktop or clipboard access")


@pytest.fixture(autouse=True)
def guard_io(monkeypatch):
    monkeypatch.setattr(native, "_send", deny)
    monkeypatch.setattr(kb, "clipboard_sequence", deny)
    monkeypatch.setattr(si.accessibility, "_query", deny)
    monkeypatch.setattr(si.accessibility, "_native_password", deny)
    monkeypatch.setattr(background, "_send_to", deny)
    monkeypatch.setattr(si.displays, "usable", lambda _: True)


@pytest.fixture
def turn():
    runtime = NS(
        system_pointer=True,
        armed=True,
        generation=5,
        io=NS(target=42, foreground=lambda: 42, window_info=lambda h: dict(WIN)),
        screen=NS(permitted=lambda h: h == 42, in_web=False),
        fence=threading.Event(),
        worker_stopped=lambda *_: False,
    )
    return NS(
        runtime=runtime,
        system_inputs=0,
        generation=5,
        speech_revision=2,
        target=dict(WIN),
        text="选中行首到行尾",
        display_revision=1,
    )


@pytest.mark.parametrize(
    "chord,expected",
    [
        ("Control + Shift + Home", "ctrl+shift+home"),
        ("Shift+Ctrl+Right", "ctrl+shift+right"),
        ("Ctrl + PGDN", "ctrl+pagedown"),
        ("PGUP", "pageup"),
        ("ALT+Left", "alt+left"),
        ("F12", "f12"),
        ("Shift + F10", "shift+f10"),
        ("ctrl+=", "ctrl+plus"),
        ("ctrl+-", "ctrl+minus"),
    ],
)
def test_spellings_and_native_support(chord, expected):
    assert kb.normalize_chord(chord) == expected
    assert kb.validate_sequence(chord) == (expected,)
    assert native._keys(expected)


def test_all_shortcuts_are_native_and_bounded():
    assert set(si.SYSTEM_KEYS) == set(kb.SYSTEM_KEYS)
    assert set(f"f{i}" for i in range(1, 13)) <= set(si.SYSTEM_KEYS)
    assert all(native._keys(k) for k in si.SYSTEM_KEYS)
    assert kb.validate_sequence("Home ctrl + shift + END") == ("home", "ctrl+shift+end")
    assert len(kb.validate_sequence("down " * 10)) == 10
    assert {i["name"] for i in kb.SYSTEM_EXTRAS} == {"key_sequence", "clipboard"}


@pytest.mark.parametrize(
    "bad",
    [
        "win+r",
        "meta+l",
        "alt+tab",
        "Alt + F4",
        "shift+del",
        "ctrl+shift+escape",
        "ctrl+alt+Del",
        "Control+Control+A",
        "ctrl+shift+i",
        "Ctrl+Shift+P",
        "ctrl+esc",
        "alt+space",
        "ctrl+",
        "ctrl ++ a",
        "ctrl+v enter",
        "shift+insert ctrl+enter",
        "enter enter",
        "home\ndown",
        "home\tdown",
        "down " * (kb.MAX_CHORDS + 1),
        "",
        None,
        1234,
    ],
)
def test_rejected_chords(bad):
    with pytest.raises(ValueError):
        kb.validate_sequence(bad)


@pytest.mark.parametrize(
    "bad", ["x" * 2001, "foo\x00bar", "a\x1fb", "sk-" + ("x" * 12), "\t\n", "", None]
)
def test_control_characters_and_secrets_rejected(bad):
    with pytest.raises(ValueError):
        kb.validate_text(bad)


def test_literal_text_preserves_tab_and_normalizes_newlines():
    assert kb.validate_text("首项\t🍎\r\n次项\t⭐\r末尾") == "首项\t🍎\n次项\t⭐\n末尾"
    assert len(kb.validate_text("图" * 2000)) == 2000


def test_sequence_stops_when_focus_changes(turn, monkeypatch):
    key = Mock()
    monkeypatch.setattr(kb, "time", NS(sleep=lambda _: None))
    focus = Mock(side_effect=[TOKEN, TOKEN, (55, 9)])
    with pytest.raises(InterruptedError):
        kb.dispatch_chords(turn, WIN, {"keys": "home shift+end"}, key, Mock(), focus, deny)
    key.press.assert_called_once_with("home")


def test_sequence_never_emits_second_chord_after_new_instruction(turn, monkeypatch):
    device = Mock()
    device.press.side_effect = lambda _: setattr(turn, "speech_revision", 3)
    monkeypatch.setattr(si, "NativeDesktop", lambda: device)
    monkeypatch.setattr(si, "_check_key_focus", lambda _: TOKEN)
    monkeypatch.setattr(si, "_sheet_key_focus", lambda _: TOKEN)  # moving keys use the sheet check
    with pytest.raises(InterruptedError):
        si._keys.__wrapped__(turn, WIN, None, {"keys": "home shift+end"}, 2, threading.Event())
    device.press.assert_called_once_with("home")


@pytest.mark.parametrize(
    "change", ["generation", "fence", "foreground", "window", "armed", "permission"]
)
def test_no_input_if_owner_or_permission_changed(turn, monkeypatch, change):
    r = turn.runtime
    if change == "generation":
        r.generation += 1
    if change == "foreground":
        r.io.foreground = lambda: 777
    if change == "fence":
        r.fence.set()
    if change == "window":
        r.io.window_info = lambda _: dict(WIN, pid=888)
    if change == "armed":
        r.armed = False
    if change == "permission":
        r.screen.permitted = lambda h: False
    device = Mock()
    monkeypatch.setattr(si, "NativeDesktop", lambda: device)
    with pytest.raises(ValueError):
        si._keys.__wrapped__(turn, WIN, None, {"keys": "f2"}, 2, threading.Event())
    device.press.assert_not_called()


@pytest.mark.parametrize("received", [1, 2, 3, 4, 5])
def test_native_partial_send_releases_only_accepted_downs_in_reverse(monkeypatch, received):
    # The production chord emitter sends downs AND ups as one packet. A short
    # SendInput return still needs a release even after cancellation.
    device = native.NativeDesktop()
    device._guard = Mock()
    calls = []

    def capture(count, data, size):
        calls.append(
            [
                (event.payload.key.vk, bool(event.payload.key.flags & C.KEYEVENTF_KEYUP))
                for event in data
            ]
        )
        if len(calls) == 1:
            device.cancelled = lambda: True
            return received
        return count

    monkeypatch.setattr(native, "_send", capture)
    with pytest.raises(OSError):
        device.press("ctrl+shift+home")
    pressed = []
    for code, up in calls[0][:received]:
        if up:
            assert pressed.pop() == code
        else:
            pressed.append(code)
    assert calls[1] == [(code, True) for code in reversed(pressed)]
    assert len(calls) == 2


@pytest.mark.parametrize(
    "text,key",
    [
        ("今天阴天", "ctrl+c"),
        ("请复制内容", "ctrl+v"),
        ("不要粘贴", "shift+insert"),
        ("别再复制了", "ctrl+insert"),
        ("请告诉我如何粘贴", "ctrl+shift+v"),
        ("请清空剪贴板", "ctrl+v"),
        ("Never paste any text", "ctrl+v"),
    ],
)
def test_never_authorize_clipboard_from_model_or_unrelated_task(turn, text, key):
    turn.text = text
    turn.model_objective = "执行复制和粘贴"
    with pytest.raises(ValueError):
        kb.dispatch_chords(turn, WIN, {"keys": key}, Mock(), Mock(), deny, deny)


def test_clipboard_copy_and_paste_only_observe_sequence_not_contents(turn, monkeypatch):
    turn.text = "复制当前选区，再粘贴"
    serial = [5]
    sent = []

    def emit(chord):
        sent.append(chord)
        if chord == "ctrl+c":
            serial[0] = 6

    monkeypatch.setattr(kb, "clipboard_sequence", lambda: serial[0])

    def run(chord):
        return kb.dispatch_chords(
            turn,
            WIN,
            {"keys": chord, "_clip_stamp": serial[0]},
            NS(press=emit),
            Mock(),
            lambda _: TOKEN,
            lambda _: (TOKEN, False),
        )

    assert not run("ctrl+c") and turn._copied_stamp == 6
    # The turn's own copy: no user clipboard data, the task may go on afterwards.
    assert not run("ctrl+v") and not getattr(turn, "_pasted_clipboard", False)
    assert turn._pasted_stamps == {6}
    with pytest.raises(ValueError):
        run("ctrl+v")  # never the same content twice
    assert sent == ["ctrl+c", "ctrl+v"]


def test_pasting_the_users_clipboard_still_ends_editing(turn, monkeypatch):
    turn.text = "把剪贴板内容粘贴进去"
    monkeypatch.setattr(kb, "clipboard_sequence", lambda: 9)
    sent = []

    def run(chord):
        return kb.dispatch_chords(
            turn,
            WIN,
            {"keys": chord, "_clip_stamp": 9},
            NS(press=sent.append),
            Mock(),
            lambda _: TOKEN,
            lambda _: (TOKEN, False),
        )

    assert not run("ctrl+v") and turn._pasted_clipboard
    with pytest.raises(ValueError):
        run("enter")
    assert sent == ["ctrl+v"]


@pytest.mark.parametrize("problem", ["revised", "replaced", "focus", "copy_failed", "empty"])
def test_clipboard_refuses_stale_or_ambiguous_data(turn, monkeypatch, problem):
    turn.text = "请粘贴一下"
    if problem == "revised":
        turn.speech_additions = ("等一下，别粘贴了",)
    if problem == "copy_failed":
        turn._copy_attempted = True
    token = 0 if problem == "empty" else 42
    stamp = Mock(side_effect=[token, 43 if problem == "replaced" else token, token])
    monkeypatch.setattr(kb, "clipboard_sequence", stamp)
    device = Mock()

    def editor(_):
        return ((4, 0) if problem == "focus" else TOKEN, False)

    with pytest.raises(ValueError):
        kb.dispatch_chords(
            turn, WIN, {"keys": "ctrl+v", "_clip_stamp": token}, device, Mock(), lambda _: TOKEN, editor
        )
    device.press.assert_not_called()


@pytest.mark.asyncio
async def test_denied_clipboard_does_not_even_bring_window_to_front(turn):
    turn.identity = deny
    turn.present_selected = deny
    with pytest.raises(ValueError):
        await si.keyboard_action(turn, "clipboard", {"action": "paste"}, None)


@pytest.mark.parametrize(
    "denied", ["password", "readonly", "different", "offscreen", "disabled", "other_owner"]
)
def test_literal_rejected_before_mutation(monkeypatch, denied):
    node = NS(
        CurrentIsPassword=denied == "password",
        CurrentIsEnabled=denied != "disabled",
        CurrentIsOffscreen=denied == "offscreen",
        CurrentClassName="Edit",
        GetRuntimeId=lambda: (77, 3) if denied == "different" else TOKEN,
    )
    pattern = NS(CurrentIsReadOnly=denied == "readonly", SetValue=deny, CurrentValue="")
    api = NS(GetFocusedElement=lambda: node)
    monkeypatch.setattr(si, "_within_window", lambda *_: denied != "other_owner")
    monkeypatch.setattr(si.accessibility, "_pattern", lambda *_: pattern)
    with pytest.raises(ValueError):
        si._literal_value(api, None, WIN, TOKEN, "甲\n乙", False, Mock())


def test_multiline_value_no_enter_and_no_old_content_overwrite(turn, monkeypatch):
    node = NS(
        CurrentIsPassword=False,
        CurrentIsEnabled=True,
        CurrentIsOffscreen=False,
        CurrentClassName="Edit",
        GetRuntimeId=lambda: TOKEN,
    )
    api = NS(GetFocusedElement=lambda: node)
    pattern = NS(CurrentIsReadOnly=False, CurrentValue="existing")
    pattern.SetValue = Mock(
        side_effect=lambda s: setattr(pattern, "CurrentValue", s.replace("\n", "\r\n"))
    )
    monkeypatch.setattr(si, "_within_window", lambda *_: True)
    monkeypatch.setattr(si.accessibility, "_pattern", lambda *_: pattern)
    monkeypatch.setattr(si.accessibility, "_query", lambda fn, *a: fn(api, None, *a))
    monkeypatch.setattr(si, "_field", lambda *a, **kw: (TOKEN, False))
    monkeypatch.setattr(si, "_native_focus", deny)
    device = Mock()
    monkeypatch.setattr(si, "NativeDesktop", lambda: device)
    txt = "列一\t列二\n甲\t乙"
    assert si._literal_value(api, None, WIN, TOKEN, txt, False, Mock()) is None
    pattern.SetValue.assert_not_called()
    assert si._keys.__wrapped__(turn, WIN, None, {"text": txt, "mode": "replace"}, 2, threading.Event())
    pattern.SetValue.assert_called_once_with(txt)
    device.type_text.assert_not_called()
    device.press.assert_not_called()


@pytest.mark.asyncio
async def test_multiline_cannot_inadvertently_submit_or_move_focus(turn):
    turn.identity = deny
    with pytest.raises(ValueError):
        await si.keyboard_action(turn, "write_text", {"text": "a\nb", "submit": "enter"}, None)


def test_atomic_native_literal_insert_without_tab_or_enter(monkeypatch):
    token = ("native", 99, 12, 71, "RichEdit20W")
    monkeypatch.setattr(si, "_native_focus", lambda *a, **kw: token)
    monkeypatch.setattr(si, "gui", NS(GetWindowLong=lambda *_: C.ES_MULTILINE))
    monkeypatch.setattr(background, "_unicode", lambda _: True)
    calls = []

    def send(h, msg, *args):
        assert h == 99
        calls.append(msg)
        if msg == C.EM_GETLIMITTEXT:
            return 1000
        if msg == C.EM_REPLACESEL:
            assert si.ctypes.wstring_at(args[1]) == "一\t二\r\n三"
        return 1

    monkeypatch.setattr(background, "_send_to", send)
    assert not si._literal_text(WIN, token, "一\t二\n三", False, Mock())
    assert calls == [C.EM_GETLIMITTEXT, C.EM_REPLACESEL]


def test_production_schema_delimits_system_and_background():
    def action(tool, **fields):
        return Call("test", tool, json.dumps(fields, ensure_ascii=False))

    calls = [
        action("clipboard", action="copy"),
        action("key_sequence", keys="home Ctrl+Shift+Right"),
        action("write_text", text="甲\t乙\r\n丙\t丁"),
        action("press", keys="Control+Shift+Home"),
    ]
    for c in calls:
        with pytest.raises(ValueError):
            parse(c, VirtualTurn.schema)
    assert parse(calls[0], SYSTEM_SCHEMA) == {"action": "copy"}
    assert parse(calls[1], SYSTEM_SCHEMA) == {"keys": "home ctrl+shift+right"}
    assert parse(calls[2], SYSTEM_SCHEMA) == {"text": "甲\t乙\n丙\t丁"}
    assert parse(calls[3], SYSTEM_SCHEMA) == {"keys": "ctrl+shift+home"}
    # A block is never submitted in the same step: the flag is dropped, not obeyed.
    assert parse(action("write_text", text="甲\t乙", submit="enter"), SYSTEM_SCHEMA) == {"text": "甲\t乙"}
    with pytest.raises(ValueError):
        parse(action("clipboard", action="read"), SYSTEM_SCHEMA)


def test_a_verified_copy_may_be_followed_by_a_new_one(turn, monkeypatch):
    turn.text = "把这两个文件剪切到归档里"
    serial = [5]
    sent = []

    def emit(chord):
        sent.append(chord)
        if chord in ("ctrl+x", "ctrl+c"):
            serial[0] += 1

    monkeypatch.setattr(kb, "clipboard_sequence", lambda: serial[0])

    def run(chord):
        return kb.dispatch_chords(
            turn, WIN, {"keys": chord, "_clip_stamp": serial[0]}, NS(press=emit), Mock(),
            lambda _: TOKEN, lambda _: (TOKEN, False),
        )

    run("ctrl+x")
    run("ctrl+v")
    run("ctrl+x")  # a second batch after the first was pasted
    run("ctrl+v")
    assert sent == ["ctrl+x", "ctrl+v", "ctrl+x", "ctrl+v"]


def test_a_copy_that_changed_nothing_is_not_retried(turn, monkeypatch):
    turn.text = "复制这段文字"
    monkeypatch.setattr(kb, "clipboard_sequence", lambda: 5)
    sent = []

    def run():
        return kb.dispatch_chords(
            turn, WIN, {"keys": "ctrl+c", "_clip_stamp": 5}, NS(press=sent.append), Mock(),
            lambda _: TOKEN, lambda _: (TOKEN, False),
        )

    run()
    with pytest.raises(ValueError):
        run()
    assert sent == ["ctrl+c"]


def test_quoted_and_float_integers_are_the_same_integer():
    import json as _json

    from galfdesk.desktop import parse
    from galfdesk.runtime import Call
    from galfdesk.virtual import SYSTEM_SCHEMA

    args = parse(Call("t", "click_control", _json.dumps({"id": "40", "modifiers": "ctrl"})), SYSTEM_SCHEMA)
    assert args["id"] == 40
    assert parse(Call("t", "click_control", _json.dumps({"id": 41.0})), SYSTEM_SCHEMA)["id"] == 41


def test_keys_given_as_a_list_are_one_sequence():
    import json as _json

    from galfdesk.desktop import parse
    from galfdesk.runtime import Call
    from galfdesk.virtual import SYSTEM_SCHEMA

    assert parse(Call("t", "press", _json.dumps({"keys": ["escape"]})), SYSTEM_SCHEMA)["keys"] == "escape"


def test_escape_reaches_a_menu_the_target_opened(monkeypatch):
    from galfdesk import screen_input

    def refused(win):
        raise ValueError("受保护的输入区域")

    monkeypatch.setattr(screen_input, "_check_key_focus", refused)
    monkeypatch.setattr(screen_input.accessibility, "_native_password", lambda: False)
    monkeypatch.setattr(screen_input, "_target_popup", lambda win: 77)
    assert screen_input._menu_key_focus({"hwnd": 5, "pid": 6}) == ("menu", 77)
    monkeypatch.setattr(screen_input, "_target_popup", lambda win: None)
    with pytest.raises(ValueError):
        screen_input._menu_key_focus({"hwnd": 5, "pid": 6})
    assert "enter" not in screen_input._MENU_KEYS


def test_a_table_is_never_typed_into_a_one_line_box(monkeypatch):
    lib = NS(UIA_EditControlTypeId=50004)
    box = NS(left=0, top=0, right=300, bottom=28)
    node = NS(
        CurrentIsPassword=False,
        CurrentIsEnabled=True,
        CurrentIsOffscreen=False,
        CurrentClassName="",
        CurrentControlType=50004,
        CurrentBoundingRectangle=box,
        CurrentAriaProperties="",
        GetRuntimeId=lambda: TOKEN,
    )
    api = NS(GetFocusedElement=lambda: node)
    monkeypatch.setattr(si, "_within_window", lambda *_: True)
    with pytest.raises(ValueError, match="单行输入框"):
        si._literal_value(api, lib, WIN, TOKEN, "星辰科技\t1690\n蓝海物流\t1012", False, Mock())


def test_a_table_is_never_typed_into_a_name_box(monkeypatch):
    lib = NS(UIA_EditControlTypeId=50004, UIA_ComboBoxControlTypeId=50003)
    node = NS(
        CurrentIsPassword=False,
        CurrentIsEnabled=True,
        CurrentIsOffscreen=False,
        CurrentClassName="",
        CurrentControlType=50003,
        CurrentBoundingRectangle=NS(left=0, top=0, right=90, bottom=24),
        CurrentAriaProperties="",
        GetRuntimeId=lambda: TOKEN,
    )
    monkeypatch.setattr(si, "_within_window", lambda *_: True)
    with pytest.raises(ValueError, match="单行输入框"):
        si._literal_value(NS(GetFocusedElement=lambda: node), lib, WIN, TOKEN, "甲\t1\n乙\t2", False, Mock())


def test_dates_are_split_into_segments():
    assert si._date_parts("2026-12-23") == {"year": "2026", "month": "12", "day": "23"}
    assert si._date_parts("2026/1/5") == {"year": "2026", "month": "01", "day": "05"}
    assert si._date_parts("2026年12月23日") == {"year": "2026", "month": "12", "day": "23"}
    assert si._date_parts("2026-13-01") is None and si._date_parts("周会") is None
    assert si._segment_kind(NS(CurrentName="年 日期")) == "year"
    assert si._segment_kind(NS(CurrentName="Month Date")) == "month"
    assert si._segment_kind(NS(CurrentName="日期")) is None


def test_a_duplicate_request_pastes_its_own_copy_only(monkeypatch):
    from galfdesk import keyboard_events as kb

    monkeypatch.setattr(kb, "clipboard_sequence", lambda: 41)
    turn = NS(text="把“报告”文件夹复制一份放在同一个位置，副本改名为“报告备份”", _copied_stamp=41)
    assert kb.authorize(turn, ["ctrl+v"]) == "paste"  # this turn's own copy
    turn._copied_stamp = 40  # the clipboard holds something else: the user's own data
    with pytest.raises(ValueError, match="明确要求"):
        kb.authorize(turn, ["ctrl+v"])
    with pytest.raises(ValueError, match="明确要求"):
        kb.authorize(NS(text="把报告文件夹改名", _copied_stamp=41), ["ctrl+v"])  # no copy asked


def test_a_calculator_percent_key_is_shift_5():
    from galfdesk import keyboard_events as kb

    assert kb.validate_sequence("1 5 percent equals")[-2:] == ("shift+5", "plus")
    assert kb.validate_sequence("1 5 %") == ("1", "5", "shift+5")


def test_moving_keys_go_on_while_the_active_cell_changes(turn, monkeypatch):
    # Each arrow key focuses another cell of the same sheet: that is the keys' effect, not a
    # lost focus. "ctrl+home down down" stopped after ctrl+home.
    pressed = []
    device = Mock()
    device.press.side_effect = pressed.append
    monkeypatch.setattr(si, "NativeDesktop", lambda: device)
    monkeypatch.setattr(si, "_check_key_focus", lambda _: (44, len(pressed)))  # a new cell per key
    monkeypatch.setattr(si.accessibility, "_query", lambda fn, *a: fn is si._grid_cell)
    si._keys.__wrapped__(turn, WIN, None, {"keys": "ctrl+home down down"}, 2, threading.Event())
    assert [c.args[0] for c in device.press.call_args_list] == ["ctrl+home", "down", "down"]


def test_moving_keys_outside_a_sheet_still_stop_when_the_focus_moves(turn, monkeypatch):
    pressed = []
    device = Mock()
    device.press.side_effect = pressed.append
    monkeypatch.setattr(si, "NativeDesktop", lambda: device)
    monkeypatch.setattr(si, "_check_key_focus", lambda _: (44, len(pressed)))
    monkeypatch.setattr(si.accessibility, "_query", lambda fn, *a: False)
    with pytest.raises(si.PartialInput, match="部分送达"):
        si._keys.__wrapped__(turn, WIN, None, {"keys": "down down"}, 2, threading.Event())
    device.press.assert_called_once_with("down")


def test_a_key_that_is_not_a_move_keeps_the_cell_check(turn, monkeypatch):
    device = Mock()
    monkeypatch.setattr(si, "NativeDesktop", lambda: device)
    monkeypatch.setattr(si, "_check_key_focus", lambda _: TOKEN)
    monkeypatch.setattr(si, "_sheet_key_focus", deny)
    si._keys.__wrapped__(turn, WIN, None, {"keys": "f2"}, 2, threading.Event())
    device.press.assert_called_once_with("f2")
