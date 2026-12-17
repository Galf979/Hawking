"""Opt-in three-sample enrollment. No audio is acquired on dialog startup."""

import queue
import threading
import time

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
)

_LINES = (
    "今天阳光很好，我想去河边散散步。",
    "窗外有几只小鸟，正在树枝上唱歌。",
    "周末我们一起喝杯茶，聊聊最近的生活。",
)
_RETENTION = "原始录音仅在本机内存中处理。保存时加密存储声纹模板。声纹识别不能防止录音回放。"
_ERRORS = {
    "check": "无法读取本机声纹状态。请重试。",
    "record": "未能录音。请检查麦克风权限和远程麦克风重定向，再试一次。",
    "test": "试说未完成。请检查麦克风和本机声纹后再试。",
    "enroll": "未能保存声纹。可以重录或稍后重试。",
    "clear": "未能清除本机声纹。请重试。",
}


def _backend():
    from . import speaker_profile

    return speaker_profile


def _work(action, samples, cancel, results):
    """A worker never references a Qt object or retains exceptions with PCM locals."""
    if cancel.is_set():
        return
    value, error = None, ""
    try:
        profile = _backend()
        if cancel.is_set():
            return
        try:
            if action == "check":
                value = bool(profile.registered())
            elif action == "record":
                value = profile.record_sample(cancel)
                if not isinstance(value, bytes) or not value:
                    value, error = None, _ERRORS[action]
            elif action == "test":
                value = profile.test_microphone(cancel)
                if not isinstance(value, str) or not value.strip() or len(value) > 120:
                    value, error = None, _ERRORS[action]
            elif action == "enroll":
                profile.enroll(samples, cancel)
            elif action == "clear":
                profile.clear()
        except profile.VoiceError as exc:
            error = str(exc) or _ERRORS[action]
    except Exception:
        error = _ERRORS[action]
    if not cancel.is_set():
        results.put((value, error))


_STYLE = """
QDialog { background: #101317; }
QLabel, QPushButton { font: 14px 'Microsoft YaHei UI'; color: #edf2f4; background: transparent; }
QLabel#heading { font-size: 22px; font-weight: 600; }
QLabel#hint { font-size: 13px; color: #bcc5cf; }
QLabel#badge { font-size: 12px; padding: 5px 10px; border-radius: 10px;
               background: #18342f; color: #94f6dc; }
QFrame#card { background: #1b2027; border: 1px solid #313941; border-radius: 14px; }
QLabel#step { font-size: 13px; font-weight: 600; color: #87efd7; }
QLabel#phrase { font-size: 18px; font-weight: 600; }
QLabel#warning { font-size: 13px; color: #ffae97; }
QProgressBar { background: #353d48; border: none; border-radius: 3px; }
QProgressBar::chunk { background: #81efd5; border-radius: 3px; }
QPushButton { padding: 9px 13px; background: #2a3039; border: 1px solid transparent;
              border-radius: 9px; }
QPushButton:hover { background: #383f4b; }
QPushButton:focus { border-color: #82e6d0; }
QPushButton#primary { background: #85f6dc; color: #082720; font-weight: 600; }
QPushButton#primary:hover { background: #a9f9e7; }
QPushButton#danger { background: #f7a992; color: #301515; }
QPushButton#remove { background: transparent; padding: 8px 3px; color: #ffad9c; }
QPushButton:disabled, QPushButton#remove:disabled, QPushButton#primary:disabled,
QPushButton#danger:disabled { background: #232831; color: #86919d; }
"""


def _text(value="", name="hint"):
    label = QLabel(value)
    label.setObjectName(name)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


def _button(title, slot, name=""):
    button = QPushButton(title)
    button.setObjectName(name)
    button.setAutoDefault(False)
    button.setDefault(False)
    button.clicked.connect(slot)
    return button


