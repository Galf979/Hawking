"""Offscreen provider selection. Everything behind the controls is an in-memory stub."""

import asyncio
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from PySide6.QtWidgets import QApplication

from galfdesk import island


@pytest.fixture
def desk(monkeypatch):
    monkeypatch.setattr(
        island, "_speaker_backend", lambda: NS(enabled=lambda: False, registered=lambda: False)
    )
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    if app.platformName() != "offscreen":
        pytest.skip("Use the offscreen Qt platform for the island")
    app.setQuitOnLastWindowClosed(False)
    monkeypatch.setattr(island, "ReplyVoice", lambda: Mock(speaking=False, error="", playback=None))
    monkeypatch.setattr(island.NativeDesktop, "foreground", lambda: 0)

    def forbidden(*args, **kwargs):
        pytest.fail("unexpected provider, credential dialog or credential write")

    for name in ("load_key", "Duplex", "_KeyboardFallback", "KeyDialog"):
        monkeypatch.setattr(island, name, forbidden)
    monkeypatch.setitem(sys.modules, "galfdesk.local_voice", NS(LocalVoice=forbidden))
    load = Mock(return_value="synthetic")
    channel = NS(running=False, images=0, invalidate=Mock(), run=AsyncMock())
    create = Mock(return_value=channel)
    monkeypatch.setitem(sys.modules, "galfdesk.qwen_config", NS(load_qwen=load, save_qwen=forbidden))
    monkeypatch.setitem(sys.modules, "galfdesk.qwen_live", NS(QwenDuplex=create))
    engine = NS(armed=False, busy=False, turn=None, start=Mock(), shutdown=AsyncMock(), disarm=Mock())
    armed = []

    def arm():
        armed.append((engine.qwen_only, engine.enhance, factory.call_args.kwargs["model_led"]))
        engine.armed = True

    engine.arm = arm
    factory = Mock(return_value=engine)
    monkeypatch.setattr(island, "VirtualRuntime", factory)
    bar = island.Island(qwen=True)
    bar.exclusions = lambda: set()
    bar.ghost.hold = Mock()
    try:
        yield NS(
            bar=bar,
            runtime=engine,
            armed=armed,
            load=load,
            create=create,
            channel=channel,
            factory=factory,
        )
    finally:
        bar.engine = bar.channel = None
        bar.loop.stop()
        bar.tracker.stop()
        bar.ghost.close()
        bar.deleteLater()
        app.processEvents()


def test_default_keeps_doubao_and_restores_its_last_enhancement_preference(desk):
    ui = island.Island()
    try:
        assert not ui.qwen_only and "豆包" in ui.model_picker.currentText()
        assert ui.boost.isChecked() and ui.boost.isEnabled()
        for preference in (False, True):
            ui.boost.setChecked(preference)
            ui.model_picker.setCurrentIndex(ui.model_picker.findData("qwen"))
            assert ui.qwen_only and not ui.boost.isChecked() and not ui.boost.isEnabled()
            ui.model_picker.setCurrentIndex(ui.model_picker.findData("doubao"))
            assert not ui.qwen_only and ui.boost.isEnabled()
            assert ui.boost.isChecked() == preference
        desk.load.assert_not_called()
        desk.factory.assert_not_called()
    finally:
        ui.loop.stop()
        ui.ghost.close()
        ui.deleteLater()


def test_qwen_choice_discloses_scope_and_settings_without_loading_any_key(desk):
    ui = desk.bar
    assert ui.qwen_only and ui.model_picker.currentText() == "Qwen3.8-Omni-Flash-Realtime"
    assert ui.model_picker.isEnabled() and not ui.boost.isEnabled() and not ui.boost.isChecked()
    assert "Qwen" in ui.message and "阿里云百炼" in ui.scope.text()
    assert "按量计费" in ui.scope.text() and "整个屏幕" in ui.scope.text()
    assert "方舟" not in ui.scope.text()
    ui.share.setChecked(False)
    assert "任务窗口" in ui.scope.text() and "整个屏幕" not in ui.scope.text()
    ui.settings_btn.click()
    assert "DASHSCOPE_API_KEY" in ui.transcript.text()
    assert "本地加密" in ui.transcript.text()
    assert not ui.isVisible() and ui.dialog is None
    desk.load.assert_not_called()
    desk.factory.assert_not_called()


@pytest.mark.asyncio
async def test_keyboard_arms_only_qwen_and_never_installs_doubao_fallback(desk):
    ui = desk.bar
    ui.submit("查看当前页面")
    assert desk.armed == [(True, False, True)]
    assert desk.runtime.qwen_only and not desk.runtime.enhance
    desk.runtime.start.assert_called_once_with(None, text="查看当前页面")
    desk.load.assert_not_called()
    desk.create.assert_not_called()
    assert not ui.model_picker.isEnabled()
    ui.model_picker.setCurrentIndex(0)
    assert ui.qwen_only
    ui.stop()
    await asyncio.gather(*list(ui.jobs))
    assert ui.model_picker.isEnabled() and not ui.boost.isEnabled()
    ui.model_picker.setCurrentIndex(0)
    assert not ui.qwen_only and ui.boost.isEnabled() and ui.boost.isChecked()


@pytest.mark.asyncio
async def test_mic_stays_on_qwen_and_keyboard_invalidates_same_session(desk):
    ui = desk.bar
    entered = asyncio.Event()

    async def live():
        desk.channel.running = True
        receive = desk.create.call_args.args[2]
        receive("live", "")
        entered.set()
        await asyncio.Event().wait()

    desk.channel.run.side_effect = live
    ui.voice_toggle()
    await asyncio.wait_for(entered.wait(), 1)
    assert "Qwen" in ui.message and desk.armed == [(True, False, True)]
    assert ui.channel is desk.channel and not hasattr(desk.channel, "on_exhausted")
    assert desk.create.call_args.args[:2] == (desk.runtime, "synthetic")
    ui.submit("换成第二项")
    desk.channel.invalidate.assert_called_once()
    desk.runtime.start.assert_called_once_with(None, text="换成第二项")
    desk.load.assert_called_once()
    ui.stop()
    await asyncio.gather(*list(ui.jobs), return_exceptions=True)
    desk.runtime.shutdown.assert_awaited_once()


def test_missing_key_does_not_arm_or_launch_another_provider(desk):
    desk.load.return_value = ""
    desk.bar.voice_toggle()
    assert "DASHSCOPE_API_KEY" in desk.bar.transcript.text()
    assert desk.bar.qwen_only and desk.bar.model_picker.isEnabled()
    desk.factory.assert_not_called()
    desk.create.assert_not_called()


@pytest.mark.asyncio
async def test_connection_failure_keeps_provider_and_hides_transport_details(desk):
    desk.channel.run.side_effect = OSError("private socket details")
    desk.bar.voice_toggle()
    await asyncio.gather(desk.bar.mic_task, return_exceptions=True)
    await asyncio.sleep(0)
    assert desk.bar.qwen_only and not desk.runtime.enhance
    assert desk.bar.channel is None and "Qwen" in desk.bar.last_answer
    assert "private" not in desk.bar.logs.toPlainText()
    desk.create.assert_called_once()
    desk.channel.run.assert_awaited_once()
    desk.bar.stop()
    await asyncio.gather(*list(desk.bar.jobs))
