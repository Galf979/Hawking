"""Synthetic coordinates, focus chains and input queues. Never touches a native window."""

import threading
from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import Mock

import numpy as np
import pytest

from galfdesk import displays
from galfdesk import physical_pointer as pointer
from galfdesk import screen_input as si
from galfdesk.desktop_screen import point

WINDOW = {"hwnd": 42, "pid": 52, "title": "Synthetic", "exe": "fixture.exe"}
RECT = (-1200, 0, 2000, 800)


def forbidden(*args, **kwargs):
    pytest.fail("unexpected I/O in synthetic pointer test")


@pytest.fixture
def layout(monkeypatch):
    left = displays.Display(1, (-1200, 0, -200, 800), (-1200, 0, -200, 760), 1.5, (-1200, 0))
    right = displays.Display(2, (0, 0, 800, 850), (0, 0, 800, 810), 1.0, (0, 0), True)
    result = displays.build([left, right], version=2)
    monkeypatch.setattr(displays, "current", lambda: result)
    monkeypatch.setattr(displays, "usable", lambda version: version == 2)
    monkeypatch.setattr(displays, "revision", lambda: 2)
    return result


def test_physical_crop_is_dpi_scaled_and_stops_at_monitor_edge(layout):
    assert point(RECT, 0, 0) == (-1200, 0)
    assert point(RECT, 1000, 1000) == (799, 799)
    x, y, w, h, scale = si._patch_bounds(RECT, (-201, 400))
    assert x + w == -200 and y >= 0 and h > 47 and scale == 1.5
    assert si._patch_bounds(RECT, (500, 400))[2:] == (77, 47, 1.0)
    with pytest.raises(ValueError):
        si._point_on_display(RECT, (-10, 400))
    with pytest.raises(ValueError):
        si._point_on_display(RECT, (800, 1))


def test_window_projection_matches_display_patch_not_covering_content(layout):
    raw = np.zeros((400, 1000), np.uint8)
    raw[:, :500] = 195
    visible = np.full((47, 77), 192, np.uint8)
    assert si._aligned(raw, RECT, (-600, 300), visible)
    assert not si._aligned(raw, RECT, (-600, 300), np.zeros_like(visible))
    assert not si._aligned(raw, RECT, (550, 300), visible)


@pytest.mark.parametrize("mismatch", ["none", "id", "pid", "caption", "password", "bounds"])
def test_hit_chain_requires_original_control_and_owner(mismatch):
    root = NS(
        CurrentProcessId=52,
        CurrentIsPassword=False,
        CurrentIsOffscreen=False,
        CurrentClassName="Frame",
    )
    button = NS(
        CurrentProcessId=53 if mismatch == "pid" else 52,
        CurrentIsPassword=mismatch == "password",
        CurrentIsEnabled=True,
        CurrentIsOffscreen=False,
        CurrentClassName="Button",
        CurrentControlType=1,
        CurrentName="Alpha" if mismatch != "caption" else "Beta",
        CurrentBoundingRectangle=NS(
            left=0, top=0, right=15 if mismatch == "bounds" else 150, bottom=80
        ),
        GetRuntimeId=lambda: (12, 15 if mismatch == "id" else 13),
    )
    api = NS(
        ElementFromHandle=lambda h: root,
        ElementFromPoint=lambda xy: button,
        CompareElements=lambda x, y: x is y,
        RawViewWalker=NS(GetParentElement=lambda n: root),
    )
    lib = NS(UIA_EditControlTypeId=2, UIA_ComboBoxControlTypeId=3, UIA_DocumentControlTypeId=4)
    hint = {"name": "Alpha", "role": "button", "runtime_id": (12, 13)}
    assert si._same_control(api, lib, WINDOW, (20, 25), hint) == (mismatch == "none")


