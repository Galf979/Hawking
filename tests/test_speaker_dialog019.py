"""Fake speaker backend, fake PCM, offscreen Qt. No files, microphone or model."""

import threading
import time
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog

from galfdesk import speaker_dialog


class VoiceError(ValueError):
    pass


def wait_for(predicate):
    deadline = time.monotonic() + 2
    while not predicate():
        QApplication.processEvents()
        time.sleep(0.003)
        assert time.monotonic() < deadline


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    if app.platformName() != "offscreen":
        pytest.skip("Requires QT_QPA_PLATFORM=offscreen")
    app.setQuitOnLastWindowClosed(False)
    main_thread = threading.get_ident()
    profiles = NS(
        registered=Mock(return_value=False),
        record_sample=Mock(side_effect=[b"a", b"b", b"c", b"d"]),
        enroll=Mock(),
        clear=Mock(),
        VoiceError=VoiceError,
    )
    workers = []

    def backend():
        workers.append(threading.get_ident())
        return profiles

    monkeypatch.setattr(speaker_dialog, "_backend", backend)
    windows = []

    def open_dialog():
        dialog = speaker_dialog.SpeakerDialog()
        windows.append(dialog)
        dialog.show()
        wait_for(lambda: not dialog._busy)
        return dialog

    try:
        yield open_dialog, profiles
    finally:
        for item in windows:
            item.reject()
            item.deleteLater()
        app.processEvents()
        assert workers and main_thread not in workers


def record(dialog):
    dialog.primary.click()
    wait_for(lambda: not dialog._busy)


@pytest.mark.parametrize("existing", [True, False])
def test_three_explicit_starts_one_explicit_save(setup, existing):
    create, profiles = setup
    profiles.registered.return_value = existing
    dialog = create()
    QTest.keyClick(dialog, Qt.Key.Key_Return)
    profiles.record_sample.assert_not_called()
    profiles.enroll.assert_not_called()
    assert dialog.enrolled is existing
    assert dialog.clear_button.isVisible() is existing
    prompts = set()
    for n in range(1, 4):
        prompts.add(dialog.prompt.text())
        record(dialog)
        assert profiles.record_sample.call_count == n
        profiles.enroll.assert_not_called()
        assert dialog.isVisible()
    assert len(prompts) == 3
    assert ("替换" if existing else "保存") in dialog.primary.text()
    record(dialog)
    assert dialog.result() == QDialog.DialogCode.Accepted
    assert dialog.enrolled and not dialog._samples
    profiles.enroll.assert_called_once_with([b"a", b"b", b"c"], dialog._cancel)
    profiles.clear.assert_not_called()


def test_back_requests_rerecord_but_does_not_start_recording(setup):
    create, profiles = setup
    dialog = create()
    record(dialog)
    record(dialog)
    dialog.back.click()
    assert dialog._samples == [b"a"] and profiles.record_sample.call_count == 2
    record(dialog)
    record(dialog)
    record(dialog)
    profiles.enroll.assert_called_once_with([b"a", b"c", b"d"], dialog._cancel)


@pytest.mark.parametrize("close", ["cancel", "esc", "close"])
def test_exit_drops_completed_samples_and_preserves_previous_template(setup, close):
    create, profiles = setup
    profiles.registered.return_value = True
    dialog = create()
    for _ in range(3):
        record(dialog)
    if close == "cancel":
        dialog.cancel_button.click()
    elif close == "esc":
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
    else:
        dialog.close()
    assert not dialog.isVisible()
    assert not dialog._samples
    assert dialog.result() == QDialog.DialogCode.Rejected
    assert dialog._cancel.is_set() and not dialog._timer.isActive()
    profiles.enroll.assert_not_called()
    profiles.clear.assert_not_called()


@pytest.mark.parametrize("action", ["record", "enroll"])
def test_inflight_cancel_does_not_commit_or_consume_late_results(setup, action):
    create, profiles = setup
    dialog = create()
    started, stopped = threading.Event(), threading.Event()
    writes = []

    def worker(*args):
        cancel = args[-1]
        started.set()
        if not cancel.wait(2):
            writes.append("saved")
        stopped.set()
        return b"late"

    if action == "enroll":
        for _ in range(3):
            record(dialog)
        profiles.enroll.side_effect = worker
    else:
        profiles.record_sample.side_effect = worker
    dialog.primary.click()
    wait_for(started.is_set)
    assert not dialog.primary.isEnabled() and not dialog.clear_button.isEnabled()
    dialog.primary.click()
    dialog.cancel_button.click()
    wait_for(stopped.is_set)
    dialog._poll()
    assert not dialog.isVisible() and not dialog._samples and not dialog.enrolled
    assert profiles.record_sample.call_count == (3 if action == "enroll" else 1)
    assert not writes


def test_clear_requires_confirmation_and_does_not_open_microphone(setup):
    create, profiles = setup
    profiles.registered.return_value = True
    dialog = create()
    dialog.clear_button.click()
    profiles.clear.assert_not_called()
    dialog.back.click()
    assert dialog.enrolled and dialog.clear_button.isVisible()
    dialog.clear_button.click()
    record(dialog)
    profiles.clear.assert_called_once_with()
    profiles.enroll.assert_not_called()
    profiles.record_sample.assert_not_called()
    assert not dialog.enrolled and dialog.result() == QDialog.DialogCode.Accepted


def test_only_known_voice_errors_are_shown_and_empty_recordings_rejected(setup):
    create, profiles = setup
    profiles.record_sample.side_effect = [
        RuntimeError("hidden details"),
        VoiceError("请靠近麦克风"),
        b"",
        b"ok",
    ]
    dialog = create()
    record(dialog)
    assert "hidden details" not in dialog.message.text()
    record(dialog)
    assert dialog.message.text() == "请靠近麦克风"
    record(dialog)
    assert not dialog._samples
    record(dialog)
    assert dialog._samples == [b"ok"]
    profiles.enroll.assert_not_called()


def test_failed_status_check_only_retries_status(setup):
    create, profiles = setup
    profiles.registered.side_effect = [OSError("hidden"), True]
    dialog = create()
    assert not dialog._known
    record(dialog)
    assert dialog.enrolled
    profiles.record_sample.assert_not_called()


def test_enrollment_failure_is_recoverable_without_deleting_old_template(setup):
    create, profiles = setup
    profiles.registered.return_value = True
    profiles.enroll.side_effect = VoiceError("三段声音不一致，请重新录制。")
    dialog = create()
    for _ in range(4):
        record(dialog)
    assert dialog.isVisible() and "不一致" in dialog.message.text()
    profiles.clear.assert_not_called()
    assert dialog.enrolled
    dialog.back.click()
    assert dialog._samples == [b"a", b"b"]
    assert dialog.primary.isEnabled()
