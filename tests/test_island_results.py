"""Test the real island with fake speech, mock desktop inputs and no live service."""

import asyncio
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from PySide6.QtWidgets import QApplication

from galfdesk import island


@pytest.fixture
def ui(monkeypatch):
    monkeypatch.setattr(
        island, "_speaker_backend", lambda: NS(enabled=lambda: False, registered=lambda: False)
    )
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    speaker = Mock(speaking=False, error="")
    monkeypatch.setattr(island, "ReplyVoice", lambda: speaker)
    monkeypatch.setattr(island.NativeDesktop, "foreground", lambda: 0)
    monkeypatch.setattr(island, "load_key", lambda: pytest.fail("unexpected key lookup"))
    bar = island.Island()
    bar.ghost.hold = Mock()
    try:
        yield bar
    finally:
        bar.engine = bar.channel = None
        bar.loop.stop()
        bar.tracker.stop()
        bar.ghost.close()
        bar.hide()
        bar.deleteLater()
        app.processEvents()


@pytest.mark.parametrize(
    "kind,summary",
    [
        ("done", "浏览器已切换到前台。"),
        ("answer", "今天是星期三。"),
        ("clarify", "需要移到前面的窗口是哪一个？"),
        ("error", "目标应用没有响应。"),
    ],
)
def test_only_final_result_is_spoken_once_and_retained(ui, kind, summary):
    ui.on_notice("speech", "开始")
    ui.on_notice("partial", "切换")
    assert ui.answer.toPlainText() == "切换"
    ui.on_notice("caption", "切换到浏览器")
    for event in ("progress", "action", "heartbeat", "retry", "infer", "target", "notice", "interrupt"):
        ui.on_notice(event, "不应显示的步骤")
    ui.track()
    assert ui.message == "正在执行" and not ui.detail and not ui.task_status.text()
    assert ui.answer.toPlainText() == "切换到浏览器"
    assert ui.read_aloud.isChecked()
    ui.voice.say.assert_not_called()
    ui.on_notice(kind, summary)
    ui.on_notice(kind, summary)
    for event in (
        "idle",
        "caption_clear",
        "ready",
        "live",
        "progress",
        "speaking",
        "target",
        "heartbeat",
        "late",
    ):
        ui.on_notice(event, "不应显示的步骤")
    ui.on_notice("caption", "切换到浏览器")
    ui.track()
    assert ui.state == kind and ui.mode == "reply"
    assert ui.last_answer == summary == ui.answer.toPlainText()
    assert "切换到浏览器" in ui.request_line.text()
    assert ui.badge.text() == island.VERSION
    history = ui.logs.toPlainText()
    assert history.count(summary) == history.count("切换到浏览器") == 1
    assert "不应显示的步骤" not in history
    ui.voice.say.assert_called_once_with(summary, kind=kind)


def test_unclear_and_stopped_are_text_only(ui):
    ui.on_notice("partial", "我想")
    ui.on_notice("unclear", "没听清，请再说一次。")
    assert ui.answer.toPlainText() == "没听清，请再说一次。"
    ui.on_notice("caption", "停止执行")
    ui.on_notice("stopped", "已停止")
    assert ui.last_answer == "已停止"
    ui.voice.say.assert_not_called()


def test_no_step_noise_even_when_a_task_is_slow(ui):
    ui.engine = NS(busy=True, turn=NS(started=time.perf_counter() - 30))
    ui.on_notice("caption", "选择我的窗口。")
    ui.on_notice("progress", "正在查询窗口句柄")
    ui.hold_until = time.perf_counter() - 20
    ui.track()
    assert ui.mode == "reply"
    assert ui.message == "正在执行"
    assert "句柄" not in ui.logs.toPlainText()
    ui.engine.busy = False
    ui.on_notice("done", "已切换")
    ui.hold_until = time.perf_counter() - 1
    ui.voice.speaking = True
    ui.track()
    assert ui.mode == "reply"
    ui.voice.speaking = False
    ui.track()
    assert ui.mode == "small" and ui.last_answer == "已切换"
    ui.reveal()
    assert "已切换" in ui.logs.toPlainText()


