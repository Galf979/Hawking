"""Isolated Qt feedback tests. No speaker template, audio device, or cloud calls."""

import asyncio
import threading
import time
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from PySide6.QtWidgets import QApplication, QDialog

from galfdesk import island, speaker_dialog


@pytest.fixture
def desk(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    if app.platformName() != "offscreen":
        pytest.skip("Use offscreen Qt only")
    app.setQuitOnLastWindowClosed(False)
    fake = NS(
        enabled=lambda: True,
        registered=Mock(return_value=True),
        ready=Mock(return_value=True),
        record_sample=Mock(side_effect=AssertionError("No recording")),
        test_microphone=Mock(return_value="已通过本地声纹验证"),
        enroll=Mock(side_effect=AssertionError("No recording")),
        clear=Mock(side_effect=AssertionError("Do not clear a template")),
        VoiceError=ValueError,
    )
    monkeypatch.setattr(island, "_speaker_backend", lambda: fake)
    monkeypatch.setattr(speaker_dialog, "_backend", lambda: fake)
    monkeypatch.setattr(island.NativeDesktop, "foreground", lambda: 0)
    monkeypatch.setattr(island, "ReplyVoice", lambda: Mock(speaking=False, playback=None, error=""))
    monkeypatch.setattr(island, "load_key", lambda: pytest.fail("No credentials"))
    monkeypatch.setattr(island, "Duplex", lambda *_: pytest.fail("No live session"))
    bar = island.Island(planner_profile="realtime")
    bar.ghost.hold = Mock()
    try:
        yield bar, fake
    finally:
        if bar.dialog:
            bar.dialog.reject()
        bar.engine = bar.channel = bar.mic_task = None
        bar.loop.stop()
        bar.tracker.stop()
        bar.ghost.close()
        bar.hide()
        bar.deleteLater()
        app.processEvents()


def until(ready):
    deadline = time.monotonic() + 2.0
    while not ready():
        QApplication.processEvents()
        time.sleep(0.003)
        assert time.monotonic() < deadline


def test_registered_but_not_listening_and_explicit_save(desk):
    bar, fake = desk
    assert bar.speaker_status.text() == "已录入 · 麦克风未开启"
    assert "麦克风未开" in bar._header_detail()
    bar.dialog = QDialog(bar)
    bar.dialog.enrolled = True
    bar._enrollment_done(QDialog.DialogCode.Accepted)
    assert "已保存" in bar.transcript.text() and "开启实时语音" in bar.transcript.text()
    assert bar.mode == "controls" and bar.voice_btn.text() == "开启实时语音"
    assert not bar.engine and not bar.mic_task and not bar.channel
    fake.test_microphone.assert_not_called()
    bar.channel = NS(running=True, images=0)
    bar.on_notice("live", "")
    assert "麦克风已开启" in bar.speaker_status.text()
    assert "语音已开启" in bar.transcript.text()


@pytest.mark.parametrize("msg", sorted(island._VOICE_STATUS))
def test_feedback_after_settled_visible_in_both_layouts(desk, msg):
    bar, _ = desk
    bar.on_notice("done", "目标窗口已显示。")
    bar.voice.say.reset_mock()
    history = bar.logs.toPlainText()
    result = bar.answer.toPlainText()
    bar.show()
    bar.on_notice("voice_status", msg + "。")
    assert bar._settled and bar.mode == "reply"
    assert bar._header_detail() == msg
    bar.collapse()
    assert bar._header_detail() == msg
    bar.reveal()
    assert bar.voice_feedback.text() == msg and not bar.voice_feedback.isHidden()
    assert bar.logs.toPlainText() == history and bar.answer.toPlainText() == result
    assert bar.last_answer == result and bar.state == "done"
    bar.voice.say.assert_not_called()
    bar.on_notice("speech", "")
    assert not bar._voice_tip and bar.voice_feedback.isHidden()


def test_only_fixed_labels_and_current_ownership(desk):
    bar, _ = desk
    bar.engine = NS(generation=6, turn=NS(speech_revision=2))
    for msg in ("secret: internal", "用户录音", "网络调用中"):
        bar.on_notice("notice", msg)
        bar.on_notice("voice_status", msg)
    bar.on_notice("voice_status", "声纹未通过，未转发", generation=5)
    bar.on_notice("voice_status", "声纹未通过，未转发", generation=6, revision=1)
    assert not bar._voice_tip
    bar.on_notice("notice", "这段声音太短或未匹配本人声纹，未转发。")
    assert "未转发" in bar._header_detail()
    bar.on_notice("voice_status", "声音太短，请说完整一句")
    bar.on_notice("voice_status", "已检测到声音，正在验证")
    assert bar._header_detail() == "声音太短，请说完整一句"
    bar.on_notice("voice_status", "声纹已通过，正在识别")
    assert bar._header_detail() == "声纹已通过，正在识别"


def test_local_trial_is_explicit_threaded_and_read_only(desk):
    bar, fake = desk
    main = threading.get_ident()
    worker = []

    def test(cancel):
        worker.append(threading.get_ident())
        return "试说通过"

    fake.test_microphone.side_effect = test
    bar.enroll_btn.click()
    dialog = bar.dialog
    until(lambda: not dialog._busy)
    assert dialog.test_button.isVisible() and "不操作电脑" in dialog.test_hint.text()
    fake.test_microphone.assert_not_called()
    dialog.test_button.click()
    until(lambda: not dialog._busy)
    assert worker and worker[0] != main
    assert "试说通过" in dialog.prompt.text()
    assert "开启实时语音" in dialog.message.text()
    assert dialog.isVisible()
    assert not dialog._samples and not bar.engine and not bar.channel
    fake.enroll.assert_not_called()
    fake.clear.assert_not_called()
    fake.record_sample.assert_not_called()
    dialog.clear_button.click()
    assert "不会关闭" in dialog.message.text()
    assert not dialog.test_button.isVisible()


def test_cancel_does_not_reapply_trial_result(desk):
    bar, fake = desk
    running, exited = threading.Event(), threading.Event()

    def test(cancel):
        running.set()
        cancel.wait(2)
        exited.set()
        return "迟到的试说结果"

    fake.test_microphone.side_effect = test
    bar.enroll_btn.click()
    dialog = bar.dialog
    until(lambda: not dialog._busy)
    dialog.test_button.click()
    until(running.is_set)
    assert not dialog.primary.isEnabled() and not dialog.test_button.isEnabled()
    dialog.cancel_button.click()
    until(exited.is_set)
    assert not bar.dialog and not bar.channel and bar.enroll_btn.isEnabled()
    assert "迟到" not in bar.transcript.text()
    fake.enroll.assert_not_called()
    fake.clear.assert_not_called()


@pytest.mark.asyncio
async def test_unexpected_transport_drop_shown_even_after_result(desk, monkeypatch):
    bar, _ = desk
    engine = NS(armed=True, busy=False, turn=None)
    bar.engine = engine
    channel = NS(running=True, images=0)

    async def run():
        bar.on_notice("answer", "原来的回答")
        raise island.ProtocolFailure("服务中断")

    channel.run = run
    monkeypatch.setattr(island, "load_key", lambda: "dummy")
    monkeypatch.setattr(island, "Duplex", lambda *_: channel)
    bar.mic_task = asyncio.create_task(bar.speak(engine))
    result = await asyncio.gather(bar.mic_task, return_exceptions=True)
    assert isinstance(result[0], island.ProtocolFailure)
    assert "语音已断开" in bar._header_detail()
    assert bar.last_answer == "原来的回答"
    assert "语音已断开" not in bar.logs.toPlainText()
    assert "麦克风未开启" in bar.speaker_status.text()
    assert not bar.channel and bar.voice_btn.text() == "开启实时语音"
