"""Regression tests for modern custom-drawn apps (Feishu/Electron/Web), grounding rulers and macro input."""

import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import cv2
import numpy as np
import pytest

from galfdesk import claim_guard, diagnostics, planner, visual_marks
from galfdesk import screen_input as si
from galfdesk.runtime import Call
from galfdesk.virtual import Scene, VirtualRuntime, VirtualTurn


def test_aria_and_clicked_custom_editors_do_not_require_win32_caret(monkeypatch):
    monkeypatch.setattr(si.accessibility, "_pattern", lambda *args: None)
    lib = NS(
        UIA_EditControlTypeId=4,
        UIA_ComboBoxControlTypeId=8,
        UIA_ButtonControlTypeId=1,
        UIA_PaneControlTypeId=20,
    )
    win = dict(hwnd=10, pid=500)

    # 1. ARIA textbox on a Custom/Pane node succeeds without Win32 caret.
    aria_node = NS(
        CurrentProcessId=500,
        CurrentIsPassword=False,
        CurrentIsOffscreen=False,
        CurrentIsEnabled=True,
        CurrentClassName="Chrome_RenderWidgetHostHWND",
        CurrentAriaRole="textbox",
        CurrentControlType=20,
        GetRuntimeId=lambda: (9, 1),
    )
    api = NS(
        GetFocusedElement=lambda: aria_node,
        ElementFromHandle=lambda h: aria_node,
        CompareElements=lambda a, b: a is b,
    )
    assert si._editor(api, lib, win, None, None) == ((9, 1), False)

    # 2. Pure custom Pane (no ARIA role, no ValuePattern) succeeds right after in-window click,
    #    but fails if focus landed on a Button or if no click focused it.
    custom_pane = NS(
        CurrentProcessId=500,
        CurrentIsPassword=False,
        CurrentIsOffscreen=False,
        CurrentIsEnabled=True,
        CurrentClassName="FeishuComposerView",
        CurrentAriaRole="",
        CurrentControlType=20,
        GetRuntimeId=lambda: (9, 2),
    )
    api_pane = NS(
        GetFocusedElement=lambda: custom_pane,
        ElementFromHandle=lambda h: custom_pane,
        CompareElements=lambda a, b: a is b,
    )
    assert si._editor(api_pane, lib, win, None, None, clicked_focus=True) == ((9, 2), False)

    button_node = NS(
        CurrentProcessId=500,
        CurrentIsPassword=False,
        CurrentIsOffscreen=False,
        CurrentIsEnabled=True,
        CurrentClassName="Button",
        CurrentAriaRole="button",
        CurrentControlType=1,
        GetRuntimeId=lambda: (9, 3),
    )
    api_btn = NS(
        GetFocusedElement=lambda: button_node,
        ElementFromHandle=lambda h: button_node,
        CompareElements=lambda a, b: a is b,
    )
    monkeypatch.setattr(si.ctypes.windll.user32, "GetGUIThreadInfo", lambda *a: 0)
    with pytest.raises(ValueError):
        si._editor(api_btn, lib, win, None, None, clicked_focus=True)


def test_embedded_webview_child_process_validates_against_host_root(monkeypatch):
    monkeypatch.setattr(si.accessibility, "_pattern", lambda *args: None)
    lib = NS(UIA_EditControlTypeId=4, UIA_ComboBoxControlTypeId=8)
    host_root = NS(CurrentProcessId=100, CurrentIsPassword=False)
    child_edit = NS(
        CurrentProcessId=202,
        CurrentIsPassword=False,
        CurrentIsOffscreen=False,
        CurrentIsEnabled=True,
        CurrentClassName="Edit",
        CurrentAriaRole="textbox",
        CurrentControlType=4,
        GetRuntimeId=lambda: (7, 8),
    )
    parents = {id(child_edit): host_root}
    api = NS(
        GetFocusedElement=lambda: child_edit,
        ElementFromHandle=lambda h: host_root,
        CompareElements=lambda a, b: a is b,
        RawViewWalker=NS(GetParentElement=lambda n: parents.get(id(n))),
    )
    assert si._editor(api, lib, {"hwnd": 5, "pid": 100}, None, None) == ((7, 8), False)


