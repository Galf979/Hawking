"""Offline arbitration checks for keyboard, speech and mouse interaction."""

import asyncio
import json

import pytest
import pytest_asyncio
from PySide6.QtCore import Qt
from PySide6.QtGui import QInputMethodEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from galfdesk.contract import ORIGINAL
from galfdesk.media import Utterance
from galfdesk.panel import Panel
from galfdesk.runtime import Call, Turn
from galfdesk.seed import session_config


def call(n, name, **arguments):
    return [Call(str(n), name, json.dumps(arguments, ensure_ascii=False))]


def edit(field, text):
    field.setFocus()
    field.selectAll()
    e = QInputMethodEvent()
    e.setCommitString(text)
    QApplication.sendEvent(field, e)


class Held:
    def __init__(self):
        self.calls = []

    async def run(self, turn, audio):
        self.calls.append(turn.text)
        await asyncio.Event().wait()


class Preview:
    async def run(self, turn, audio):
        await turn.apply(call(1, "rename_selected", module="module_3", text="助手预览"))


@pytest_asyncio.fixture
async def panel():
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    ui = Panel()
    ui.show()
    ui.mode(True)
    ui.area.open_paper()
    ui.area.select(2)
    app.processEvents()
    ui.listening = True
    ui.voice_provider = Held()
    ui.runtime.provider = ui.voice_provider
    ui.runtime.delay = 0.003
    ui.runtime.grace = 0.15
    try:
        yield ui
    finally:
        app.removeEventFilter(ui)
        ui.emergency()
        await asyncio.gather(*list(ui.tasks), return_exceptions=True)
        await ui.runtime.shutdown()
        ui.screen.close()
        ui.hide()


@pytest.mark.asyncio
async def test_keyboard_submit_and_replacement(panel):
    ui = panel
    edit(ui.editor, "只选中模块三")
    assert not ui.runtime.busy and not ui.voice_provider.calls
    QTest.keyClick(ui.editor, Qt.Key.Key_Return)
    await asyncio.sleep(0.01)
    assert ui.voice_provider.calls == ["只选中模块三"] and not ui.editor.text()
    first = ui.runtime.turn
    edit(ui.editor, "下一条")
    assert not ui.runtime.busy and ui.listening
    with pytest.raises(asyncio.CancelledError):
        first.check()
    ui.submit.click()
    await asyncio.sleep(0.01)
    assert ui.voice_provider.calls == ["只选中模块三", "下一条"]
    ui.runtime.start(Utterance())
    await asyncio.sleep(0.01)
    assert ui.voice_provider.calls[-1] == "" and ui.listening


@pytest.mark.asyncio
async def test_speech_while_typing_keeps_new_edit(panel):
    stream = Utterance()
    panel.runtime.start(stream)
    old = panel.runtime.turn
    edit(panel.area.title, "手写草稿")
    QTest.keyClicks(panel.area.title, "-2027")
    stream.add(bytes(640), final=True)
    assert old is panel.runtime.turn and panel.runtime.busy
    failed = await old.apply(call(1, "save_draft", module="module_3"))
    assert not failed["ok"] and failed["view"]["draft"] == "手写草稿-2027"
    assert panel.area.writes == 0
    ok = await old.apply(call(2, "save_draft", module="module_3"))
    assert ok["ok"] and panel.area.writes == 1 and panel.area.titles["module_3"] == "手写草稿-2027"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["mouse", "command", "preedit", "stop"])
async def test_manual_takeover_during_preview(panel, kind):
    ui = panel
    edit(ui.area.title, "用户原文")
    ui.runtime.start(None, Preview(), text="试填")
    old = ui.runtime.turn
    await asyncio.wait_for(old.pending_event.wait(), timeout=1)
    assert ui.area.title.text() == "助手预览"
    if kind == "mouse":
        QTest.mouseClick(ui.area.title, Qt.MouseButton.LeftButton)
    elif kind == "command":
        edit(ui.editor, "先不要改")
    elif kind == "preedit":
        QApplication.sendEvent(ui.area.title, QInputMethodEvent("pin", []))
    else:
        ui.brake.click()
    await asyncio.sleep(0.19)
    assert not ui.runtime.busy and ui.listening == (kind != "stop")
    assert ui.area.title.text() == "用户原文" and ui.area.writes == 0
    assert ui.area.titles["module_3"] == ORIGINAL
    with pytest.raises(asyncio.CancelledError):
        await old.apply(call(3, "click", target="save"))


@pytest.mark.asyncio
async def test_unsubmitted_text_excluded_from_model(panel):
    edit(panel.editor, "不要发送这句")
    view = panel.area.observed()
    assert "不要发送这句" not in json.dumps(session_config(view), ensure_ascii=False)
    config = session_config(view, "保留 A/B-42")
    assert "保留 A/B-42" in config["session"]["instructions"]
    edit(panel.editor, "ark-" + "z" * 22)
    panel.submit.click()
    assert not panel.runtime.busy and not panel.voice_provider.calls


@pytest.mark.asyncio
async def test_drafts_survive_navigation_and_select_finish(panel):
    ui = panel
    edit(ui.area.title, "草稿三")
    ui.area.select(1)
    edit(ui.area.title, "草稿二")
    ui.area.library()
    ui.area.open_paper()
    ui.area.select(2)
    assert ui.area.title.text() == "草稿三"
    turn = Turn(ui.runtime, ui.runtime.generation)
    ui.runtime.fence.clear()
    result = await turn.apply(call(1, "finish", module="module_3", mode="select"))
    assert result["ok"] and ui.area.writes == 0
    ui.area.select(1)
    assert ui.area.title.text() == "草稿二"
    ui.area.reset()
    assert not ui.area.user_drafts


@pytest.mark.asyncio
async def test_append_preserves_exact_prefix_and_command_focus(panel):
    edit(panel.area.title, "A-42 / ")
    panel.focus_command()
    QApplication.processEvents()
    panel.runtime.fence.clear()
    turn = Turn(panel.runtime, panel.runtime.generation)
    result = await turn.apply(call(1, "append_title", module="module_3", suffix="版本二"))
    assert result["ok"] and panel.area.titles["module_3"] == "A-42 / 版本二"
    assert panel.focusWidget() is panel.editor and not panel.area.user_drafts


@pytest.mark.asyncio
async def test_error_does_not_discard_manual_title(panel):
    class Failure:
        async def run(self, turn, audio):
            await turn.apply(call(1, "type_text", target="title", text="将被丢弃"))
            raise OSError

    edit(panel.area.title, "我的草稿")
    await panel.runtime.start(None, Failure(), text="修改")
    assert panel.runtime.error and panel.area.title.text() == "我的草稿"
    assert panel.runtime.provider is panel.voice_provider
    assert panel.listening


@pytest.mark.asyncio
@pytest.mark.parametrize("submit_by", ["enter", "click"])
async def test_user_submit_during_agent_preview_never_saves_a_different_title(panel, submit_by):
    edit(panel.area.title, "手动初稿")
    panel.runtime.start(None, Preview(), text="试填")
    await asyncio.wait_for(panel.runtime.turn.pending_event.wait(), 1)
    if submit_by == "enter":
        QTest.keyClick(panel.area.title, Qt.Key.Key_Return)
    else:
        QTest.mouseClick(panel.area.save_button, Qt.MouseButton.LeftButton)
    await asyncio.sleep(0.19)
    assert panel.area.writes == 0 and panel.area.title.text() == "手动初稿"
    assert panel.listening and not panel.runtime.busy
    panel.acceptance()
    panel.mode(False)
    panel.demo()
    assert panel.area.user_drafts["module_3"] == "手动初稿"