def test_fallback_requires_same_foreground_child_and_nonpassword_status(monkeypatch):
    state = NS(focus=43, menu=0, move=0, caret=0)
    gui = NS(
        GetForegroundWindow=lambda: 42,
        GetAncestor=lambda h, mode: 42,
        IsWindowVisible=lambda h: True,
        IsWindowEnabled=lambda h: True,
        GetClassName=lambda h: "CustomComposer",
        IsChild=lambda h, c: False,
    )
    user = NS(GetGUIThreadInfo=lambda *a: True)
    monkeypatch.setattr(
        si, "ctypes", NS(sizeof=lambda obj: 64, byref=lambda obj: obj, windll=NS(user32=user))
    )
    monkeypatch.setattr(si, "gui", gui)
    monkeypatch.setattr(si, "win32process", NS(GetWindowThreadProcessId=lambda h: (8, 52)))
    monkeypatch.setattr(si, "_at", lambda pt: 43)
    monkeypatch.setattr(si.accessibility, "_ThreadInfo", lambda: state)
    monkeypatch.setattr(si.accessibility, "_native_password", lambda: False)
    monkeypatch.setattr(si.accessibility, "_query", Mock(side_effect=si._NoAutomation))
    token, verified = si._field(WINDOW, clicked_focus=(150, 90))
    assert token[:2] == ("native", 43) and not verified
    state.focus = 44
    with pytest.raises(ValueError):
        si._field(WINDOW, token, clicked_focus=(150, 90))
    state.focus = 43
    monkeypatch.setattr(si.accessibility, "_native_password", lambda: True)
    with pytest.raises(ValueError):
        si._field(WINDOW, token, clicked_focus=(150, 90))


def test_explicit_password_refusal_cannot_fall_back_to_native(monkeypatch):
    monkeypatch.setattr(si.accessibility, "_native_password", lambda: False)
    monkeypatch.setattr(si.accessibility, "_query", Mock(side_effect=ValueError("protected")))
    monkeypatch.setattr(si, "_native_focus", forbidden)
    with pytest.raises(ValueError):
        si._field(WINDOW, clicked_focus=(21, 31))
    with pytest.raises(ValueError):
        si._check_key_focus(WINDOW)


@pytest.fixture
def worker(layout):
    runtime = NS(
        armed=True,
        generation=8,
        fence=threading.Event(),
        worker_stopped=lambda t, e: False,
        io=NS(
            target=42,
            foreground=lambda: 42,
            window_at=lambda x, y: 42,
            window_info=lambda h: dict(WINDOW),
        ),
        screen=NS(permitted=lambda h: h == 42),
    )
    return NS(
        runtime=runtime,
        display_revision=2,
        generation=8,
        speech_revision=3,
        rectangle=RECT,
        outdated_action=lambda: False,
    )


def test_scroll_no_duplicate_capture_and_one_checked_delivery(worker, monkeypatch):
    events = []
    monkeypatch.setattr(si.mss, "MSS", forbidden)

    def deliver(io, win, rect, action, xy, *, cancelled, check, steps):
        assert action == "scroll" and not cancelled()
        check()
        check()
        events.append((xy, steps))

    monkeypatch.setattr(pointer, "perform", deliver)
    si._send.__wrapped__(worker, WINDOW, RECT, "scroll", (20, 10), {"steps": 2}, 3, threading.Event())
    assert events == [((20, 10), 2)]