class SpeakerDialog(QDialog):
    """Only commit a complete profile after the user explicitly chooses to save."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Galf Desk · 本机声纹")
        self.setFixedWidth(518)
        self.setStyleSheet(_STYLE)
        self.enrolled = False
        self._known = False
        self._confirm_clear = False
        self._samples = []
        self._busy = ""
        self._cancel = threading.Event()
        self._results = None
        self.destroyed.connect(lambda *_, event=self._cancel: event.set())
        self._timer = QTimer(self)
        self._timer.setInterval(35)
        self._timer.timeout.connect(self._poll)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(26, 23, 26, 24)
        layout.setSpacing(14)
        heading = QHBoxLayout()
        heading.addWidget(_text("本机声纹", "heading"), 1)
        self.badge = _text("正在读取", "badge")
        self.badge.setWordWrap(False)
        heading.addWidget(self.badge)
        layout.addLayout(heading)
        layout.addWidget(
            _text(
                "请在安静环境中由本人单独朗读。每段约 4 秒，点击录制后再开口。"
                "远程使用时，请先在远程客户端开启麦克风重定向。"
            )
        )
        card = QFrame()
        card.setObjectName("card")
        body = QVBoxLayout(card)
        body.setContentsMargins(18, 16, 18, 16)
        body.setSpacing(10)
        self.step = _text(name="step")
        self.prompt = _text(name="phrase")
        self.prompt.setMinimumHeight(54)
        self.meter = QProgressBar()
        self.meter.setTextVisible(False)
        self.meter.setRange(0, 4000)
        self.meter.setFixedHeight(6)
        self.meter.setAccessibleName("当前录制时长")
        for item in (self.step, self.prompt, self.meter):
            body.addWidget(item)
        layout.addWidget(card)
        self.message = _text()
        self.message.setMinimumHeight(42)
        layout.addWidget(self.message)
        testing = QHBoxLayout()
        self.test_button = _button("本机试说", self._test)
        self.test_hint = _text("点击后说一句完整的话。只在本机验证，不上传、不操作电脑。")
        testing.addWidget(self.test_button)
        testing.addWidget(self.test_hint, 1)
        layout.addLayout(testing)
        layout.addWidget(_text(_RETENTION))
        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.clear_button = _button("清除声纹", self._ask_clear, "remove")
        self.back = _button("重录上一段", self._back)
        self.cancel_button = _button("取消", self.reject)
        self.primary = _button("开始录制", self._submit, "primary")
        actions.addWidget(self.clear_button)
        actions.addStretch(1)
        for btn in (self.back, self.cancel_button, self.primary):
            actions.addWidget(btn)
        layout.addLayout(actions)
        self.cancel_button.setFocus()
        self._start("check")

    def _refresh(self, error=""):
        count = len(self._samples)
        busy = bool(self._busy)
        self.badge.setText(("已录入" if self.enrolled else "未录入") if self._known else "本机声纹")
        self.clear_button.setVisible(self.enrolled and not self._confirm_clear)
        can_test = self.enrolled and not count and not self._confirm_clear
        self.test_button.setVisible(can_test)
        self.test_hint.setVisible(can_test)
        self.test_button.setEnabled(can_test and not busy)
        self.back.setVisible(self._confirm_clear or count > 0)
        self.back.setText("返回" if self._confirm_clear else "重录上一段")
        for btn in (self.primary, self.clear_button, self.back):
            btn.setEnabled(not busy)
        self.cancel_button.setEnabled(self._busy != "clear")
        self.cancel_button.setText("取消录制并退出" if self._busy in ("record", "test") else "取消")
        self.meter.setValue(0)
        self.meter.setVisible(not self._confirm_clear)
        if self._confirm_clear:
            step = "本机声纹"
            phrase = "清除已保存的声纹？"
            note = "清除不会关闭“仅本人声音”。若已勾选该项，重新录入前无法开启实时语音。"
            title = "确认清除"
        elif not self._known:
            step, phrase, note = "准备录入", "共 3 段，每段单独录制", "尚未开启麦克风。"
            title = "重试" if not busy else "准备中…"
        elif count == len(_LINES):
            step, phrase = "3 / 3 · 录制完成", "保存后启用声纹筛选，麦克风仍关闭"
            note = (
                "确认替换后，点悬浮岛的「开启实时语音」开始说话。取消会保留原声纹。"
                if self.enrolled
                else "保存后请点悬浮岛的「开启实时语音」。取消将丢弃这三段录音。"
            )
            title = "替换声纹" if self.enrolled else "保存声纹"
            self.meter.setValue(4000)
        else:
            step = f"第 {count + 1} 段 / 3   ·   朗读下方句子"
            phrase = _LINES[count]
            note = (
                "录制时请保持自然语速。录满三段再保存，才会替换原声纹。"
                if self.enrolled
                else "录满三段可保存声纹。保存后还需单独开启实时语音。"
            )
            if count:
                note = f"已完成 {count} 段。准备好后再录下一段。"
            title = "重新录入" if self.enrolled and not count else f"录制第 {count + 1} 段"
        if self._busy == "record":
            step, title, note = f"第 {count + 1} 段 / 3   ·   录音中", "录音中…", "请开始朗读。"
        elif self._busy == "test":
            step, phrase = "本机试说 · 最多 4 秒", "请用平常的音量说一句完整的话"
            title, note = "试说中…", "正在本机验证，试说内容不会触发操作。"
        elif self._busy == "enroll":
            title, note = "保存中…", "正在本机生成并加密声纹模板。"
        elif self._busy == "clear":
            title, note = "清除中…", "正在清除本机声纹。"
        self.step.setText(step)
        self.prompt.setText(phrase)
        self.primary.setText(title)
        self.primary.setObjectName("danger" if self._confirm_clear else "primary")
        self.message.setText(error or note)
        self.message.setObjectName("warning" if error else "hint")
        for item in (self.primary, self.message):
            item.style().unpolish(item)
            item.style().polish(item)

    def _submit(self):
        if self._busy or self._cancel.is_set():
            return
        if not self._known:
            self._start("check")
        elif self._confirm_clear:
            self._start("clear")
        elif len(self._samples) < len(_LINES):
            self._start("record")
        else:
            self._start("enroll")

    def _ask_clear(self):
        if self.enrolled and not self._busy:
            self._confirm_clear = True
            self._refresh()

    def _test(self):
        if (
            self.enrolled
            and not self._samples
            and not self._busy
            and not self._confirm_clear
            and not self._cancel.is_set()
        ):
            self._start("test")

    def _back(self):
        if self._busy:
            return
        if self._confirm_clear:
            self._confirm_clear = False
        elif self._samples:
            self._samples.pop()
        self._refresh()

    def _start(self, action):
        self._busy = action
        self._started = time.monotonic()
        self._refresh()
        self._results = queue.SimpleQueue()
        samples = list(self._samples) if action == "enroll" else []
        worker = threading.Thread(
            target=_work,
            args=(action, samples, self._cancel, self._results),
            daemon=True,
            name="galf-speaker-profile",
        )
        try:
            worker.start()
        except RuntimeError:
            self._busy = ""
            self._results = None
            self._refresh(_ERRORS[action])
            return
        self._timer.start()

    def _poll(self):
        if self._cancel.is_set() or not self._busy:
            return
        try:
            value, error = self._results.get_nowait()
        except queue.Empty:
            if self._busy in ("record", "test"):
                elapsed = int(1000 * (time.monotonic() - self._started))
                self.meter.setValue(min(elapsed, 4000))
                remaining = max(0, 4000 - elapsed)
                text = f"正在录音，约剩 {remaining / 1000:.1f} 秒。" if remaining else "正在检查录音…"
                self.message.setText(text)
            return
        self._timer.stop()
        self._results = None
        action, self._busy = self._busy, ""
        if error:
            self._refresh(error)
            return
        if action == "check":
            self.enrolled = value
            self._known = True
        elif action == "test":
            self._refresh()
            self.step.setText("本机试说 · 已结束")
            self.prompt.setText(value.strip())
            self.message.setText("试说没有开启实时语音。请关闭此窗口，再点「开启实时语音」。")
            self.cancel_button.setText("关闭")
            return
        elif action == "record":
            self._samples.append(value)
        else:
            self.enrolled = action == "enroll"
            self.accept()
            return
        self._refresh()

    def done(self, result):
        # Esc, the window close control and the Cancel button share this path.
        self._cancel.set()
        self._timer.stop()
        self._samples.clear()
        self._results = None
        self._busy = ""
        super().done(result)
