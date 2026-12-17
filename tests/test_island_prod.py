"""Ownerless startup and shutdown, without connecting to a real session or showing a window."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
import qasync
from PySide6 import QtWidgets
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QPushButton

import main
from galfdesk import island


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(
        island,
        "_speaker_backend",
        lambda: SimpleNamespace(enabled=lambda: False, registered=lambda: False),
    )
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    return app


@pytest.mark.parametrize("duplicate", [True, False])
def test_single_instance_acquired_before_qt(monkeypatch, duplicate):
    handle = Mock()
    create = Mock(return_value=handle)
    run = Mock()
    monkeypatch.setattr(main.win32event, "CreateMutex", create)
    monkeypatch.setattr(main.win32api, "GetLastError", lambda: 183 if duplicate else 0)
    monkeypatch.setattr(main, "_run", run)
    main.main()
    create.assert_called_once_with(None, False, main._MUTEX_NAME)
    assert run.call_count == int(not duplicate)
    handle.Close.assert_called_once_with()


def test_mutex_released_on_failure(monkeypatch):
    handle = Mock()
    monkeypatch.setattr(main.win32event, "CreateMutex", lambda *_: handle)
    monkeypatch.setattr(main.win32api, "GetLastError", lambda: 0)
    monkeypatch.setattr(main, "_run", Mock(side_effect=RuntimeError("startup failed")))
    with pytest.raises(RuntimeError):
        main.main()
    handle.Close.assert_called_once_with()


def test_production_builds_only_island(monkeypatch):
    app = Mock()
    loop = MagicMock()
    make = Mock()
    icon = object()
    monkeypatch.setattr(main.sys, "argv", ["galf", "--sandbox"])
    monkeypatch.setattr(QtWidgets, "QApplication", Mock(return_value=app))
    monkeypatch.setattr(island, "Island", make)
    monkeypatch.setattr(island, "application_icon", lambda: icon)
    monkeypatch.setattr(qasync, "QEventLoop", lambda _: loop)
    monkeypatch.setattr(main.asyncio, "set_event_loop", Mock())
    monkeypatch.setitem(main.sys.modules, "galfdesk.panel", None)
    main._run()
    app.setWindowIcon.assert_called_once_with(icon)
    app.setQuitOnLastWindowClosed.assert_called_once_with(False)
    make.assert_called_once_with()
    make.return_value.present.assert_called_once_with()
    loop.run_forever.assert_called_once_with()


def test_ownerless_controls_and_durations(app, monkeypatch):
    bar = island.Island()
    try:
        assert not bar.windowIcon().isNull()
        assert not bar.isVisible() and not bar.ghost.isVisible()
        assert not any("测试窗口" in b.text() for b in bar.findChildren(QPushButton))
        assert bar.engine is None and bar.channel is None
        assert len(bar.exclusions()) == 2
        monkeypatch.setattr(bar.ghost, "aim", Mock(return_value=0.042))
        assert bar.aim(55, 33, "click", 701) == 0.042
        bar.ghost.aim.assert_called_once_with(55, 33, "click", 701)
    finally:
        bar.ghost.close()
        bar.deleteLater()


def test_track_updates_current_runtime_but_skips_own_handles(app, monkeypatch):
    parent = SimpleNamespace(windowIcon=QIcon, winId=lambda: 301)
    bar = island.Island(parent)
    try:
        bar.engine = SimpleNamespace(busy=False, last_foreign=0)
        handles = iter([723, 301, 0, 911])
        monkeypatch.setattr(island.NativeDesktop, "foreground", lambda: next(handles))
        for expected in (723, 723, 723, 911):
            bar.track()
            assert bar.last_foreign == bar.engine.last_foreign == expected
    finally:
        bar.engine = None
        bar.ghost.close()
        bar.deleteLater()


@pytest.mark.asyncio
@pytest.mark.parametrize("owned", [True, False])
async def test_stop_drains_engine_before_quit(app, monkeypatch, owned):
    parent = SimpleNamespace(windowIcon=QIcon, close=Mock()) if owned else None
    bar = island.Island(parent)
    quit_app = Mock()
    monkeypatch.setattr(
        island, "QApplication", SimpleNamespace(instance=lambda: SimpleNamespace(quit=quit_app))
    )
    engine = SimpleNamespace(disarm=Mock(), shutdown=AsyncMock())
    bar.engine = engine
    bar.mic_task = asyncio.create_task(asyncio.sleep(30))
    mic = bar.mic_task
    bar.closeEvent(Mock())
    await asyncio.gather(*list(bar.jobs), return_exceptions=False)
    engine.disarm.assert_called_once_with()
    engine.shutdown.assert_awaited_once_with()
    assert mic.cancelled()
    assert not bar.loop.isActive() and not bar.tracker.isActive()
    if parent:
        parent.close.assert_called_once_with()
        quit_app.assert_not_called()
    else:
        quit_app.assert_called_once_with()
    bar.deleteLater()