@pytest.mark.parametrize("failure", ["focus", "revised", "readback"])
def test_no_enter_after_switched_editor_or_interruption(worker, monkeypatch, failure):
    device = NS(press=Mock(), type_text=Mock())
    monkeypatch.setattr(si, "NativeDesktop", lambda: device)
    monkeypatch.setattr(si, "time", NS(sleep=lambda _: None))

    def field(win, expected=None, verify=None, **options):
        if device.type_text.called and failure == "focus":
            raise ValueError("changed")
        if verify is not None and failure == "readback":
            assert options["submitting"]
            raise ValueError("mismatch")
        return (2, 3), False

    def revise(_):
        if failure == "revised":
            worker.speech_revision += 1

    monkeypatch.setattr(si, "_field", field)
    device.type_text.side_effect = revise
    # A revised request stops the turn. A moved focus or a wrong read-back fails only this
    # step (PartialInput): the task goes on from a fresh view, nothing is re-sent or submitted.
    expected = InterruptedError if failure == "revised" else si.PartialInput
    with pytest.raises(expected):
        si._keys.__wrapped__(
            worker, WINDOW, None, {"text": "x" * 48, "submit": "enter"}, 3, threading.Event()
        )
    device.press.assert_not_called()
    assert device.type_text.call_count == (2 if failure == "readback" else 1)


@pytest.fixture
def motion(layout, monkeypatch):
    state = NS(now=12.0, pos=(-880, 300), moves=[], events=[], cancelled=False)

    def tick(delta):
        state.now += delta

    def emit(*events, release=False):
        for event in events:
            if event[0] == "move":
                state.pos = event[1]
                state.moves.append(state.pos)
            else:
                state.events.append((event[0], release))
        tick(0.004)

    device = NS(_point=lambda x, y: ("move", (x, y)), _emit=emit, close=Mock())
    monkeypatch.setattr(pointer.native, "NativeDesktop", lambda: device)
    monkeypatch.setattr(pointer.native, "_physical", nullcontext)
    monkeypatch.setattr(pointer.native, "_mouse", lambda flag, data=0: (flag, data))
    monkeypatch.setattr(pointer.native, "_send", forbidden)
    monkeypatch.setattr(pointer, "_owner", lambda point: 52)
    monkeypatch.setattr(pointer, "_held", lambda ignore: False)
    monkeypatch.setattr(pointer, "perf_counter", lambda: state.now)
    monkeypatch.setattr(pointer, "time", NS(sleep=tick))
    monkeypatch.setattr(pointer, "win32api", NS(GetCursorPos=lambda: state.pos))
    monkeypatch.setattr(pointer.window_ops, "_identify", lambda w: NS(hwnd=42, pid=52, created=70))
    state.io = NS(
        target=42,
        _created=70,
        window_rect=lambda _: RECT,
        foreground=lambda: 42,
        window_info=lambda _: dict(WINDOW),
        window_at=lambda x, y: 42,
    )
    return state


def test_absolute_motion_clock_compensates_per_event_cost(motion):
    goal = (-280, 400)
    duration = sum(wait for _, wait in pointer._motion(motion.pos, goal, scale=1.5))
    before = motion.now
    pointer.perform(motion.io, WINDOW, RECT, "move", goal)
    assert motion.now - before == pytest.approx(duration + 0.004)
    assert motion.pos == goal and not motion.events


def test_only_unpressed_motion_can_cross_a_gap(motion, layout):
    target = (340, 460)
    pointer.perform(motion.io, WINDOW, RECT, "move", target)
    assert motion.pos == target
    assert all(layout.at(*point) for point in motion.moves)
    with pytest.raises(ValueError):
        pointer.perform(motion.io, WINDOW, RECT, "drag", target, end=(-600, 300))
    assert not motion.events


def test_stroke_rejects_mismatched_first_point_before_button_down(motion):
    with pytest.raises(ValueError):
        pointer.perform(motion.io, WINDOW, RECT, "stroke", motion.pos, points=[(-400, 1), (-400, 2)])
    assert not motion.moves and not motion.events


def test_cancellation_during_stroke_releases_button_without_further_moves(motion):
    start = motion.pos

    def cancelled():
        return len(motion.moves) >= 2

    with pytest.raises(InterruptedError):
        pointer.perform(
            motion.io, WINDOW, RECT, "stroke", start, points=(start, (-600, 300)), cancelled=cancelled
        )
    assert len(motion.moves) == 2
    assert motion.events == [
        (pointer.C.MOUSEEVENTF_LEFTDOWN, False),
        (pointer.C.MOUSEEVENTF_LEFTUP, True),
    ]