def test_reply_option_interrupts_speech_but_preserves_history(ui):
    ui.on_notice("caption", "任务一")
    ui.on_notice("done", "完成一")
    ui.voice.stop.reset_mock()
    ui.read_aloud.setChecked(False)
    ui.voice.stop.assert_called_once()
    ui.on_notice("caption", "任务二")
    ui.on_notice("answer", "完成二")
    ui.voice.say.assert_called_once_with("完成一", kind="done")
    assert "完成二" in ui.logs.toPlainText()
    ui.read_aloud.setChecked(True)
    ui.on_notice("caption", "任务三")
    ui.on_notice("answer", "完成三")
    assert ui.voice.say.call_count == 2


def test_live_edits_do_not_steal_focus_or_discard_unsent_text(ui):
    ui.on_notice("caption", "之前的任务")
    ui.reveal()
    ui.editor.setText("我还没有发出去")
    ui.editor.textEdited.emit(ui.editor.text())
    ui.voice.stop.assert_called()
    ui.on_notice("done", "收到任务回复")
    assert ui.mode == "controls" and ui.editor.text() == "我还没有发出去"
    assert "收到任务回复" in ui.logs.toPlainText()
    ui.voice.say.assert_not_called()


def test_keyboard_routes_without_resolving_voice_key_and_fast_result_is_visible(ui, monkeypatch):
    def start(audio, provider, *, text):
        assert audio is None and text == "把浏览器移到前面"
        ui.on_notice("done", "浏览器已显示。")

    engine = NS(arm=Mock(), start=start, busy=False)
    monkeypatch.setattr(island, "VirtualRuntime", lambda *a, **k: engine)
    ui.editor.setText("把浏览器移到前面")
    ui.submit()
    engine.arm.assert_called_once()
    assert engine.reply_voice is ui.voice and ui.channel is None
    assert ui.mode == "reply" and ui.last_answer == "浏览器已显示。"
    ui.voice.say.assert_called_once_with("浏览器已显示。", kind="done")
    ui.on_notice("idle", "")
    assert ui.state == "done"


@pytest.mark.asyncio
async def test_keyboard_fallback_reports_missing_key_without_opening_devices(monkeypatch):
    monkeypatch.setattr(island, "load_key", lambda: "")
    monkeypatch.setattr(island, "Seed", lambda *_: pytest.fail("must not connect"))
    with pytest.raises(island.ProtocolFailure, match="本地"):
        await island._KeyboardFallback().run(NS(check=lambda: None), None)


@pytest.mark.asyncio
async def test_turning_off_microphone_stops_speech_until_next_request(ui):
    ui.mic_task = asyncio.create_task(asyncio.sleep(5))
    ui.on_notice("caption", "正在执行的任务")
    ui.voice.stop.reset_mock()
    ui.voice_toggle()
    await asyncio.gather(ui.mic_task, return_exceptions=True)
    ui.voice.stop.assert_called_once()
    ui.on_notice("done", "麦克风已关时到达的回复")
    assert "麦克风已关时到达的回复" in ui.logs.toPlainText()
    ui.voice.say.assert_not_called()


@pytest.mark.asyncio
async def test_manual_stop_and_exit_end_playback(ui, monkeypatch):
    engine = NS(disarm=Mock(), shutdown=AsyncMock())
    ui.engine = engine
    ui.stop()
    ui.voice.stop.assert_called_once()
    ui.on_notice("done", "迟到的动作")
    ui.voice.say.assert_not_called()
    monkeypatch.setattr(ui, "shutdown", AsyncMock())
    ui.closeEvent(Mock())
    await asyncio.gather(*list(ui.jobs), return_exceptions=True)
    ui.voice.close.assert_called_once()
    engine.shutdown.assert_awaited_once()
