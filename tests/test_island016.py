"""Offscreen dialog and in-memory audio sequences. No real mic, speaker or desktop."""

import asyncio
import time
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from galfdesk import feedback_voice as voice
from galfdesk import island


@pytest.fixture
def ui(monkeypatch):
    monkeypatch.setattr(
        island, "_speaker_backend", lambda: NS(enabled=lambda: False, registered=lambda: False)
    )
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    if app.platformName() != "offscreen":
        pytest.skip("Use the offscreen Qt platform for island tests")
    app.setQuitOnLastWindowClosed(False)
    speech = Mock(speaking=False, playback=None, error="")
    monkeypatch.setattr(island, "ReplyVoice", lambda: speech)
    monkeypatch.setattr(island, "load_key", lambda: pytest.fail("unexpected key access"))
    monkeypatch.setattr(island.NativeDesktop, "foreground", lambda: 0)
    bar = island.Island()
    bar.ghost.hold = Mock()
    try:
        yield bar
    finally:
        bar.engine = bar.channel = None
        bar.loop.stop()
        bar.tracker.stop()
        bar.ghost.close()
        bar.deleteLater()
        app.processEvents()


def start(bar, request="原指令"):
    turn = NS(
        generation=7,
        started=time.perf_counter(),
        user_request=request,
        speech_revision=0,
        speech_additions=(),
    )
    bar.engine = NS(turn=turn, busy=True, generation=7)
    bar.on_notice("caption", request)
    return turn


def test_cumulative_and_revised_draft_do_not_duplicate_or_fill_history(ui):
    assert ui.windowTitle() == ui.badge.text() == f"Galf Desk {island.__version__}"
    for text in ("查看", "查看上次", "查看上次", "查看上次的报告", "打开第二份报告"):
        ui.on_notice("partial", text)
        assert ui.answer.toPlainText() == text
    assert not ui.logs.toPlainText() and ui.speaker.text() == "你"
    ui.on_notice("caption", "打开第二份报告")
    ui.on_notice("progress", "不应显示的过程")
    assert ui.logs.toPlainText().count("打开第二份报告") == 1
    assert "不应显示" not in ui.answer.toPlainText()
    assert ui.answer.focusPolicy() == Qt.FocusPolicy.NoFocus
    ui.voice.say.assert_not_called()


def test_additions_are_joined_only_from_the_owned_turn_and_shown_with_the_receipt(ui):
    turn = start(ui, "查看报告")
    ui.on_notice("speech", "")
    ui.on_notice("partial", "然后")
    assert "查看报告" in ui.request_line.text()
    ui.on_notice("caption", "然后只选中第三项")
    turn.speech_additions = ("然后只选中第三项",)
    turn.speech_revision = 1
    ui.tick()
    assert "补充 1" in ui.speaker.text()
    assert ui.answer.toPlainText() == "然后只选中第三项"
    ui.on_notice("caption", "保留原文")
    turn.speech_additions += ("保留原文",)
    turn.speech_revision += 1
    ui.on_notice("done", "过期回复", generation=7, revision=1)
    ui.on_notice("error", "旧任务", generation=6, revision=2)
    ui.voice.say.assert_not_called()
    ui.on_notice("done", "第三项已选中，内容未变。", generation=7, revision=2)
    assert "查看报告" in ui.request_line.text()
    assert "补充 2" in ui.addition_line.text() and "保留原文" in ui.addition_line.text()
    assert ui.answer.toPlainText() == "第三项已选中，内容未变。"
    assert "过期回复" not in ui.logs.toPlainText() and "旧任务" not in ui.logs.toPlainText()
    ui.voice.say.assert_called_once_with("第三项已选中，内容未变。", kind="done")
    ui.track()
    assert "查看报告" not in ui.accessibleDescription() + ui.windowTitle()


@pytest.mark.parametrize("confirmed", [False, True])
def test_old_completion_during_speech_waits_for_a_real_caption_or_rejection(ui, confirmed):
    start(ui)
    ui.on_notice("partial", "新指令草稿")
    ui.on_notice("done", "原指令的回执", generation=7, revision=0)
    assert ui.answer.toPlainText() == "新指令草稿"
    ui.voice.say.assert_not_called()
    if confirmed:
        ui.on_notice("caption", "新指令")
        ui.on_notice("done", "原指令的回执", generation=7, revision=0)
        ui.on_notice("caption_clear", "")
        assert ui.answer.toPlainText() == "新指令"
        assert "原指令的回执" not in ui.logs.toPlainText()
        ui.voice.say.assert_not_called()
    else:
        ui.on_notice("caption_clear", "")
        assert ui.answer.toPlainText() == "原指令的回执"
        ui.voice.say.assert_called_once_with("原指令的回执", kind="done")