@pytest.mark.asyncio
async def test_system_pointer_exposes_extended_keys_and_macro_write_text(monkeypatch):
    r_sys = VirtualRuntime(Mock(), None, Mock(), model_led=True, allowed={}, system_pointer=True)
    r_bg = VirtualRuntime(Mock(), None, Mock(), model_led=True, allowed={}, system_pointer=False)
    try:
        sys_schema = VirtualTurn.schema_for(r_sys)
        bg_schema = VirtualTurn.schema_for(r_bg)
        assert {"x", "y", "submit"} <= set(sys_schema["write_text"]["properties"])
        assert "x" not in bg_schema["write_text"]["properties"]
        assert "ctrl+z" in sys_schema["press"]["properties"]["keys"]["enum"]
        assert "esc" in sys_schema["press"]["properties"]["keys"]["enum"]
        assert "ctrl+z" not in bg_schema["press"]["properties"]["keys"]["enum"]

        r_sys.armed = True
        r_sys.io = NS(
            target=15,
            foreground=lambda: 15,
            last_value_verified=False,
            keys=("enter",),
            close=Mock(),
        )
        t = VirtualTurn(r_sys, r_sys.generation)
        t.target = dict(hwnd=15, pid=22, exe="feishu.exe", title="飞书")
        t.rectangle = (100, 200, 1001, 501)
        t.identity = lambda win, active=True: win["hwnd"]
        t.hit = lambda xy: xy
        t.confirm = AsyncMock()

        clicks = []
        typed = []

        async def fake_perform(turn, action, xy, **opts):
            clicks.append((action, xy))
            turn._clicked_focus = (15, 100.0)

        def fake_keys(turn, win, elem, args, revision, abort, clicked_focus=False):
            typed.append((args, clicked_focus))
            return False

        monkeypatch.setattr(si, "perform", fake_perform)
        monkeypatch.setattr(si, "_keys", fake_keys)
        msg = await t.dispatch_control(
            "write_text", {"x": 500, "y": 800, "text": "你好飞书", "submit": "enter"}
        )
        assert clicks == [("click", (600, 600))]
        assert typed and typed[0][1] is True and typed[0][0]["text"] == "你好飞书"
        assert "回车" in msg
    finally:
        await r_sys.shutdown()
        await r_bg.shutdown()


@pytest.mark.asyncio
async def test_desktop_click_autobinds_target_window_when_unbound(monkeypatch):
    win = dict(hwnd=88, pid=33, exe="feishu.exe", title="飞书")
    io = NS(
        target=0,
        virtual_rect=lambda: (0, 0, 2001, 1001),
        window_at=lambda x, y: 88 if (x, y) == (1000, 500) else 0,
        window_info=lambda h: win.copy() if h == 88 else {},
        window_rect=lambda h: (600, 200, 800, 600),
        foreground=lambda: 88,
        close=Mock(),
    )
    r = VirtualRuntime(Mock(), None, Mock(), native=io, model_led=True, share=True, system_pointer=True)
    r.armed = True
    r.screen.desktop = NS(rect=(0, 0, 2001, 1001), close=AsyncMock())
    t = VirtualTurn(r, r.generation)
    t.confirm = AsyncMock()

    async def fake_focus(turn, target):
        io.target = target["hwnd"]
        r.screen.window.bind(target["hwnd"])

    r.focus = AsyncMock(side_effect=fake_focus)
    performed = AsyncMock()
    monkeypatch.setattr(si, "perform", performed)
    try:
        await si.pointer_action(t, "click_point", {"x": 500, "y": 500}, None)
        assert t.target == win and t.rectangle == (600, 200, 800, 600)
        performed.assert_awaited_once()
        assert performed.await_args.args[2] == (1000, 500)
    finally:
        await r.shutdown()


@pytest.mark.asyncio
async def test_scene_sends_pure_window_frame_when_bound():
    from galfdesk.media import Frame

    io = NS(virtual_rect=lambda: (0, 0, 1920, 1080), windows=lambda: [])
    scene = Scene(io, set(), None, share=True)
    win_img = np.full((300, 400, 3), 90, dtype=np.uint8)
    _, buf = cv2.imencode(".jpg", win_img)
    raw = buf.tobytes()
    scene.window.hwnd = 42
    scene.window.get = AsyncMock(return_value=Frame(raw, 1, "目标窗口", 400, 300))
    scene.desktop.get = AsyncMock(side_effect=AssertionError("should not merge desktop when bound"))
    frame = await scene.get()
    assert frame.width == 400 and frame.height == 300 and frame.jpeg == raw


