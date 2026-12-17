"""Offscreen model selection and fail-closed speaker UI. No credentials or voice files."""

import asyncio
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from PySide6.QtWidgets import QApplication, QDialog

import main
from galfdesk import island


@pytest.fixture
def desk(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    if app.platformName() != "offscreen":
        pytest.skip("This test uses hidden Qt controls")
    app.setQuitOnLastWindowClosed(False)
    settings = NS(active=False, valid=False, enrolled=False)

    def save(value):
        if value and not settings.valid:
            raise ValueError("private filesystem details")
        settings.active = value

    backend = NS(
        enabled=Mock(side_effect=lambda: settings.active),
        ready=Mock(side_effect=lambda: settings.valid),
        registered=Mock(side_effect=lambda: settings.enrolled),
        set_enabled=Mock(side_effect=save),
    )
    monkeypatch.setattr(island, "_speaker_backend", lambda: backend)
    monkeypatch.setattr(island, "ReplyVoice", lambda: Mock(speaking=False, error="", playback=None))
    monkeypatch.setattr(island.NativeDesktop, "foreground", lambda: 0)
    monkeypatch.setattr(island, "load_key", Mock(side_effect=AssertionError("unexpected credentials")))
    monkeypatch.setattr(island, "Duplex", Mock(side_effect=AssertionError("unexpected live session")))
    monkeypatch.setitem(sys.modules, "galfdesk.qwen_config", NS(load_qwen=island.load_key))
    engine = NS(
        armed=False,
        busy=False,
        turn=None,
        start=Mock(),
        disarm=Mock(),
        shutdown=AsyncMock(),
        profiles=[],
    )

    def arm():
        engine.armed = True
        engine.profiles.append((engine.planner_profile, engine.qwen_only, engine.enhance))

    engine.arm = arm
    factory = Mock(return_value=engine)
    monkeypatch.setattr(island, "VirtualRuntime", factory)
    panels = []

    def panel(*argv):
        ui = island.Island(**main._model_options(argv))
        ui.exclusions = lambda: set()
        ui.ghost.hold = Mock()
        panels.append(ui)
        return ui

    yield NS(panel=panel, engine=engine, factory=factory, backend=backend, settings=settings)
    for ui in panels:
        ui.engine = ui.channel = ui.mic_task = None
        ui.loop.stop()
        ui.tracker.stop()
        ui.ghost.close()
        ui.deleteLater()
    app.processEvents()


@pytest.mark.asyncio
async def test_realtime_is_explicit_and_locks_both_controls(desk):
    ui = desk.panel("--planner-profile", "realtime", "--show-controls", "--background-pointer")
    assert ui.message == ui.model_picker.currentText() == "豆包实时优先"
    assert not ui.qwen_only and ui.boost.isChecked() and not ui.boost.isEnabled()
    assert all(x in ui.scope.text() for x in ("主控多步", "键盘", "DeepSeek", "截图", "计费"))
    ui.track()
    assert "豆包实时优先" in ui.accessibleDescription()
    assert "语音未开启" in ui.accessibleDescription()
    assert not ui.speaker_only.isChecked() and ui.enroll_btn.isEnabled()
    desk.factory.assert_not_called()
    ui.submit("核对这个窗口")
    assert desk.engine.profiles == [("realtime", False, True)]
    assert not ui.speaker_only.isEnabled() and not ui.enroll_btn.isEnabled()
    ui.speaker_only.setChecked(True)
    ui.model_picker.setCurrentIndex(0)
    assert not ui.speaker_only.isChecked() and ui.planner_profile == "realtime"
    desk.backend.set_enabled.assert_not_called()
    ui.stop()
    await asyncio.gather(*list(ui.jobs))
    assert ui.enroll_btn.isEnabled() and ui.speaker_only.isEnabled()
    ui.model_picker.setCurrentIndex(0)
    assert ui.planner_profile == "legacy" and ui.boost.isEnabled()


@pytest.mark.parametrize("key", ["doubao", "realtime", "deepseek", "evolving", "turbo", "qwen"])
def test_template_missing_blocks_speech_for_every_mode(desk, key):
    desk.settings.active = True
    ui = desk.panel()
    ui.model_picker.setCurrentIndex(ui.model_picker.findData(key))
    assert ui.speaker_only.isChecked()
    assert "请先录入声纹" in ui.speaker_status.text() and "取消勾选" in ui.transcript.text()
    assert ui.enroll_btn.objectName() == "primary"
    ui.voice_toggle()
    assert "阻止开麦" in ui.transcript.text() and ui.engine is None
    desk.factory.assert_not_called()
    island.load_key.assert_not_called()
    island.Duplex.assert_not_called()
    assert ui.enroll_btn.isEnabled()
    ui.drawer.adjustSize()
    ui.drawer.layout().setGeometry(ui.drawer.rect())
    assert ui.drawer.width() == 436
    for child in (ui.enroll_btn, ui.speaker_only, ui.speaker_status, ui.small, ui.scope, ui.brake):
        assert ui.drawer.rect().contains(child.geometry())
        assert child.width() >= child.minimumSizeHint().width()
        assert child.height() >= max(
            child.minimumSizeHint().height(), child.heightForWidth(child.width())
        )
    ui.speaker_only.click()
    assert not desk.settings.active and not ui.speaker_only.isChecked()
    assert ui.enroll_btn.objectName() == "secondary"


def test_only_open_dialog_on_request_and_refresh_after_finish(desk, monkeypatch):
    dialog = QDialog()
    dialog.open = Mock()
    factory = Mock(return_value=dialog)
    monkeypatch.setitem(sys.modules, "galfdesk.speaker_dialog", NS(SpeakerDialog=factory))
    ui = desk.panel("--qwen")
    factory.assert_not_called()
    ui.speaker_only.click()
    assert not ui.speaker_only.isChecked() and "请先录入" in ui.transcript.text()
    assert "private" not in ui.transcript.text()
    ui.enroll_btn.click()
    dialog.open.assert_called_once_with()
    assert ui.ensure() is None and not ui.enroll_btn.isEnabled()
    desk.settings.enrolled = desk.settings.valid = desk.settings.active = True
    dialog.finished.emit(1)
    assert ui.speaker_only.isChecked() and ui.enroll_btn.isEnabled() and ui.dialog is None
    ui.speaker_only.click()
    assert not desk.settings.active and "已录入" in ui.speaker_status.text()
    ui.speaker_only.click()
    assert desk.settings.active and "开启" in ui.speaker_status.text()
    desk.factory.assert_not_called()


def test_broken_enrollment_setting_never_arms_mic(desk):
    desk.backend.enabled.side_effect = OSError("private error")
    ui = desk.panel()
    ui.voice_toggle()
    assert "阻止开麦" in ui.transcript.text() and "private" not in ui.transcript.text()
    desk.factory.assert_not_called()
    island.load_key.assert_not_called()


@pytest.mark.asyncio
async def test_fallback_checks_speaker_before_local_transcriber(desk, monkeypatch):
    desk.settings.active = desk.settings.valid = True
    ui = desk.panel("--planner-profile=realtime")
    monkeypatch.setattr(island, "load_key", lambda: "dummy")
    monkeypatch.setattr(island, "problem", lambda _: None)
    local = Mock(side_effect=AssertionError("unverified fallback"))
    monkeypatch.setitem(sys.modules, "galfdesk.local_voice", NS(LocalVoice=local))
    channel = NS(running=False, images=0, invalidate=Mock())

    async def run():
        desk.settings.valid = False
        await channel.on_exhausted(None, None)

    channel.run = run
    monkeypatch.setattr(island, "Duplex", lambda *_: channel)
    ui.voice_toggle()
    result = await asyncio.gather(ui.mic_task, return_exceptions=True)
    assert isinstance(result[0], island.ProtocolFailure) and "阻止开麦" in str(result[0])
    local.assert_not_called()
    ui.stop()
    await asyncio.gather(*list(ui.jobs))