def test_noise_restores_final_text_without_replaying_it(ui):
    ui.on_notice("caption", "问题")
    ui.on_notice("answer", "最终答复。")
    ui.on_notice("partial", "误识别")
    ui.on_notice("caption_clear", "")
    ui.on_notice("aside", "迟到的插话")
    ui.on_notice("ignored", "")
    assert ui.answer.toPlainText() == "最终答复。" and ui.state == "answer"
    ui.voice.say.assert_called_once_with("最终答复。", kind="answer")


@pytest.mark.asyncio
async def test_previous_engine_and_old_runtime_task_cannot_finish_the_current_generation(ui):
    start(ui)
    ui._engine_notice(NS(), "done", "旧引擎")
    ui.engine.tasks = {asyncio.current_task()}
    ui.engine.task = object()
    ui._engine_notice(ui.engine, "done", "旧任务")
    assert ui.answer.toPlainText() == "原指令" and not ui.last_answer
    ui.voice.say.assert_not_called()


@pytest.mark.asyncio
async def test_reconnection_denies_old_session_callbacks_even_with_the_same_engine(ui, monkeypatch):
    callbacks = []

    class Synthetic:
        def __init__(self, engine, key, receive, meter):
            callbacks.append(receive)

        async def run(self):
            if len(callbacks) == 1:
                raise island.ProtocolFailure("会话已关闭")
            callbacks[-1]("caption", "当前任务")
            callbacks[0]("answer", "过期输出")
            callbacks[-1]("answer", "新答复")

    monkeypatch.setattr(island, "load_key", lambda: "")
    monkeypatch.setattr(island, "Duplex", Synthetic)
    ui.engine = NS(armed=True, busy=False)
    ui.mic_task = asyncio.create_task(ui.speak(ui.engine))
    await asyncio.wait_for(ui.mic_task, 2)
    assert len(callbacks) == 2 and ui.answer.toPlainText() == "新答复"
    assert "过期输出" not in ui.logs.toPlainText()
    ui.voice.say.assert_called_once_with("新答复", kind="answer")


def test_stage_text_and_private_thinking_are_never_shown_or_read_aloud(ui):
    ui.on_notice("caption", "问题")
    ui.on_notice("progress", "步骤不可见")
    ui.on_notice("answer", "<think>内部过程</think>简洁回答。")
    assert ui.answer.toPlainText() == "简洁回答。"
    assert "内部过程" not in ui.logs.toPlainText() and "步骤不可见" not in ui.logs.toPlainText()
    ui.voice.say.assert_called_once_with("简洁回答。", kind="answer")
    assert not voice._reply("<analysis>不完整", "answer")
    assert voice._reply("隐藏</think>答复。", "answer") == "答复。"


def test_voice_cursor_follows_audio_without_replacing_or_selecting_text(ui):
    text = "收到😀。第一项已核实。"
    ui.on_notice("caption", "核对第一项")
    ui.on_notice("done", text)
    ui.voice.playback = (text, 0.1)
    ui.tick()
    assert ui.answer.extraSelections()[0].cursor.selectedText() == "收到😀。"
    ui.voice.playback = (text, 0.8)
    ui.tick()
    assert ui.answer.extraSelections()[0].cursor.selectedText() == "第一项已核实。"
    assert not ui.answer.textCursor().hasSelection()
    assert "播报中" in ui.speaker.text() and ui.answer.toPlainText() == text
    ui.read_aloud.setChecked(False)
    assert not ui.answer.extraSelections() and "播报中" not in ui.speaker.text()
    assert island._spoken_span(text, ("来自旧任务", 0.5)) is None


def test_background_draft_does_not_steal_editor_or_enable_muted_audio(ui):
    start(ui)
    ui.reveal()
    ui.editor.setText("尚未提交的内容")
    ui.editor.textEdited.emit(ui.editor.text())
    ui.on_notice("partial", "另一个问题")
    ui.on_notice("caption", "另一个问题")
    ui.on_notice("answer", "只显示文字")
    assert ui.mode == "controls" and ui.editor.text() == "尚未提交的内容"
    assert "只显示文字" in ui.logs.toPlainText() and not ui.isVisible()
    ui.voice.say.assert_not_called()


def test_audio_progress_is_bound_to_current_pcm_and_stops_immediately(monkeypatch):
    speaker = voice.ReplyVoice()
    token = speaker._current = voice._Playback()
    speaker._utterance = "最终回复"

    class Stream:
        def __init__(self, **options):
            self.callback = options["callback"]
            self.finish = options["finished_callback"]

        def __enter__(self):
            self.callback(bytearray(voice.CHUNK), voice.BLOCK, None, None)
            assert speaker.playback == ("最终回复", 0.5)
            with pytest.raises(voice.sd.CallbackStop):
                self.callback(bytearray(voice.CHUNK), voice.BLOCK, None, None)
            self.finish()
            return self

        def __exit__(self, *args):
            pass

    monkeypatch.setattr(voice.sd, "RawOutputStream", Stream)
    assert speaker.playback is None
    voice._play(b"0" * (voice.CHUNK * 2), token)
    speaker.stop()
    assert speaker.playback is None and not speaker.speaking