def test_a_single_value_into_a_spreadsheet_cell_is_committed(worker, monkeypatch):
    device = NS(press=Mock(), type_text=Mock(), _guard=Mock())
    monkeypatch.setattr(si, "NativeDesktop", lambda: device)
    monkeypatch.setattr(si, "time", NS(sleep=lambda _: None))
    monkeypatch.setattr(
        si.accessibility, "_query", lambda fn, *a: ("D1", False) if fn is si._grid_start else fn is si._grid_cell
    )
    monkeypatch.setattr(si, "_responsive", lambda hwnd: True)
    monkeypatch.setattr(si, "_grid_focus", lambda win: True)
    monkeypatch.setattr(si, "time", NS(sleep=lambda _: None, monotonic=lambda: 0.0))
    monkeypatch.setattr(si, "_field", lambda *a, **k: pytest.fail("a cell is not a text field"))
    si._keys.__wrapped__(worker, WINDOW, None, {"text": "金额"}, 3, threading.Event())
    device.type_text.assert_called_once_with("金额")
    device.press.assert_called_once_with("enter")  # never left in edit mode



def test_a_busy_spreadsheet_is_not_typed_into_blindly(worker, monkeypatch):
    device = NS(press=Mock(), type_text=Mock(), _guard=Mock())
    monkeypatch.setattr(si, "NativeDesktop", lambda: device)
    monkeypatch.setattr(si, "_grid_focus", lambda win: None)
    with pytest.raises(ValueError, match="表格正忙"):
        si._keys.__wrapped__(worker, WINDOW, None, {"text": "金额"}, 3, threading.Event())
    device.type_text.assert_not_called()



def test_a_filled_cell_is_not_typed_over_unless_replacing(worker, monkeypatch):
    device = NS(press=Mock(), type_text=Mock(), _guard=Mock())
    monkeypatch.setattr(si, "NativeDesktop", lambda: device)
    monkeypatch.setattr(si, "_grid_focus", lambda win: True)
    monkeypatch.setattr(si.accessibility, "_query", lambda fn, *a: ("A2", True) if fn is si._grid_start else True)
    with pytest.raises(ValueError, match="A2 已有内容"):
        si._keys.__wrapped__(worker, WINDOW, None, {"text": "金额"}, 3, threading.Event())
    device.type_text.assert_not_called()


def test_sheet_cells_lists_nonempty_visible_cells_row_by_row():
    from types import SimpleNamespace as NS

    from galfdesk import accessibility

    class Items:
        def __init__(self, cells):
            self.cells = cells
            self.Length = len(cells)

        def GetElement(self, i):
            name, value, cls = self.cells[i]
            return NS(CachedName=name, CachedClassName=cls, GetCachedPropertyValue=lambda _id, v=value: v)

    cells = [("A", None, "XLSpreadsheetHeader"), ("A1", "商品", "XLSpreadsheetCell"), ("B1", "单价", "XLSpreadsheetCell"),
             ("A2", "商品1", "XLSpreadsheetCell"), ("B2", "12.5", "XLSpreadsheetCell"), ("C2", "", "XLSpreadsheetCell"),
             ("A11", "商品10", "XLSpreadsheetCell"), ("D12", " ", "XLSpreadsheetCell")]
    grid = NS(FindAllBuildCache=lambda scope, cond, req: Items(cells))
    focus = NS(CurrentClassName="XLSpreadsheetCell", CurrentProcessId=7, CurrentName="A1")
    api = NS(
        GetFocusedElement=lambda: focus,
        ElementFromHandle=lambda h: NS(CurrentProcessId=7),
        RawViewWalker=NS(GetParentElement=lambda n: grid),
        CreateCacheRequest=lambda: NS(AddProperty=lambda p: None),
        CreateTrueCondition=lambda: None,
    )
    lib = NS(TreeScope_Children=2, UIA_NamePropertyId=1, UIA_ValueValuePropertyId=2, UIA_ClassNamePropertyId=3)
    original = accessibility._app_pids
    accessibility._app_pids = lambda hwnd, pid: {7}
    try:
        sheet = accessibility._sheet_cells(api, lib, 5)
    finally:
        accessibility._app_pids = original
    assert sheet["active"] == "A1" and sheet["last_filled_row"] == 11
    assert sheet["rows"] == {"1": {"A": "商品", "B": "单价"}, "2": {"A": "商品1", "B": "12.5"}, "11": {"A": "商品10"}}


