"""Hidden Qt widgets with mock engines only. No native window lookup, input, audio or keys."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from PySide6.QtWidgets import QApplication

from galfdesk import __version__, island


@pytest.fixture
def bar(monkeypatch):
    monkeypatch.setattr(
        island, "_speaker_backend", lambda: NS(enabled=lambda: False, registered=lambda: False)
    )
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    if app.platformName() != "offscreen":
        pytest.skip("island layout checks require QT_QPA_PLATFORM=offscreen")
    app.setQuitOnLastWindowClosed(False)
    monkeypatch.setattr(island, "ReplyVoice", lambda: Mock(speaking=False, error=""))
    monkeypatch.setattr(island.NativeDesktop, "foreground", lambda: 0)
    monkeypatch.setattr(island, "load_key", lambda: pytest.fail("unexpected voice service"))
    widget = island.Island()
    widget.exclusions = lambda: {100, 101}
    widget.ghost.aim = Mock(return_value=0.06)
    widget.ghost.trace = Mock()
    widget.ghost.hold = Mock()
    try:
        yield widget
    finally:
        widget.loop.stop()
        widget.tracker.stop()
        widget.engine = widget.channel = None
        widget.ghost.close()
        widget.deleteLater()
        app.processEvents()


def fake_engine():
    return NS(
        arm=Mock(), disarm=Mock(), shutdown=AsyncMock(), busy=True, start=Mock(), check_progress=None
    )


@pytest.mark.asyncio
async def test_default_and_background_are_locked_only_until_stop(bar, monkeypatch):
    first, second = fake_engine(), fake_engine()
    factory = Mock(side_effect=[first, second])
    monkeypatch.setattr(island, "VirtualRuntime", factory)
    assert bar.windowTitle() == bar.badge.text() == f"Galf Desk {__version__}"
    assert bar.system_pointer.isChecked() and bar.system_pointer.isEnabled()
    assert "移动系统指针" in bar.pointer_note.text()
    assert "手动移动鼠标不会自动取消" in bar.pointer_note.text()
    assert not bar.engine and not bar.brake.isEnabled()
    bar.submit("选中一个项目")
    assert bar.ensure() is first
    first.start.assert_called_once()
    first.arm.assert_called_once()
    factory.assert_called_once()
    assert factory.call_args.kwargs["system_pointer"] is True
    assert factory.call_args.kwargs["autonomous"] is True
    assert factory.call_args.kwargs["model_led"] is True
    assert not bar.system_pointer.isEnabled() and bar.brake.isEnabled()
    bar.system_pointer.click()
    assert bar.system_pointer.isChecked()
    bar.track()
    bar.on_notice("progress", "不应显示这段内部状态")
    bar.on_notice("stroke", ([(1, 2), (3, 4)], 12))
    # With the system mouse the AI cursor still shows where the agent acts (the user's
    # choice on 2026-12-18), but it never delays the real pointer.
    assert bar.aim(1, 2, "click", 12) == 0
    bar.ghost.aim.assert_called_once_with(1, 2, "click", 12)
    bar.ghost.trace.assert_called_once()
    assert "内部状态" not in bar.logs.toPlainText()
    bar.brake.click()
    await asyncio.gather(*list(bar.jobs))
    first.disarm.assert_called_once()
    first.shutdown.assert_awaited_once()
    assert bar.engine is None and bar.system_pointer.isEnabled()
    bar.system_pointer.click()
    assert "后台" in bar.pointer_note.text() and not bar.system_pointer.isChecked()
    assert bar.ensure() is second
    assert factory.call_args.kwargs["system_pointer"] is False
    assert bar.aim(1, 2, "click", 12) == 0.06
    bar.ghost.aim.assert_called_with(1, 2, "click", 12)
    bar.submit("停止")
    await asyncio.gather(*list(bar.jobs))
    second.disarm.assert_called_once()
    assert bar.system_pointer.isEnabled() and not bar.system_pointer.isChecked()


@pytest.mark.parametrize("physical", [True, False])
@pytest.mark.parametrize("local", [True, False])
def test_drawer_controls_and_stop_hint_fit_without_a_visible_window(bar, physical, local):
    assert not bar.isVisible() and not bar.ghost.isVisible()
    bar.system_pointer.setChecked(physical)
    bar.share.setChecked(not local)
    bar.channel = NS(running=True, local=local, images=12800)
    bar.policy()
    bar.track()
    bar.transcript.setText("你  ·  " + "较长指令" * 20)
    bar.reveal()
    bar.loop.stop()
    bar.tick()
    drawer = bar.drawer
    drawer.layout().setGeometry(drawer.rect())
    assert drawer.width() == 436
    assert drawer.height() >= drawer.layout().heightForWidth(drawer.width())
    checks = (bar.system_pointer, bar.share, bar.boost, bar.read_aloud)
    for a, b in zip(checks[:-1], checks[1:], strict=True):
        assert a.y() == b.y() and a.geometry().right() + 5 <= b.x()
    for child in (*checks, bar.brake, bar.small, bar.pointer_note, bar.scope, bar.transcript):
        assert drawer.rect().contains(child.geometry())
        assert child.width() >= child.minimumSizeHint().width()
        assert child.height() >= max(
            child.minimumSizeHint().height(), child.heightForWidth(child.width())
        )
    assert bar.small.text().find("停止") >= 0 and "双击 Esc" in bar.small.text()
    assert bar.system_pointer.accessibleDescription() == bar.pointer_note.text()
    assert ("本机转写" if local else "整个屏幕") in bar.scope.text()
    assert not bar.isVisible() and not bar.ghost.isVisible()


@pytest.mark.asyncio
async def test_failed_start_does_not_lock_mode_or_fall_back_to_other_input(bar, monkeypatch):
    engine = fake_engine()
    engine.arm.side_effect = RuntimeError("mock failure")
    factory = Mock(return_value=engine)
    monkeypatch.setattr(island, "VirtualRuntime", factory)
    assert bar.ensure() is None
    await asyncio.gather(*list(bar.jobs))
    engine.shutdown.assert_awaited_once()
    engine.start.assert_not_called()
    factory.assert_called_once()
    assert bar.system_pointer.isEnabled() and bar.system_pointer.isChecked()
    assert not bar.brake.isEnabled() and bar.engine is None


def test_the_pointer_choice_is_remembered_across_launches():
    from galfdesk import island

    assert island._load_pref("system_pointer", True) is True  # nothing saved yet
    island._save_pref("system_pointer", False)
    assert island._load_pref("system_pointer", True) is False
    island._PREFS.write_text('{"system_pointer": "no"}', encoding="utf-8")
    assert island._load_pref("system_pointer", True) is True  # a wrong type falls back


def test_a_silent_microphone_is_named_in_the_island(bar):
    bar.on_notice("mic_silent", "麦克风阵列 (UU远程虚拟音频设备)\x07")
    tip = bar.voice_feedback.text()
    assert "麦克风阵列 (UU远程虚拟音频设备)" in tip and "\x07" not in tip
    assert "重启 Galf Desk" in tip
