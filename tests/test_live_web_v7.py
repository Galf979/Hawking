"""Exercise user-facing paths with synthetic metadata and no desktop or network calls."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import focus_guard as fg
from galfdesk.fast import match_command
from galfdesk.feedback import Watch, footprint
from galfdesk.virtual import VirtualRuntime, VirtualTurn
from galfdesk.web_actions import locate, page_shape

PAGE = dict(hwnd=10, pid=11, title="Search", exe="chrome.exe")
LINK = dict(role="hyperlink", name="Learn more", x=400, y=300, in_document=True, runtime_id=(42, 3))
EDIT = dict(role="edit", name="输入框", x=600, y=300, in_document=True, runtime_id=(42, 5))
GO = dict(role="button", name="GO", x=650, y=300, in_document=True, runtime_id=(42, 7))


@pytest.mark.parametrize(
    "text,operation,label",
    [
        ("在 Chrome 网页点击 GO 按钮", "page_click", "GO"),
        ("点击当前页面的 Learn more。", "page_click", "Learn more"),
        ("在 Chrome 网页搜索框输入 asyncio", "page_fill", "asyncio"),
        ("在搜索框输入小熊猫", "page_fill", "小熊猫"),
        ("在浏览器里点击 Downloads 链接", "page_click", "Downloads"),
    ],
)
def test_direct_page_command(text, operation, label):
    intent = match_command(text, True)
    assert (intent.operation, intent.argument) == (operation, label)


@pytest.mark.parametrize(
    "text",
    [
        "别点击 GO",
        "点击一下最大化后搜索",
        "怎么点击 GO",
        "点击付款按钮",
        "在搜索框输入甲然后点击 GO",
        "点击 GO 并确认",
    ],
)
def test_other_requests_do_not_match(text):
    assert not match_command(text, True)


def test_webbody_only():
    elements = {1: dict(EDIT, in_document=False), 2: EDIT, 3: LINK, 4: dict(LINK, in_document=False)}
    assert locate(elements, "page_fill", "hello") == 2
    assert locate(elements, "page_click", "Learn More") == 3
    with pytest.raises(ValueError, match="多个"):
        locate({**elements, 5: LINK}, "page_click", "Learn More")


def test_reindexed_or_reworded_click_one_target():
    turn = NS(elements={8: LINK}, runtime=NS(io=NS(target=10), screen=NS(rect=(0, 0, 1001, 1001))))
    assert footprint(turn, "click_control", {"id": 8}) == footprint(
        turn, "click_point", {"x": 400, "y": 300}
    )
    old = footprint(turn, "click_control", {"id": 8})
    turn.elements = {2: LINK}
    assert footprint(turn, "click_control", {"id": 2}) == old


def watch():
    return Watch(10, 11, "Search", page_shape({1: LINK}), None, "click_control", True)


def test_refresh_more_items_is_not_evidence():
    w = watch()
    assert not w.changed(PAGE, {1: LINK, 2: GO})
    assert not w.changed(dict(PAGE, hwnd=33), {1: GO})
    assert not w.changed(dict(PAGE, pid=44, title="Moved"), {})
    assert w.changed(PAGE, {1: GO})
    assert w.changed(dict(PAGE, title="Success"), {})


@pytest.mark.asyncio
async def test_waits_for_later_response_no_second_click(monkeypatch):
    mock = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", mock)
    turn = NS(
        check=Mock(),
        runtime=NS(io=NS(target=10)),
        event=Mock(),
        allowed=Mock(side_effect=[PAGE, PAGE, dict(PAGE, title="Python")]),
    )
    turn.runtime.ui_query_from_window = AsyncMock(return_value=[LINK])
    assert await watch().poll(turn) == "页面标题已变化"
    assert mock.await_count == 3
    turn.runtime.ui_query_from_window.assert_awaited_once()


@pytest.mark.asyncio
async def test_user_interrupt_while_waiting(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    turn = NS(check=Mock(side_effect=asyncio.CancelledError()), runtime=NS(), event=Mock())
    with pytest.raises(asyncio.CancelledError):
        await watch().poll(turn)


@pytest.mark.asyncio
async def test_unchanged_page_cannot_finish_or_repeat():
    r = VirtualRuntime(Mock(), None, Mock(), allowed={})
    try:
        t = VirtualTurn(r, r.generation, text="点击 Learn more")
        t.trail = [("focus_window", True), ("move", True), ("observe", True)]
        with pytest.raises(ValueError):
            t.validate_finish()
        t.trail.extend([("click_control", True), ("observe", True)])
        t.pending_change = watch()
        with pytest.raises(ValueError):
            t.validate_finish()
        t.elements = {8: LINK}
        t.unverified.add(footprint(t, "click_control", {"id": 8}))
        t.dispatch_control = AsyncMock()
        with pytest.raises(ValueError, match="不会重复"):
            await t.operate("click_control", {"id": 8})
        t.dispatch_control.assert_not_awaited()
    finally:
        await r.shutdown()


@pytest.mark.parametrize("variant", ["ok", "new_input", "replaced", "other_window", "stale", "denied"])
def test_return_focus_only_after_app_initiated_switch(monkeypatch, variant):
    previous = dict(hwnd=5, pid=12, title="Document", exe="document.exe")
    windows = {5: previous, 10: PAGE}
    io = NS(foreground=Mock(return_value=5), target=10, window_info=windows.get)
    monkeypatch.setattr(fg, "valid", lambda win: bool(win))
    stamp = Mock(return_value=100)
    monkeypatch.setattr(fg.win32api, "GetLastInputInfo", stamp)

    def request(hwnd):
        if variant == "denied":
            return False
        io.foreground.return_value = hwnd
        return True

    api = Mock(side_effect=request)
    monkeypatch.setattr(fg, "_foreground", api)
    prior = fg.remember(io, 10, set())
    io.foreground.return_value = 14 if variant == "other_window" else 10
    if variant == "new_input":
        stamp.return_value = 101
    if variant == "replaced":
        previous["pid"] = 18
    outcome = fg.give_back(io, prior, lambda: variant == "stale")
    if variant in ("ok", "denied"):
        api.assert_called_once_with(5)
        assert outcome == ("restored" if variant == "ok" else "declined")
    else:
        api.assert_not_called()


@pytest.mark.asyncio
async def test_a_click_that_showed_nothing_may_be_used_again_after_the_screen_moves_on(monkeypatch):
    r = VirtualRuntime(Mock(), None, Mock(), allowed={})
    try:
        t = VirtualTurn(r, r.generation, text="保存后再改一处再保存")
        other = dict(LINK, name="下一项", runtime_id=(42, 4))
        t.elements = {8: LINK, 9: other}
        t.target = PAGE
        t.unverified.add(footprint(t, "click_control", {"id": 8}))
        moved = NS(poll=AsyncMock(return_value="页面标题已变化"))
        monkeypatch.setattr(Watch, "begin", AsyncMock(return_value=moved))
        t.dispatch_control = AsyncMock(return_value="已点击")
        await t.operate("click_control", {"id": 9})  # this one visibly changed the page
        assert not t.unverified
        await t.operate("click_control", {"id": 8})
        assert t.dispatch_control.await_count == 2
    finally:
        await r.shutdown()


@pytest.mark.asyncio
async def test_a_control_keeps_its_number_across_looks():
    r = VirtualRuntime(Mock(), None, Mock(), allowed={})
    try:
        t = VirtualTurn(r, r.generation, text="整理文件")
        t.target = PAGE
        folder = dict(role="listitem", name="归档", parent="list")
        a_file = dict(role="listitem", name="会议纪要.txt", parent="list")
        other = dict(role="listitem", name="草稿.md", parent="list")
        first, occ = {}, {}
        t.elements = first
        for item in (a_file, folder):
            first[t._stable_id(item, occ)] = item
        assert {e["name"]: i for i, e in first.items()} == {"会议纪要.txt": 1, "归档": 2}
        second, occ = {}, {}
        t.elements = second
        for item in (other, dict(folder)):  # the folder was re-created after going back up
            second[t._stable_id(item, occ)] = item
        assert {e["name"]: i for i, e in second.items()} == {"草稿.md": 3, "归档": 2}
    finally:
        await r.shutdown()


@pytest.mark.asyncio
async def test_in_a_browser_the_page_is_part_of_a_controls_number():
    r = VirtualRuntime(Mock(), None, Mock(), allowed={})
    try:
        t = VirtualTurn(r, r.generation, text="比价")
        r.screen.in_web = True
        button = dict(role="button", name="加入购物车", parent="list", in_document=True)
        t.target, t.elements = dict(PAGE, title="商城 第1页"), {}
        first = t._stable_id(dict(button), {})
        t.target, t.elements = dict(PAGE, title="商城 第2页"), {}
        second = t._stable_id(dict(button), {})
        t.target, t.elements = dict(PAGE, title="商城 第1页"), {}
        assert first != second and t._stable_id(dict(button), {}) == first
    finally:
        await r.shutdown()


def test_a_modal_dialog_the_step_opened_is_its_result(monkeypatch):
    import win32gui
    import win32process

    from galfdesk import feedback

    monkeypatch.setattr(win32gui, "IsWindow", lambda h: True)
    monkeypatch.setattr(win32gui, "IsWindowEnabled", lambda h: h != 10)  # the owner is disabled
    monkeypatch.setattr(win32gui, "GetWindow", lambda h, kind: 20 if (h, kind) == (10, 6) else 0)
    monkeypatch.setattr(win32gui, "IsWindowVisible", lambda h: True)
    monkeypatch.setattr(win32gui, "GetWindowText", lambda h: "Microsoft Excel")
    monkeypatch.setattr(win32process, "GetWindowThreadProcessId", lambda h: (1, 7))
    assert feedback.opened_dialog(10, 7) == "Microsoft Excel"
    assert feedback.opened_dialog(10, 8) is None  # another process's window is not its dialog