def test_a_column_of_formulas_typed_across_a_row_is_refused():
    from galfdesk import screen_input

    assert screen_input._column_typed_as_row("=B2*C2\t=B3*C3\t=B4*C4".split("\t"))
    assert not screen_input._column_typed_as_row("=B2*C2\t=C2*D2\t=SUM(B2:D2)".split("\t"))
    assert not screen_input._column_typed_as_row("=SUM(B2:B11)\t=AVERAGE(B2:B11)\t=MAX(B2:B11)".split("\t"))
    assert not screen_input._column_typed_as_row(["1", "2", "3"])
    with pytest.raises(ValueError, match="竖着填一列"):
        screen_input._grid_text({"hwnd": 1}, "=B2*C2\t=B3*C3\t=B4*C4", None, lambda: None)


def test_a_dpi_stretched_window_frame_is_enlarged_to_the_screen_size(monkeypatch):
    import numpy as np

    from galfdesk import desktop_screen

    frame = np.zeros((826, 1262, 3), np.uint8)
    frame[:661, :1010] = 200  # the window drew itself at 96 DPI in the top-left corner
    monkeypatch.setattr(desktop_screen, "_dpi_stretch", lambda hwnd: 1.25)
    out = desktop_screen._unstretch(1, frame)
    assert out.shape == frame.shape and out[800, 1240].any()  # no black margin left
    monkeypatch.setattr(desktop_screen, "_dpi_stretch", lambda hwnd: 1.0)
    assert desktop_screen._unstretch(1, frame) is frame  # an aware window is left alone
    full = np.full((826, 1262, 3), 90, np.uint8)
    monkeypatch.setattr(desktop_screen, "_dpi_stretch", lambda hwnd: 1.25)
    assert desktop_screen._unstretch(1, full) is full  # margins not empty: not virtualized


def test_a_column_fill_is_not_a_row_record():
    from types import SimpleNamespace as NS

    from galfdesk import sheet_scope

    words = sheet_scope._outside("把这张成绩表里 90 分及以上的学生姓名，按表里的顺序写到 E 列，从 E1 开始，然后保存。")
    assert not sheet_scope._entry(NS(row_locked=True), words)


def test_a_one_pixel_landing_difference_is_not_a_takeover():
    from galfdesk import physical_pointer

    assert physical_pointer._near((100, 200), (101, 199))
    assert not physical_pointer._near((100, 200), (104, 200))  # a hand on the mouse
    assert not physical_pointer._near(None, (1, 1))


def test_a_block_never_lands_on_filled_cells_unasked():
    from galfdesk import screen_input as si

    sheet = {"active": "A1", "rows": {"1": {"A": "商品", "B": "单价"}, "2": {"A": "商品1"}}}
    block = [["金额"], ["=C2*B2"], ["=C3*B3"]]
    assert si._filled_targets(sheet, block) == ["A1", "A2"]
    assert si._filled_targets({**sheet, "active": "D1"}, block) == []  # an empty column
    assert si._filled_targets(sheet, [["商品"]]) == []  # same value: nothing overwritten
    assert si._column_letters(28) == "AB" and si._column_number("AB") == 28
