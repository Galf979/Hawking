"""End-to-end dispatch against synthetic window metadata, without Windows input or network."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from galfdesk import planner, virtual, window_ops
from galfdesk.live import Duplex, Question, SpokenPlan
from galfdesk.virtual import VirtualRuntime, VirtualTurn

CHROME = {"hwnd": 441, "pid": 551, "title": "测试甲", "exe": "chrome.exe"}
EDGE = {"hwnd": 442, "pid": 552, "title": "测试乙", "exe": "msedge.exe"}
SECOND_CHROME = {**CHROME, "hwnd": 443, "title": "测试丙"}


def forbidden(*a, **kw):
    pytest.fail("Unexpected desktop, browser launch, credentials, screen capture or network")


@pytest_asyncio.fixture
async def desk(monkeypatch):
    windows = {win["hwnd"]: win.copy() for win in [CHROME, EDGE, SECOND_CHROME]}
    io = SimpleNamespace(
        target=CHROME["hwnd"],
        foreground=Mock(return_value=EDGE["hwnd"]),
        windows=Mock(side_effect=lambda: list(windows.values())),
        window_info=Mock(side_effect=lambda hwnd: windows.get(hwnd, {})),
        close=Mock(),
        click=forbidden,
        activate=forbidden,
        move=forbidden,
        press=forbidden,
        type_text=forbidden,
        start_monitor=forbidden,
    )
    events = []
    rt = VirtualRuntime(
        lambda kind, text: events.append((kind, text)), forbidden, forbidden, native=io, share=False
    )
    rt.armed = True
    rt.enhance = True
    rt.screen.window.get = forbidden
    rt.screen.get = forbidden
    rt.ui_query = forbidden
    rt.leave_panel = AsyncMock()
    snapshots = []

    async def observe(turn):
        snapshots.append(turn.control_limit)
        return {"windows": [], "active": "模拟窗口", "controls": []}

    async def bind(turn, win):
        io.target = win["hwnd"]
        rt.screen.window.rect = (0, 0, 1440, 900)
        rt.screen.in_web = True

    async def change(owner, win, action, *, cancelled):
        assert owner is io and not cancelled()
        return win

    def identify(win):
        return SimpleNamespace(hwnd=win["hwnd"], pid=win["pid"], created=11, exe=win["exe"])

    monkeypatch.setattr(VirtualTurn, "observe", observe)
    rt.focus = AsyncMock(side_effect=bind)
    monkeypatch.setattr(window_ops, "_identify", identify)
    monkeypatch.setattr(window_ops, "gui", SimpleNamespace(IsIconic=lambda h: False))
    monkeypatch.setattr(
        window_ops.system_browser, "is_browser", lambda w: w["exe"] in ("chrome.exe", "msedge.exe")
    )
    set_state = AsyncMock(side_effect=change)
    monkeypatch.setattr(window_ops, "set_window_state", set_state)
    launch = AsyncMock(return_value=CHROME)
    monkeypatch.setattr(virtual, "open_browser", launch)
    monkeypatch.setattr(virtual, "open_application", forbidden)
    monkeypatch.setattr(planner, "load_ark", forbidden)
    monkeypatch.setattr(planner, "_post", forbidden)
    answer = AsyncMock(side_effect=forbidden)
    monkeypatch.setattr(planner, "request_json", answer)
    try:
        yield SimpleNamespace(
            rt=rt,
            io=io,
            events=events,
            answer=answer,
            set_state=set_state,
            launch=launch,
            snapshots=snapshots,
            windows=windows,
        )
    finally:
        await rt.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    [
        "请把 Chrome 浏览器窗口最大化。",
        "把谷歌浏览器放大",
        "点一下 Chrome 浏览器右上角的最大化按钮",
        "最大化谷歌浏览器",
        "打开 Chrome 浏览器并最大化",
    ],
)
async def test_direct_chrome_maximize_no_planner_or_new_window(desk, command):
    await desk.rt.start(None, text=command)
    assert not desk.rt.error
    assert desk.rt.last["mode"] == "desktop" and desk.rt.last["local"]
    assert desk.rt.turn.quick and desk.rt.turn.window_receipt == "maximize"
    assert desk.rt.turn.trail == [("window_state", True)]
    desk.set_state.assert_awaited_once()
    assert desk.set_state.await_args.args[1:] == (CHROME, "maximize")
    desk.answer.assert_not_awaited()
    desk.launch.assert_not_awaited()
    desk.rt.leave_panel.assert_not_awaited()


@pytest.mark.asyncio
async def test_duplex_chinese_asr_dispatches_once(desk):
    link = Duplex(desk.rt, "", lambda *_: None)
    link.running = True
    for idx in range(2):
        await link.event(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": f"test_{idx}",
                "text": "把谷歌浏览器最大化。",
            }
        )
        await asyncio.gather(*list(link.pending))
    assert link.last_result and link.last_result["local"]
    assert desk.rt.turn.window_receipt == "maximize"
    desk.set_state.assert_awaited_once()
    desk.answer.assert_not_awaited()
    desk.launch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command", ["把 Chrome 浏览器页面放大", "把网页放大到百分之一百二十", "把照片放大"]
)
async def test_page_zoom_never_dispatches_window_state(desk, command):
    assert desk.rt.direct(command) is None
    desk.answer.side_effect = [{"name": "clarify", "arguments": {"question": "要调整哪个页面？"}}]
    await desk.rt.start(None, text=command)
    desk.answer.assert_awaited_once()
    assert desk.rt.last["mode"] == "clarify"
    assert not desk.rt.turn.quick and not desk.rt.turn.window_receipt
    desk.set_state.assert_not_awaited()
    desk.launch.assert_not_awaited()
    assert not any(k == "done" for k, _ in desk.events)


@pytest.mark.asyncio
@pytest.mark.parametrize("from_drawer", [False, True])
async def test_current_window_uses_user_foreground_over_old_binding(desk, from_drawer):
    if from_drawer:
        desk.io.foreground.return_value = 777
        desk.rt.screen.excluded.add(777)
        desk.rt.last_foreign = EDGE["hwnd"]
    await desk.rt.start(None, text="帮我把当前窗口最大化")
    assert desk.rt.last["local"] and desk.rt.turn.window_receipt == "maximize"
    assert desk.set_state.await_args.args[1:] == (EDGE, "maximize")
    assert desk.io.target == EDGE["hwnd"]
    desk.io.windows.assert_not_called()
    desk.launch.assert_not_awaited()
    desk.answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_current_target_does_not_reuse_stale_browser(desk):
    desk.io.foreground.return_value = 0
    desk.rt.last_foreign = 0
    await desk.rt.start(None, text="最大化当前窗口")
    assert desk.rt.last is None and desk.rt.error
    assert desk.io.target == CHROME["hwnd"]
    desk.set_state.assert_not_awaited()
    desk.launch.assert_not_awaited()
    assert not any(k == "done" for k, _ in desk.events)


@pytest.mark.asyncio
async def test_current_and_previously_selected_are_distinct(desk):
    desk.io.foreground.return_value = SECOND_CHROME["hwnd"]
    await desk.rt.start(None, text="把刚才打开的Chrome浏览器最大化")
    assert desk.set_state.await_args.args[1:] == (CHROME, "maximize")
    await desk.rt.start(None, text="把当前 Chrome 浏览器最大化")
    assert desk.set_state.await_args.args[1:] == (SECOND_CHROME, "maximize")
    assert desk.set_state.await_count == 2
    desk.launch.assert_not_awaited()
    desk.answer.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "fresh", "tab"),
    [
        ("打开浏览器", False, False),
        ("再打开浏览器", False, False),
        ("重新打开浏览器", False, False),
        ("打开 Chrome", False, False),
        ("打开浏览器搜索冬季大会", False, False),
        ("再打开浏览器搜索冬季大会", False, False),
        ("打开一个新窗口", True, False),
        ("再打开一个浏览器", True, False),
        ("另开一个窗口", True, False),
        ("打开新标签页", False, True),
        ("新建标签页", False, True),
        ("打开浏览器新标签页", False, True),
    ],
)
async def test_native_browser_flags_at_boundary(desk, command, fresh, tab):
    desk.rt.screen.in_web = True
    await desk.rt.start(None, text=command)
    assert desk.rt.last and desk.rt.last["local"] and not desk.rt.error
    desk.launch.assert_awaited_once()
    options = desk.launch.await_args.kwargs
    assert options["fresh"] is fresh and options["new_tab"] is tab
    if "搜索" in command:
        assert options["query"] == "冬季大会"
    if "Chrome" in command:
        assert options["browser"] == "chrome"
    desk.set_state.assert_not_awaited()
    desk.answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_receipt_must_not_report_success(desk):
    desk.set_state.side_effect = ValueError("窗口仍未改变")
    await desk.rt.start(None, text="把浏览器最大化")
    assert desk.rt.error and not desk.rt.last and desk.rt.turn.window_receipt is None
    assert not any(kind == "done" for kind, _ in desk.events)
    desk.launch.assert_not_awaited()
    desk.answer.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("terminal", "message", "event"),
    [
        ("stop", {"summary": "窗口状态未能核实"}, "stopped"),
        ("clarify", {"question": "要调整哪个窗口？"}, "clarify"),
    ],
)
async def test_after_two_unverified_calls_recover_then_reject_premature_finish(
    desk, terminal, message, event
):
    # Emulate two realtime tool failures. The actual local recovery must reobserve
    # the same generation and refuse a planner's unsubstantiated completion.
    link = Duplex(desk.rt, "", lambda *_: None)
    link.running = True
    link.output = AsyncMock()
    q = Question("window-retry", transcript="帮我把 Chrome 窗口最大化")
    for idx in range(2):
        q.calls.put_nowait(
            [
                {
                    "call_id": f"miss-{idx}",
                    "name": "window_state",
                    "arguments": json.dumps({"app": "Chrome", "action": "maximize"}),
                }
            ]
        )
    desk.set_state.side_effect = ValueError("窗口仍未改变")
    desk.answer.side_effect = [
        {"name": "finish", "arguments": {"summary": "已最大化"}},
        {"name": terminal, "arguments": message},
    ]
    await desk.rt.start(None, SpokenPlan(link, q))
    turn = desk.rt.turn
    assert not desk.rt.error
    assert turn.refreshes == 1 and 128 in desk.snapshots
    assert turn.window_receipt is None
    assert desk.set_state.await_count == 2 and link.output.await_count == 2
    assert all(not c.args[1]["ok"] for c in link.output.await_args_list)
    assert desk.answer.await_count == 2
    assert turn.trail == [
        ("window_state", False),
        ("window_state", False),
        ("finish", False),
        (terminal, True),
    ]
    assert desk.rt.last["mode"] == terminal
    assert any(kind == event for kind, _ in desk.events)
    assert not any(kind == "done" for kind, _ in desk.events)
    desk.launch.assert_not_awaited()