def test_visual_marks_renders_rulers_and_badges_without_mutating_canvas():
    canvas = np.full((360, 640, 3), 40, dtype=np.uint8)
    _, encoded = cv2.imencode(".jpg", canvas)
    raw = encoded.tobytes()
    snapshot = {
        "controls": [
            {"id": 1, "role": "button", "name": "发送", "xy": (850, 900)},
            {"id": 2, "role": "edit", "name": "输入框", "xy": (500, 880)},
        ]
    }
    marked = visual_marks.annotate(raw, snapshot, "window")
    assert marked != raw
    decoded = cv2.imdecode(np.frombuffer(marked, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert decoded.shape == (360, 640, 3)
    assert not np.array_equal(decoded, canvas)
    # Canvas drawing mode and non-window scopes stay untouched.
    assert visual_marks.annotate(raw, {**snapshot, "canvas": {"space": "page"}}, "window") == raw
    assert visual_marks.annotate(raw, snapshot, "desktop") == raw


@pytest.mark.asyncio
async def test_view_description_answer_not_blocked_when_relation_omitted():
    io = NS(
        target=10,
        window_info=lambda h: {"hwnd": 10, "pid": 20, "exe": "feishu.exe", "title": "飞书"},
        close=Mock(),
    )
    r = VirtualRuntime(Mock(), None, Mock(), native=io, model_led=True, allowed={10: 20})
    r.armed = True
    t = VirtualTurn(r, r.generation, text="帮我看一下飞书窗口显示了什么")
    t.target = {"hwnd": 10, "pid": 20, "exe": "feishu.exe", "title": "飞书"}
    t.observe = AsyncMock(return_value={"active": "飞书"})
    try:
        assert claim_guard.reports_current_view("当前界面显示了飞书的消息列表和三个联系人。")
        assert not claim_guard.reports_current_view("我已经帮你点击并发送了消息。")
        t.control.begin_plan({"name": "answer", "objective": "查看当前窗口内容"}, "window")
        ok_reply = await t.apply(
            [Call("a1", "answer", json.dumps({"text": "当前界面显示了飞书的消息列表。"}))]
        )
        assert ok_reply["ok"] and t.result["mode"] == "answer"
    finally:
        await r.shutdown()


def test_diagnostics_classifies_specific_guard_causes():
    turn = NS(
        first_action=None,
        last_failure="当前窗口没有已核实的编辑焦点，请先点击输入框",
        runtime=NS(error="", system_pointer=True),
        started=0.0,
        trail=[("write_text", False)],
    )
    token = diagnostics.begin(turn, planner.Planner("输入测试"))
    row = diagnostics.end(token, turn, "failed")
    assert row["cause"] == "input_focus"


@pytest.mark.asyncio
async def test_system_pointer_subtle_write_does_not_lock_out_send_tools(monkeypatch):
    from galfdesk.feedback import Watch

    win = dict(hwnd=15, pid=22, exe="Feishu.exe", title="飞书")
    io = NS(
        target=15,
        window_info=lambda h: win.copy(),
        window_rect=lambda h: (0, 0, 1200, 800),
        foreground=lambda: 15,
        last_value_verified=False,
        close=Mock(),
    )
    r = VirtualRuntime(
        Mock(), None, Mock(), native=io, model_led=True, allowed={15: 22}, system_pointer=True
    )
    r.armed = True
    t = VirtualTurn(r, r.generation, text="跟他说你好")
    t.target = win.copy()
    t.rectangle = (0, 0, 1200, 800)
    t.observe = AsyncMock(return_value={"active": "飞书", "user_view": "active", "controls": []})
    t.dispatch_control = AsyncMock(return_value="已在原窗口输入")
    # Simulate subtle short text ("你好") where Watch.poll returns empty string.
    monkeypatch.setattr(
        Watch, "begin", AsyncMock(return_value=NS(name="write_text", poll=AsyncMock(return_value="")))
    )
    try:
        t.control.begin_plan(
            {"name": "write_text", "arguments": {"x": 500, "y": 920, "text": "你好"}}, "window"
        )
        reply = await t.apply(
            [Call("w1", "write_text", json.dumps({"x": 500, "y": 920, "text": "你好"}))]
        )
        assert reply["ok"]
        assert t.pending_change is None and "write_text" not in t.uncertain
        # Subsequent press('enter') or click_point on the Send button must remain permitted!
        t.control.begin_plan({"name": "press", "arguments": {"keys": "enter"}}, "window")
        send_reply = await t.apply([Call("p1", "press", json.dumps({"keys": "enter"}))])
        assert send_reply["ok"]
    finally:
        await r.shutdown()


@pytest.mark.asyncio
async def test_virtual_pointer_snaps_nearby_uia_and_allows_default_web_write():
    r = VirtualRuntime(Mock(), None, Mock(), model_led=True, allowed={10: 20}, system_pointer=False)
    r.armed = True
    r.screen.in_web = True
    r.screen.window.rect = (0, 0, 1001, 1001)
    t = VirtualTurn(r, r.generation)
    t.target = dict(hwnd=10, pid=20, exe="Feishu.exe", title="飞书")
    t.rectangle = (0, 0, 1001, 1001)
    t.identity = lambda win, active=True: win["hwnd"]
    t.hit = lambda xy: xy
    t.confirm = AsyncMock()
    btn = dict(role="button", name="工作台", x=100, y=200, runtime_id=(1, 2), in_document=True)
    inp = dict(role="edit", name="搜索", x=300, y=50, runtime_id=(1, 3), in_document=True)
    t.elements = {1: btn, 2: inp}
    r.inject = AsyncMock()
    try:
        # 1. click_point off by 14px still snaps to button #1 via background web_action!
        msg = await t.dispatch_control("click_point", {"x": 114, "y": 192})
        assert "工作台" in msg
        assert r.inject.await_args.args[1] == r.io.web_action
        # 2. write_text without explicit mode="replace" still dispatches via background web_action!
        r.inject.reset_mock()
        msg2 = await t.dispatch_control("write_text", {"id": 2, "text": "周报"})
        assert "网页输入" in msg2
        assert r.inject.await_args.args[1] == r.io.web_action
    finally:
        await r.shutdown()


@pytest.mark.asyncio
async def test_win11_paint_aliases_and_present_target_autolaunch():
    from galfdesk import launcher

    assert launcher.canonical_name("画图工具") == "画图"
    assert launcher.canonical_name("系统画图") == "画图"
    assert launcher.canonical_name("截图工具") == "截图工具"

    io = NS(target=0, windows=lambda: [], close=Mock())
    r = VirtualRuntime(Mock(), None, Mock(), native=io, model_led=True, share=True)
    r.armed = True
    t = VirtualTurn(r, r.generation, text="帮我打开画图工具")
    t.resolve_target = AsyncMock(return_value=None)
    launched_win = {"hwnd": 77, "pid": 88, "exe": "mspaint.exe", "title": "无标题 - 画图"}

    async def fake_operate(name, args):
        assert name == "open_app" and args == {"name": "画图工具"}
        t.target = launched_win

    t.operate = AsyncMock(side_effect=fake_operate)
    t.present_selected = AsyncMock(return_value="mspaint 已切到前台。")
    try:
        out = await t.present_target("画图工具")
        assert out == "mspaint 已切到前台。"
        t.operate.assert_awaited_once()
        t.present_selected.assert_awaited_once_with(launched_win)
    finally:
        await r.shutdown()


def test_page_pen_replace_last_and_all_only_deletes_owned_shapes(monkeypatch):
    from contextlib import contextmanager

    from galfdesk import page_binding, page_pen

    class FakeShape:
        def __init__(self, sid, container):
            self.Id = sid
            self._container = container
            self.Fill = NS(Visible=0)
            self.Line = NS(Visible=-1, Weight=1.0, ForeColor=NS(RGB=0))

        def Delete(self):
            self._container.remove(self)

    class FakeShapes:
        def __init__(self, initial_ids):
            self._items = []
            for i in initial_ids:
                self._items.append(FakeShape(i, self._items))
            self._next_id = 200

        @property
        def Count(self):
            return len(self._items)

        def Item(self, idx):
            return self._items[idx - 1]

        def AddLine(self, x1, y1, x2, y2):
            self._next_id += 1
            s = FakeShape(self._next_id, self._items)
            self._items.append(s)
            return s

    shapes = FakeShapes([101])  # 101 is pre-existing user content
    slide = NS(Shapes=shapes)
    identity = NS(
        root=9001,
        pid=42,
        slide_id=256,
        width=960.0,
        height=540.0,
        count=1,
        blank=False,
    )

    @contextmanager
    def fake_active_page(win):
        yield NS(), NS(), slide, identity

    monkeypatch.setattr(page_binding, "active_page", fake_active_page)
    monkeypatch.setattr(page_binding, "check_page", lambda *a: None)
    page_pen._OWNED_BATCHES.pop((9001, 256), None)
    turn = NS(runtime=NS(worker_stopped=lambda *a: False))
    win = {"hwnd": 9001, "pid": 42, "exe": "POWERPNT.EXE", "title": "演示文稿1"}

    try:
        # Batch 1: house (2 lines -> IDs 201, 202)
        c1, e1 = page_pen._run(
            turn, win, identity, (((100, 500), (500, 500)), ((500, 500), (500, 800))), None
        )
        assert (c1, e1) == (2, 0)
        # Batch 2: misplaced chimney (1 line -> ID 203)
        c2, e2 = page_pen._run(turn, win, identity, (((700, 200), (700, 350)),), None)
        assert (c2, e2) == (1, 0)
        assert [s.Id for s in shapes._items] == [101, 201, 202, 203]

        # Replace 'last': removes only ID 203 (misplaced chimney), keeps user 101 + house 201,202
        c3, e3 = page_pen._run(
            turn, win, identity, (((450, 200), (450, 350)),), None, replace_mode="last"
        )
        assert (c3, e3) == (1, 1)
        assert [s.Id for s in shapes._items] == [101, 201, 202, 204]

        # Replace 'all': removes assistant shapes (201, 202, 204) while preserving user shape 101!
        c4, e4 = page_pen._run(
            turn, win, identity, (((200, 200), (800, 800)),), None, replace_mode="all"
        )
        assert (c4, e4) == (1, 3)
        assert [s.Id for s in shapes._items] == [101, 205]
    finally:
        page_pen._OWNED_BATCHES.pop((9001, 256), None)


@pytest.mark.asyncio
async def test_spoken_plan_hands_off_draw_path_directly_to_planner():
    from galfdesk.live import Question, SpokenPlan

    q = Question("q-draw", transcript="在房子上加个烟囱")
    q.calls.put_nowait(
        [{"call_id": "c1", "name": "draw_path", "arguments": '{"strokes":"500,200 500,300"}'}]
    )
    live = NS(
        running=True,
        _grace={},
        _expired=lambda _q: False,
        note=Mock(),
        output=AsyncMock(),
        history=[],
        turn=None,
        last_result=None,
    )
    plan = SpokenPlan(live, q)
    plan.handoff = AsyncMock()
    turn = NS(
        result=None,
        runtime=NS(enhance=True, model_led=True),
        trail=[],
        check=lambda: None,
        apply=AsyncMock(
            side_effect=AssertionError("blind spoken draw_path should not execute before Planner")
        ),
    )
    await plan.run(turn, audio=False)
    plan.handoff.assert_awaited_once()
    turn.apply.assert_not_awaited()


@pytest.mark.asyncio
async def test_system_pointer_canvas_stroke_routes_through_physical_pointer(monkeypatch):
    io = NS(
        target=55,
        foreground=lambda: 55,
        close=Mock(),
    )
    r = VirtualRuntime(Mock(), None, Mock(), native=io, model_led=True, system_pointer=True)
    r.armed = True
    r.screen.window.rect = (100, 100, 801, 601)
    r.screen.window.get = AsyncMock(side_effect=[NS(serial=1), NS(serial=2)])
    t = VirtualTurn(r, r.generation)
    t.target = {"hwnd": 55, "pid": 66, "exe": "mspaint.exe", "title": "无标题 - 画图"}
    t.rectangle = (100, 100, 801, 601)
    t.identity = lambda win, active=True: win["hwnd"]
    t.hit = lambda xy: xy
    performed = AsyncMock()
    monkeypatch.setattr(si, "perform", performed)
    try:
        out = await t._stroke("0,0 500,500 1000,1000")
        assert "已绘制连续笔迹" in out
        performed.assert_awaited_once_with(
            t, "stroke", (100, 100), points=((100, 100), (500, 400), (900, 700))
        )
    finally:
        await r.shutdown()


def test_background_surface_point_allows_non_edit_child_pane(monkeypatch):
    from galfdesk import background as bg

    desk = bg.BackgroundDesktop()
    root = bg._Window(hwnd=100, pid=7, tid=1, cls="pptframeclass", control_id=0)
    pane = bg._Window(hwnd=101, pid=7, tid=1, cls="mdiClient", control_id=0)
    edit = bg._Window(hwnd=102, pid=7, tid=1, cls="edit", control_id=0)

    monkeypatch.setattr(desk, "_validate", lambda item=None: root)
    monkeypatch.setattr(desk, "foreground", lambda: 100)
    monkeypatch.setattr(desk, "window_at", lambda x, y: 100)
    monkeypatch.setattr(bg.gui, "GetWindow", lambda hwnd, rel: 0 if rel == bg.C.GW_OWNER else 101)
    monkeypatch.setattr(bg.accessibility, "empty_surface", lambda hwnd, x, y: True)

    monkeypatch.setattr(desk, "_at_point", lambda x, y: (pane, (50, 60)))
    assert desk.check_surface_point(400, 300) == (pane, (50, 60))

    monkeypatch.setattr(desk, "_at_point", lambda x, y: (edit, (50, 60)))
    with pytest.raises(ValueError, match="输入框"):
        desk.check_surface_point(400, 300)


def test_passthrough_own_overlays_unconditionally_makes_excluded_windows_transparent(monkeypatch):
    styles = {18680602: si.C.WS_EX_LAYERED | si.C.WS_EX_TOPMOST}
    monkeypatch.setattr(si.gui, "IsWindow", lambda h: h in styles)
    monkeypatch.setattr(si.gui, "IsWindowVisible", lambda h: h in styles)
    monkeypatch.setattr(si.gui, "GetWindowLong", lambda h, _: styles[h])

    def set_long(h, _, val):
        styles[h] = val

    monkeypatch.setattr(si.gui, "SetWindowLong", set_long)
    rt = NS(screen=NS(excluded={18680602}))

    # Even when target point (1024, 650) is below the island's initial rect, the island is made transparent
    # during the operation so cursor start/glide/expansion can never self-occlude!
    with si._passthrough_own_overlays(rt, ((1024, 650),)):
        assert styles[18680602] & si.C.WS_EX_TRANSPARENT
    assert not (styles[18680602] & si.C.WS_EX_TRANSPARENT)


def test_physical_pointer_glide_allows_unpressed_transit_over_popups(monkeypatch):
    from contextlib import nullcontext

    from galfdesk import physical_pointer as pp

    rect = (0, 0, 2000, 1200)
    start = (1000, 30)  # On top island / popup
    target = (1000, 600)  # Unobstructed PowerPoint canvas
    win = dict(hwnd=13, pid=14, title="演示文稿1 - PowerPoint", exe="POWERPNT.EXE")
    state = NS(cursor=start, moves=[], events=[])

    # Top strip y < 160 is covered by an overlay (hwnd=99, pid=999), while target y=600 is hwnd=13, pid=14.
    io = NS(
        target=13,
        _created=100,
        foreground=lambda: 13,
        window_rect=lambda _: rect,
        window_info=lambda _: win.copy(),
        window_at=lambda x, y: 99 if y < 160 else 13,
    )

    def emit(*events, release=False):
        for ev in events:
            if ev[0] == "move":
                state.cursor = ev[1]
                state.moves.append(ev[1])
            else:
                state.events.append(ev)

    device = NS(_point=lambda x, y: ("move", (x, y)), _emit=emit, close=Mock())
    monkeypatch.setattr(pp.native, "NativeDesktop", lambda: device)
    monkeypatch.setattr(pp.native, "_physical", nullcontext)
    monkeypatch.setattr(pp.native, "_mouse", lambda flag, data=0: (flag, data))
    monkeypatch.setattr(pp.native, "_at", lambda pt: 99 if pt.y < 160 else 13)
    monkeypatch.setattr(
        pp,
        "win32process",
        NS(GetWindowThreadProcessId=lambda h: (1, 999 if h == 99 else 14)),
    )
    monkeypatch.setattr(
        pp,
        "win32api",
        NS(GetCursorPos=lambda: state.cursor, GetAsyncKeyState=lambda _: 0),
    )
    monkeypatch.setattr(pp, "displays", NS(revision=lambda: 1, usable=lambda _: True))
    monkeypatch.setattr(
        pp.window_ops,
        "_identify",
        lambda w: NS(hwnd=w["hwnd"], pid=w["pid"], exe=w["exe"], created=100),
    )
    monkeypatch.setattr(pp, "time", NS(sleep=Mock()))

    # 1. Unpressed approach from y=30 (overlay) to y=600 (clear target) succeeds!
    pp.perform(io, win, rect, "click", target)
    assert state.cursor == target and len(state.events) == 2

    # 2. Clicking directly on the occluded region y=80 still fails before motion!
    state.events.clear()
    with pytest.raises(ValueError, match="遮挡"):
        pp.perform(io, win, rect, "click", (1000, 80))
    assert not state.events


@pytest.mark.asyncio
async def test_page_pen_clear_page_wipes_all_shapes_only_on_explicit_clear_intent(monkeypatch):
    from contextlib import contextmanager

    from galfdesk import page_binding, page_pen

    assert page_pen.paths("clear") == ()

    class FakeShape:
        def __init__(self, sid, container):
            self.Id = sid
            self._container = container

        def Delete(self):
            self._container.remove(self)

    class FakeShapes:
        def __init__(self, ids):
            self._items = []
            for i in ids:
                self._items.append(FakeShape(i, self._items))

        @property
        def Count(self):
            return len(self._items)

        def Item(self, idx):
            return self._items[idx - 1]

    shapes = FakeShapes([101, 102, 103])  # Drawn before restart (not in _OWNED_BATCHES)
    slide = NS(Shapes=shapes)
    identity = NS(root=9002, pid=42, slide_id=257, width=960.0, height=540.0, count=3, blank=False)

    @contextmanager
    def fake_active_page(win):
        yield NS(), NS(), slide, identity

    monkeypatch.setattr(page_binding, "active_page", fake_active_page)
    monkeypatch.setattr(page_binding, "check_page", lambda *a: None)
    page_pen._OWNED_BATCHES.pop((9002, 257), None)

    win = {"hwnd": 9002, "pid": 42, "exe": "POWERPNT.EXE", "title": "演示文稿1"}
    turn = NS(
        target=win,
        page_identity=identity,
        text="你帮我把这个房子清空，画板清空",
        transcript="",
        original_request="",
        model_objective="",
        speech_additions=(),
        ink_count=0,
        runtime=NS(screen=NS(allowed=None), worker_stopped=lambda *a: False),
        check=lambda: None,
        identity=lambda w: w["hwnd"],
        confirm=AsyncMock(),
    )
    msg = await page_pen.add(turn, (), replace_mode="page")
    assert shapes.Count == 0
    assert turn.ink_count == 1
    assert "已擦除/清空本页 3 处图形" in msg


@pytest.mark.asyncio
async def test_present_target_populates_unobserved_windows_and_falls_back_to_app():
    ppt = {"hwnd": 71, "pid": 23, "exe": "POWERPNT.EXE", "title": "演示文稿1 - PowerPoint"}
    io = NS(
        target=0,
        windows=lambda: [ppt],
        window_info=lambda h: ppt if h == 71 else {},
        close=Mock(),
    )
    r = VirtualRuntime(Mock(), None, Mock(), native=io, model_led=True, share=True)
    r.armed = True
    t = VirtualTurn(r, r.generation, text="帮我打开我的 PPT")
    # Simulate SpokenPlan calling present_window(app="PowerPoint", window=9) before observe() ran
    t.resolve_target = AsyncMock(return_value=ppt)
    t.present_selected = AsyncMock(return_value="powerpnt 已切到前台。")
    try:
        out = await t.present_target("PowerPoint", window=9)
        assert out == "powerpnt 已切到前台。"
        t.present_selected.assert_awaited_once_with(ppt)
    finally:
        await r.shutdown()
