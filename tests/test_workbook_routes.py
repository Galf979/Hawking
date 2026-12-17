"""No network, desktop input, installed Office applications or user history."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest

from galfdesk import app_routes, session_reasoning, workbooks
from galfdesk.runtime import ProtocolFailure
from galfdesk.task_memory import TaskMemory
from galfdesk.virtual import VirtualRuntime, VirtualTurn


def test_book_is_new_blank_and_unique(tmp_path):
    a, b = (workbooks._blank(tmp_path) for _ in range(2))
    assert a != b and a.is_file() and b.is_file()
    with ZipFile(a) as z:
        assert not z.testzip()
        assert not ElementTree.fromstring(z.read("xl/worksheets/sheet1.xml")).findall(".//{*}c")
        assert not any("vba" in n.lower() for n in z.namelist())


def test_wrong_host_and_home_cannot_prove_a_workbook(tmp_path, monkeypatch):
    io = Mock()
    book = tmp_path / "空白工作簿-aabb.xlsx"
    io.windows.return_value = [
        {"title": "WPS Office", "hwnd": 20},
        {"title": book.name + " - Excel", "hwnd": 30},
    ]
    check = Mock(return_value=False)
    monkeypatch.setattr(workbooks.launcher, "_matches", check)
    assert workbooks._document_window(io, "WPS表格", book) is None
    check.assert_called_once()
    assert check.call_args.args[1]["hwnd"] == 30


def test_goal_and_last_verified_route_survive_failure_without_inventing_success():
    r = NS(memory=TaskMemory())
    t = NS(runtime=r)
    session_reasoning.update_objective(t, {"name": "open_app", "objective": "打开指定的表格"})
    session_reasoning.update_objective(t, {"name": "observe", "objective": "放弃，换成别的软件"})
    session_reasoning.update_objective(t, {"name": "stop", "objective": "解释失败"})
    assert t.resolved_goal == "打开指定的表格"
    r.memory.remember("打开日历", "已打开", "desktop", launch={"name": "日历", "via": "desktop"})
    r.memory.remember("帮我看表格", "未打开", "stop", uncertain=True, goal="询问是否放弃")
    ctx = session_reasoning.context(r)
    assert "objective" not in ctx[-1] and ctx[-1]["unverified"]
    assert app_routes._previous(r.memory, "日历") == "desktop"
    r.memory.clear()
    assert app_routes._previous(r.memory, "日历") is None


@pytest.mark.asyncio
async def test_generation_changes_before_dispatch(tmp_path, monkeypatch):
    r = VirtualRuntime(Mock(), None, Mock(), model_led=True)
    r.armed = True
    r.art_dir = tmp_path
    t = VirtualTurn(r, r.generation)
    launch = Mock()
    monkeypatch.setattr(workbooks.launcher, "resolve_application", lambda _: tmp_path / "et.exe")
    monkeypatch.setattr(workbooks, "_open_file", launch)

    def cancelled_blank(folder):
        r.fence.set()
        return folder / "never.xlsx"

    monkeypatch.setattr(workbooks, "_blank", cancelled_blank)
    try:
        with pytest.raises(asyncio.CancelledError):
            await workbooks.create(t, "WPS表格")
        launch.assert_not_called()
    finally:
        await r.shutdown()


@pytest.mark.asyncio
async def test_creation_not_repeated_or_finished_when_follow_up_is_needed(tmp_path, monkeypatch):
    r = VirtualRuntime(Mock(), None, Mock(), model_led=True)
    r.armed = True
    r.art_dir = tmp_path
    r.focus = AsyncMock()
    t = VirtualTurn(r, r.generation, text="新建一个 WPS 表格工作簿，再记录内容。")
    launch = Mock()
    monkeypatch.setattr(workbooks.launcher, "resolve_application", lambda _: tmp_path / "et.exe")
    monkeypatch.setattr(workbooks, "_open_file", launch)
    monkeypatch.setattr(workbooks, "_wait_window", AsyncMock(return_value={"hwnd": 1, "pid": 2}))
    try:
        await t.operate("new_workbook", {"app": "WPS表格", "after": "continue"})
        assert t.result is None and t.workbook_receipt["app"] == "WPS表格"
        with pytest.raises(ValueError):
            await t.operate("new_workbook", {"app": "Excel"})
        launch.assert_called_once()
    finally:
        await r.shutdown()


@pytest.mark.asyncio
async def test_scoped_runtime_never_starts_apps():
    r = VirtualRuntime(Mock(), None, Mock(), model_led=True, allowed={})
    r.armed = True
    t = VirtualTurn(r, r.generation)
    try:
        with pytest.raises(ProtocolFailure):
            await t.operate("new_workbook", {"app": "Excel"})
        with pytest.raises(ValueError):
            await t.operate("find_app", {"query": "WPS"})
        with pytest.raises(ProtocolFailure):
            await t.operate("open_app", {"name": "WPS", "via": "desktop"})
    finally:
        await r.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("covered", [False, True])
async def test_icon_only_app_uses_verified_named_action(monkeypatch, covered):
    r = VirtualRuntime(Mock(), None, Mock(), model_led=True, share=True, pointer=Mock(return_value=0))
    r.armed = True
    r.inject = AsyncMock()
    t = VirtualTurn(r, r.generation)
    native = AsyncMock()
    name = "Example Notes"
    icon = {"name": name, "hwnd": 8, "x": 23, "y": 44, "covered": covered}
    r.catalog.search = Mock(return_value=[])
    r.catalog.desktop_names = Mock(return_value=[name])
    monkeypatch.setattr(app_routes.desktop_icons, "find", Mock(return_value=[icon]))

    async def open_icon(app, io, cancelled, *, click):
        assert app == name and not cancelled()
        await click()
        return {"hwnd": 22}

    r.catalog.open = open_icon
    try:
        app, win, via = await app_routes.launch(t, name, "auto", native)
        assert app == name and win["hwnd"] == 22 and via == "desktop"
        assert r.pointer.called is not covered
        r.inject.assert_awaited_once()
        native.assert_not_awaited()
    finally:
        await r.shutdown()
