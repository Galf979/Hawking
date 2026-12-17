"""Run the Qt controls on Windows without sending input to other applications."""

import asyncio

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from galfdesk.demo import start_demo
from galfdesk.panel import Panel


def test_old_caption_is_invalidated_on_new_utterance():
    app = QApplication.instance() or QApplication([])
    panel = Panel()
    try:
        panel.mode(True)
        panel.on_event("caption", "先改名")
        panel.on_event("connect", "")
        assert "先改名" not in panel.caption.text()
        panel.on_event("caption", "只选中")
        assert panel.caption.text().endswith("只选中")
    finally:
        app.removeEventFilter(panel)
        panel.screen.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["manual", "esc", "stop"])
async def test_manual_priority(kind):
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    panel = Panel()
    panel.show()
    app.processEvents()
    try:
        task, _ = start_demo(panel.runtime, pause=0.03)
        await asyncio.sleep(0.05)
        assert panel.runtime.busy
        if kind == "esc":
            QTest.keyClick(panel.area.search, Qt.Key.Key_Escape)
        elif kind == "manual":
            QTest.mouseClick(panel.area.search, Qt.MouseButton.LeftButton)
        else:
            panel.brake.click()
        app.processEvents()
        await asyncio.gather(task, return_exceptions=True)
        assert panel.area.writes == 0 and not panel.runtime.busy
        assert panel.status.text() == "已停止"
    finally:
        app.removeEventFilter(panel)
        await panel.runtime.shutdown()
        panel.screen.close()
        panel.hide()


@pytest.mark.asyncio
async def test_replan_when_search_changed():
    app = QApplication.instance() or QApplication([])
    panel = Panel()
    panel.show()
    app.processEvents()
    try:
        panel.runtime.grace = 0.08
        task, peer = start_demo(panel.runtime, pause=0.01)
        # An application change between observation and tool dispatch.
        panel.area.search.setText("已变化")
        while not task.done():
            app.processEvents()
            await asyncio.sleep(0.01)
        assert peer.answers[0] is False
        assert panel.runtime.last["mode"] == "rename" and panel.area.writes == 1
    finally:
        app.removeEventFilter(panel)
        await panel.runtime.shutdown()
        panel.screen.close()
        panel.hide()
