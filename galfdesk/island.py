"""Galf Desk. Animated top-centred live activity, controls and readable conversations."""

import asyncio
import json
import math
import time
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QFont,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QTextCursor,
    QTextOption,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QGraphicsOpacityEffect,
    QLineEdit,
    QPlainTextEdit,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)
from websockets.exceptions import ConnectionClosed

from . import __version__, ark_transport, displays
from .config import BASE, VAULT, load_key, problem
from .contract import contains_key
from .credentials import KeyDialog
from .diagnostics import Recorder
from .feedback_voice import ReplyVoice, final_text
from .ghost import Ghost
from .live import Duplex
from .native import NativeDesktop
from .runtime import ProtocolFailure, describe
from .sandbox import button, label, row, stack
from .seed import Seed
from .speech import keyboard_cue
from .task_memory import TaskMemory
from .virtual import VirtualRuntime

MINT = "#7dffda"
VERSION = f"Galf Desk {__version__}"
_QWEN_NAME = "Qwen3.8-Omni-Flash-Realtime"
_QWEN_HELP = "Qwen 密钥支持 DASHSCOPE_API_KEY 环境变量和本地加密存储。"
PLANNER_PROFILES = {
    "realtime": ("豆包实时优先", "DeepSeek", "DeepSeek V4.1 Flash 1214"),
    "deepseek": ("A", "DeepSeek 1214", "DeepSeek V4.1 Flash 1214"),
    "evolving": ("B", "Seed Evolving", "Seed Evolving"),
    "turbo": ("C", "Seed 2.2 Turbo", "Seed 2.2 Turbo"),
}
_SPEAKER_ERROR = "无法验证声纹，已阻止开麦。请检查本机模型或重新录入。"
_SPEAKER_SETUP = (
    "尚未录入声纹，已阻止开麦。点「录入声纹」开始设置，或取消勾选「仅本人声音」使用普通模式。"
)
_CAPTION_HINT = "说话时，这里会实时显示听到的内容。"
_AFTER_ENROLLMENT = "声纹已保存。麦克风尚未开启，请点「开启实时语音」后再说话。"
_VOICE_STATUS = {
    "已检测到声音，正在验证",
    "声音太短，请说完整一句",
    "声纹未通过，未转发",
    "声纹已通过，正在识别",
    "未收到声音，检查远程麦克风",
    "声音过小，请靠近麦克风",
    "音频有丢帧，请重新说一句",
}
_REJECTED_VOICE = {"声音太短，请说完整一句", "声纹未通过，未转发", "发言过短或声纹不匹配，未转发"}
_AUDIO_NOTICES = {
    "这段声音太短或未匹配本人声纹，未转发。": "发言过短或声纹不匹配，未转发",
    "音频有丢帧，正在继续聆听": "音频有丢帧，正在继续聆听",
    "没有收到完整的语音文字，未替换当前任务。": "听写不完整，未切换任务",
    "画面暂时不可用，保留语音连接并重试": "画面暂时不可用，语音仍在线",
}


def _speaker_backend():
    from . import speaker_profile

    return speaker_profile


_STOP_HINT = "开麦后可说「停止」 · 双击 Esc 停止全部"
_RESULT = {
    "done": "已完成",
    "answer": "Galf Desk",
    "clarify": "需要确认",
    "error": "执行受阻",
    "stopped": "已停止",
    "unclear": "请再说一次",
}
_ACTIVITY = {
    "progress",
    "action",
    "retry",
    "target",
    "pending",
    "connect",
    "ready",
    "infer",
    "heartbeat",
}
STYLE = """
QWidget {font:14px 'Microsoft YaHei UI'; color:#f5f6fa; background:transparent;}
QLabel#sub {color:#b4b8c3;font-size:12px}
QLabel#state {color:#85f0db;font-size:12px;}
QPushButton {background:#25262e;border:0;padding:7px 13px;border-radius:14px;min-height:23px;}
QPushButton:hover {background:#383b48}
QPushButton#primary {background:#85f6dc;color:#0a2524;font-weight:600}
QPushButton#primary:hover {background:#acffe8}
QPushButton#danger {background:#391e24;color:#ff9b9e}
QPushButton:disabled,QPushButton#danger:disabled {color:#80828b;background:#191a1e}
QPushButton#link {background:transparent;color:#b4b9c5;font-size:12px;padding:2px 5px;}
QPushButton#link:hover {background:#282a33;color:#fff;}
QLineEdit {background:#191b20;border:1px solid #30343b;border-radius:15px;padding:10px;color:#fafafa;selection-background-color:#297865;}
QLineEdit:focus{border-color:#76d9c8}
QComboBox {font-size:13px;background:#191b20;border:1px solid #30343b;border-radius:10px;padding:5px 10px;}
QComboBox:hover {border-color:#76d9c8}
QComboBox:disabled {color:#ced5df}
QComboBox QAbstractItemView {background:#191b20;color:#f5f6fa;selection-background-color:#245e58;}
QPlainTextEdit {background:#121318;border:0;border-radius:12px;padding:6px;font:13px 'Microsoft YaHei UI';color:#d2d5df;}
QTextEdit {border:0;font:16px 'Microsoft YaHei UI';color:#f5f7fb;padding:0px;selection-background-color:#365895;}
QCheckBox {font:13px 'Microsoft YaHei UI';spacing:7px}
QCheckBox:disabled {color:#acb3bd}
QCheckBox::indicator {width:14px;height:14px;border-radius:5px;background:#323841;border:1px solid #575f70}
QCheckBox::indicator:checked {background:#77efcf;border:3px solid #245e58;width:10px;height:10px}
QScrollBar:vertical {background:transparent;border:none;width:6px}
QScrollBar::handle:vertical {background:#515461;border-radius:3px;min-height:24px}
QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{height:0px}
"""


def application_icon():
    """Prefer the packaged multi-resolution icon, with an in-memory fallback."""
    path = Path(__file__).resolve().parent.parent / "GalfDesk.ico"
    if path.is_file():
        icon = QIcon(str(path))
        if not icon.isNull():
            return icon
    pix = QPixmap(128, 128)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setBrush(QColor("#0c1319"))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(0, 0, 128, 128, 33, 33)
    hue = QLinearGradient(28, 76, 100, 44)
    hue.setColorAt(0, QColor("#64c6ff"))
    hue.setColorAt(1, QColor(MINT))
    p.setPen(QPen(hue, 9, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    for i, height in enumerate((7, 17, 32, 19, 36, 20, 7)):
        x = 64 + 13 * (i - 3)
        p.drawLine(x, 64 - height, x, 64 + height)
    p.end()
    return QIcon(pix)


def font(px, bold=False):
    f = QFont("Microsoft YaHei UI")
    f.setPixelSize(px)
    f.setWeight(QFont.Weight.DemiBold if bold else QFont.Weight.Normal)
    return f


def spring(pos, speed, goal, dt, omega=24.0):
    """Exact displacement for a damped oscillator; preserve velocity on retargeting."""
    z = 0.815
    w = omega * math.sqrt(1 - z * z)
    d = pos - goal
    k = (speed + z * omega * d) / w
    decay = math.exp(-z * omega * dt)
    a = math.cos(w * dt)
    b = math.sin(w * dt)
    result = decay * (d * a + k * b)
    velocity = decay * w * (k * a - d * b) - z * omega * result
    if abs(result) < 0.27 and abs(velocity) < 8:
        return goal, 0.0
    return goal + result, velocity


def _spoken_span(text, playback):
    """Map an approximate audio position to a short phrase, in Qt UTF-16 offsets."""
    if not isinstance(playback, tuple) or len(playback) != 2:
        return None
    phrase, fraction = playback
    if not isinstance(phrase, str) or not isinstance(fraction, (float, int)):
        return None
    if not text.startswith(phrase):
        # Speech can omit a link or truncate a long answer. Never highlight a
        # different passage just because it has the same number of characters.
        phrase = phrase.removesuffix("。")
        if not phrase or not text.startswith(phrase):
            return None
    if not phrase or not 0 <= fraction < 1:
        return None
    target = int(fraction * len(phrase))
    start = 0
    for end, char in enumerate(phrase, 1):
        if end - start >= 16 or end == len(phrase) or char in "，。！？；、,;!?\n":
            if target < end:
                left = len(phrase[:start].encode("utf-16-le")) // 2
                return left, len(phrase[:end].encode("utf-16-le")) // 2
            start = end
    return None



# Non-secret interface choices, kept next to the encrypted keys in the local folder.
_PREFS = VAULT.parent / "preferences.json"


def _load_pref(key, default):
    try:
        value = json.loads(_PREFS.read_text(encoding="utf-8")).get(key)
    except (OSError, ValueError, AttributeError):
        return default
    return value if isinstance(value, type(default)) else default


def _save_pref(key, value):
    try:
        data = json.loads(_PREFS.read_text(encoding="utf-8")) if _PREFS.exists() else {}
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data[key] = value
    try:
        _PREFS.parent.mkdir(parents=True, exist_ok=True)
        _PREFS.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


class _KeyboardFallback:
    """Local commands and the optional planner are selected before opening a speech connection."""

    async def run(self, turn, audio):
        key = load_key()
        if problem(key):
            raise ProtocolFailure("此请求需要豆包语音服务。请在设置中配置密钥，或输入本地操作指令。")
        turn.check()
        await Seed(key).run(turn, keyboard_cue())


class Island(QWidget):
    def __init__(self, owner=None, *, qwen=False, planner_profile="legacy"):
        if planner_profile != "legacy" and (qwen or planner_profile not in PLANNER_PROFILES):
            raise ValueError("请选择一个有效的豆包组合或千问单模型。")
        super().__init__(
            None,
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.NoDropShadowWindowHint,
        )
        self.owner = owner
        self.setWindowTitle(VERSION)
        icon = owner.windowIcon() if owner is not None else QApplication.windowIcon()
        self.setWindowIcon(application_icon() if icon.isNull() else icon)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setStyleSheet(STYLE)
        self.engine = self.channel = self.mic_task = None
        self.voice = ReplyVoice()
        self.memory = TaskMemory()
        self.recorder = None
        self._settled = False
        self._silent = False
        self._user = ""
        self._user_at = 0.0
        self._original = ""
        self._additions = ()
        self._before_speech = None
        self._deferred_result = None
        self._audio_session = None
        self._voice_tip = ""
        self._voice_tip_timer = QTimer(self)
        self._voice_tip_timer.setSingleShot(True)
        self._voice_tip_timer.timeout.connect(self._clear_voice_tip)
        self._reply_text = ""
        self._reply_draft = False
        self._spoken = None
        self._spoken_fraction = None
        self._voice_error = ""
        self.jobs = set()
        self.ghost = Ghost()
        self.last_foreign = 0
        self.message = VERSION
        self._last_title = ""
        self.detail = ""
        self.state = "idle"
        self.mode = "small"
        self.last_line = ""
        self.hover = -2
        self.magnitude = self.amplitude = 0.0
        self.hold_until = 0.0
        self.dialog = None
        self.quitting = False
        self.previous = time.perf_counter()
        self.switch_time = self.previous
        self.w, self.h = 288.0, 56.0
        self.vw = self.vh = 0.0
        self.cx = self.top = 0
        self.top_inset = 2
        self.resize(288, 56)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.drawer = QWidget(self)
        self.drawer.setFixedWidth(436)
        layout = QVBoxLayout(self.drawer)
        layout.setSpacing(10)
        layout.setContentsMargins(0, 4, 0, 0)
        self.editor = QLineEdit()
        self.editor.setPlaceholderText("给 Galf Desk 下指令，按回车发送")
        self.editor.setClearButtonEnabled(True)
        self.editor.returnPressed.connect(self.submit)
        self.editor.textEdited.connect(self.mute_current)
        self.send = button("发送", self.submit, "primary")
        self.voice_btn = button("开启实时语音", self.voice_toggle, "primary")
        self.brake = button("停止", self.stop, "danger")
        self.brake.setToolTip("停止操作和共享，也可双击 Esc。开麦时说「停止」可结束当前任务。")
        self.model_picker = QComboBox()
        self.model_picker.setAccessibleName("当前模型")
        self.model_picker.setToolTip("语音和键盘使用同一个模式。请先停止操作，再切换模型。")
        self.model_picker.setMinimumWidth(312)
        self.model_picker.addItem("豆包 · 实时音视频", "doubao")
        self.model_picker.addItem(_QWEN_NAME, "qwen")
        for key, (group, compact, _) in PLANNER_PROFILES.items():
            if key == "realtime":
                self.model_picker.addItem(group, key)
                self.model_picker.setItemData(
                    self.model_picker.count() - 1, QColor(MINT), Qt.ItemDataRole.ForegroundRole
                )
            else:
                self.model_picker.addItem(f"{group} · 豆包实时 + {compact}", key)
        self._selection = (
            "qwen" if qwen else "doubao" if planner_profile == "legacy" else planner_profile
        )
        self.model_picker.setCurrentIndex(self.model_picker.findData(self._selection))
        self.message = self._idle_title()
        self.settings_btn = button("密钥说明" if qwen else "设置", self.configure, "link")
        self.system_pointer = QCheckBox("系统鼠标")
        self.system_pointer.setChecked(_load_pref("system_pointer", True))
        self.system_pointer.setToolTip("取消勾选可用后台虚拟指针。启动后先点「停止」再切换。")
        self.pointer_note = label("", "state", True)
        self.share = QCheckBox("同步整个桌面")
        self.share.setChecked(True)
        self.boost = QCheckBox("智能增强")
        self._doubao_boost = True
        self.boost.setChecked(not qwen)
        self.boost.setEnabled(self._selection == "doubao")
        self.read_aloud = QCheckBox("播报回复")
        self.read_aloud.setChecked(True)
        self.read_aloud.setToolTip("使用本机语音，只播报最终回复。关闭后保留文字。")
        self.read_aloud.toggled.connect(self.toggle_replies)
        self._enrolling = False
        self._speaker_required = False
        self._speaker_session = None
        self._speaker_blocked = False
        self.speaker_only = QCheckBox("仅本人声音")
        self.speaker_only.setToolTip(
            "使用本机声纹筛选语音指令。先点停止，再更改此项。键盘输入不受影响。"
        )
        self.speaker_status = label("", "sub")
        self.enroll_btn = button("录入声纹", self.enroll_speaker)
        self.enroll_btn.setToolTip("打开本机声纹设置，点击开始后才录音。")
        self.speaker_only.toggled.connect(self._toggle_speaker)
        self._refresh_speaker()
        self.scope = label("", "sub", True)
        self.system_pointer.toggled.connect(self.policy)
        # Remembered across launches: the choice was reset to the system mouse every start.
        self.system_pointer.toggled.connect(lambda on: _save_pref("system_pointer", bool(on)))
        self.share.toggled.connect(self.policy)
        self.model_picker.currentIndexChanged.connect(self._model_changed)
        self.logs = QPlainTextEdit()
        self.logs.setReadOnly(True)
        self.logs.setMaximumBlockCount(250)
        self.logs.setFixedHeight(105)
        self.transcript = label(self._speaker_warning or _CAPTION_HINT, "sub", True)
        self.transcript.setMaximumHeight(66)
        self.voice_feedback = label("", "state", True)
        self.voice_feedback.hide()
        self.draft = ""
        self.small = label(_STOP_HINT, "sub")
        self.preview_btn = button("浏览器", self.show_browser, "link")
        self.badge = label(VERSION, "state")
        stack(
            layout,
            row(self.editor, self.send, gap=7),
            row(self.voice_btn, self.preview_btn, self.brake, gap=8),
            row(label("当前模型", "sub"), self.model_picker, gap=8),
            row(self.system_pointer, 1, self.share, 1, self.boost, 1, self.read_aloud, gap=6),
            row(self.speaker_only, self.speaker_status, 1, self.enroll_btn, gap=10),
            self.pointer_note,
            self.scope,
            self.voice_feedback,
            self.transcript,
            row(label("对话记录", "sub"), button("清除记忆", self.clear_memory, "link"), 1, self.badge),
            self.logs,
            row(
                self.settings_btn,
                button("退出", self.close, "link"),
                1,
                self.small,
                gap=4,
            ),
        )
        self.policy()
        self.drawer.hide()
        self.reply = QWidget(self)
        self.reply.setFixedWidth(436)
        read = QVBoxLayout(self.reply)
        read.setContentsMargins(0, 0, 0, 0)
        read.setSpacing(7)
        self.answer = QTextEdit()
        self.request_line = label("", "sub")
        self.request_line.setFixedWidth(432)
        self.request_line.hide()
        self.addition_line = label("", "state")
        self.addition_line.setFixedWidth(432)
        self.addition_line.hide()
        self.speaker = label("Galf", "state")
        self.task_status = label("", "state", True)
        self.task_status.hide()
        self.answer.setReadOnly(True)
        self.answer.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.answer.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.answer.setFixedWidth(436)
        self.answer.document().setDocumentMargin(1)
        self.answer.setCursor(Qt.CursorShape.IBeamCursor)
        stack(
            read,
            self.request_line,
            self.addition_line,
            self.answer,
            self.task_status,
            row(
                self.speaker,
                1,
                button("查看记录", lambda: self.reveal(False), "link"),
                button("继续输入", lambda: self.reveal(True), "link"),
                button("收起 ↑", self.collapse, "link"),
                gap=6,
            ),
        )
        self.reply.hide()
        self.effect = {}
        for view in (self.drawer, self.reply):
            fade = QGraphicsOpacityEffect(view)
            fade.setOpacity(0.0)
            view.setGraphicsEffect(fade)
            self.effect[view] = fade
        self.logs.setPlaceholderText("你的指令和 Galf 的回复会显示在这里。")
        self.loop = QTimer(self)
        self.loop.setTimerType(Qt.TimerType.PreciseTimer)
        self.loop.setInterval(16)
        self.loop.timeout.connect(self.tick)
        self.tracker = QTimer(self)
        self.tracker.setInterval(280)
        self.tracker.timeout.connect(self.track)
        self.brake.setEnabled(False)
        self.last_answer = ""
        self.polished = False

    @property
    def qwen_only(self):
        return self._selection == "qwen"

    @property
    def planner_profile(self):
        return self._selection if self._selection in PLANNER_PROFILES else "legacy"

    def _idle_title(self):
        if self._selection == "realtime":
            return "豆包实时优先"
        if self._selection in PLANNER_PROFILES:
            group, name, _ = PLANNER_PROFILES[self._selection]
            return f"{group} · {name}"
        return "Qwen · 单模型" if self.qwen_only else VERSION

    def _model_changed(self):
        new = self.model_picker.currentData()
        if self.engine is not None or new is None:
            # Disabled widgets can still receive programmatic changes. Never
            # let their label diverge from the active session's actual provider.
            if new != self._selection:
                self.model_picker.setCurrentIndex(self.model_picker.findData(self._selection))
            return
        if self._selection == "doubao":
            self._doubao_boost = self.boost.isChecked()
        self._selection = new
        self.boost.setChecked(self._doubao_boost if new == "doubao" else not self.qwen_only)
        self.boost.setEnabled(new == "doubao")
        self.settings_btn.setText("密钥说明" if self.qwen_only else "设置")
        self.transcript.setText(self._speaker_warning or _CAPTION_HINT)
        self.set_status(self._idle_title())
        self.policy()

    def _lock_speaker(self, locked):
        self.speaker_only.setEnabled(not locked)
        self.enroll_btn.setEnabled(not locked)

    def _speaker_state(self):
        if self.channel and self.channel.running:
            return "已录入 · 麦克风已开启"
        return "已录入 · 麦克风未开启"

    def _sync_speaker_state(self):
        if self._speaker_required and not self._speaker_blocked:
            self.speaker_status.setText(self._speaker_state())
            self.speaker_only.setAccessibleDescription(self.speaker_status.text())

    def _show_voice_tip(self, text, duration=4200):
        # This is a microphone indicator only. It never belongs in a task's
        # history, TTS, transcript, completion state or generation counters.
        self._voice_tip_timer.stop()
        self._voice_tip = text
        self.voice_feedback.setText(text)
        self.voice_feedback.setVisible(bool(text))
        if duration and text:
            self._voice_tip_timer.start(duration)
        self.drawer.adjustSize()
        self.animate()

    def _clear_voice_tip(self):
        if self._voice_tip:
            self._show_voice_tip("")

    def _header_detail(self):
        if self.mode != "controls" and self._voice_tip:
            return self._voice_tip
        if (
            self.mode == "small"
            and not self.detail
            and self.state == "idle"
            and self._speaker_required
            and not self._speaker_blocked
            and not (self.channel and self.channel.running)
            and not (self.mic_task and not self.mic_task.done())
        ):
            return self.speaker_status.text()
        return self.detail

    def _refresh_speaker(self):
        # Read flags only. Opening the island must not start enrollment or load a recognizer.
        self._speaker_warning = ""
        try:
            profile = _speaker_backend()
            required = profile.enabled()
            if type(required) is not bool:
                raise ValueError
            self._speaker_required = required
            self._speaker_blocked = required and profile.ready() is not True
            registered = getattr(profile, "registered", None)
            has_template = bool(registered and registered())
            if self._speaker_blocked:
                if registered and not has_template:
                    status = "请先录入声纹"
                    self._speaker_warning = _SPEAKER_SETUP
                else:
                    status = "声纹不可用，已阻止开麦"
                    self._speaker_warning = _SPEAKER_ERROR
            elif required:
                status = self._speaker_state()
            else:
                status = "已录入 · 筛选关闭" if has_template else "未录入"
        except Exception:
            has_template = False
            # Unknown or damaged settings cannot silently disable an existing filter.
            self._speaker_required = self._speaker_blocked = True
            status = "配置不可用，已阻止开麦"
            self._speaker_warning = _SPEAKER_ERROR
        style = "primary" if self._speaker_blocked else "secondary"
        if self.enroll_btn.objectName() != style:
            self.enroll_btn.setObjectName(style)
            self.enroll_btn.style().unpolish(self.enroll_btn)
            self.enroll_btn.style().polish(self.enroll_btn)
        with QSignalBlocker(self.speaker_only):
            self.speaker_only.setChecked(self._speaker_required)
        self.speaker_status.setText(status)
        self.speaker_only.setAccessibleDescription(status)
        self.enroll_btn.setText("声纹管理 / 试说" if has_template else "录入声纹")
        return not self._speaker_blocked

    def _toggle_speaker(self, checked):
        if self.engine is not None or self._enrolling:
            with QSignalBlocker(self.speaker_only):
                self.speaker_only.setChecked(self._speaker_required)
            return
        try:
            _speaker_backend().set_enabled(checked)
        except Exception:
            self.transcript.setText("声纹设置未更改，请先录入声纹并检查本机模型。")
        else:
            self.transcript.setText("开启语音后只接收本人的指令。" if checked else "已关闭声纹筛选。")
        if not self._refresh_speaker():
            self.transcript.setText(self._speaker_warning)
        self.policy()

    def enroll_speaker(self):
        if self.engine is not None or self._enrolling or self.quitting:
            return
        try:
            from .speaker_dialog import SpeakerDialog

            dialog = SpeakerDialog(self)
        except Exception:
            self.transcript.setText("无法打开声纹设置。请检查本机声纹模块。")
            return
        self._enrolling = True
        self._lock_speaker(True)
        self.dialog = dialog
        dialog.finished.connect(self._enrollment_done)
        dialog.open()

    def _enrollment_done(self, result):
        dialog, self.dialog = self.dialog, None
        saved = bool(result == 1 and getattr(dialog, "enrolled", False))
        self._enrolling = False
        if dialog is not None:
            dialog.deleteLater()
        if self.quitting:
            return
        self._lock_speaker(self.engine is not None)
        self._refresh_speaker()
        self.transcript.setText(
            self._speaker_warning or (_AFTER_ENROLLMENT if saved else _CAPTION_HINT)
        )
        if saved and self._speaker_required and not self._speaker_blocked:
            self._clear_voice_tip()
            self.set_status("声纹已保存", "点麦克风开启实时语音")
            self.reveal()
        self.policy()

    def _verify_voice_settings(self):
        if self._enrolling or not self._refresh_speaker():
            raise ProtocolFailure(self._speaker_warning or _SPEAKER_ERROR)
        if self._speaker_session is not None and self._speaker_session != self._speaker_required:
            raise ProtocolFailure("声纹设置已变化，请停止当前会话后再开启语音。")

    def policy(self):
        self.boost.setToolTip(
            "当前组合已启用方舟规划。要单独关闭增强，请切回豆包实时音视频。"
            if self._selection in PLANNER_PROFILES
            else ""
        )
        self.pointer_note.setText(
            "会移动系统指针并点击。手动移动鼠标不会自动取消任务。"
            if self.system_pointer.isChecked()
            else "后台模式使用虚拟指针，不移动系统鼠标。"
        )
        self.system_pointer.setAccessibleDescription(self.pointer_note.text())
        if self.qwen_only:
            scope = "整个屏幕" if self.share.isChecked() else "任务窗口画面"
            self.scope.setText(
                "语音和键盘仅使用 Qwen，智能增强已关闭。阿里云百炼按量计费，"
                f"可接收指令、近期任务和{scope}。开麦后持续发送声音和画面。"
            )
        elif self._selection in PLANNER_PROFILES:
            _, _, model = PLANNER_PROFILES[self._selection]
            scope = "整个屏幕" if self.share.isChecked() else "任务窗口画面"
            audio = (
                "正在使用本机听写。"
                if getattr(self.channel, "local", False)
                else f"开麦后豆包实时接收声音和{scope}。"
            )
            if self._selection == "realtime":
                self.scope.setText(
                    audio + "豆包主控多步操作，复杂任务和键盘指令由方舟 DeepSeek 处理。"
                    "指令、近期任务和截图可能发往方舟，按量计费。"
                )
            else:
                self.scope.setText(
                    audio + f"方舟的 {model} 辅助规划，可接收指令、近期任务和截图。服务按量计费。"
                )
        elif getattr(self.channel, "local", False):
            self.scope.setText(
                "本机转写中文，保持任务窗口画面更新。开通智能增强后，语句、近期上下文和任务画面可发给方舟，可能计费。"
            )
        else:
            self.scope.setText(
                (
                    "开麦后将持续发送声音和整个屏幕。"
                    if self.share.isChecked()
                    else "开麦后将持续发送声音和任务窗口画面。"
                )
                + "模型读取近期任务。开启增强后，语音和键盘请求可连同任务画面发给方舟。自动执行，可能计费。"
            )
        self.drawer.adjustSize()
        if self.mode == "controls":
            self.animate()

    def _system_active(self):
        return self.engine is not None and self.system_pointer.isChecked()

    def align_display(self):
        layout = displays.current()
        if layout:
            display = layout.primary
            left, top, right, _ = display.work
            self.cx, y = display.to_qt((left + right) // 2, top)
            self.top = y + self.top_inset
        else:
            screen = QApplication.primaryScreen()
            if screen is None:
                return
            rect = screen.availableGeometry()
            self.cx = rect.center().x() + 1
            self.top = rect.y() + self.top_inset
        self.move(self.cx - self.width() // 2, self.top)

    def present(self):
        self.align_display()
        self.tracker.start()
        self.previous = time.perf_counter()
        # Keep the island and pointer visible to remote desktop users. The
        # model's own DesktopScreen masks the windows returned by exclusions().
        self.show()
        self.raise_()
        self.loop.start()

    def reveal(self, focus=False):
        self.mode = "controls"
        self.drawer.show()
        self.hold_until = 0
        if focus:
            self.activateWindow()
            self.editor.setFocus()
        self.animate()

    def collapse(self):
        self.mode = "small"
        self.editor.clearFocus()
        self.animate()

    def _editing(self):
        return self.mode == "controls" and (self.editor.hasFocus() or bool(self.editor.text()))

    def _sync_playback(self):
        if self._reply_draft:
            self._spoken_fraction = None
            return
        playback = None
        if not self._silent and self.read_aloud.isChecked() and self.mode == "reply":
            playback = getattr(self.voice, "playback", None)
        self._spoken_fraction = (
            playback[1] if isinstance(playback, tuple) and len(playback) == 2 else None
        )
        caption = "Galf  ·  播报中" if self._spoken_fraction is not None else "Galf"
        if caption != self.speaker.text():
            self.speaker.setText(caption)
        span = _spoken_span(self._reply_text, playback)
        if span == self._spoken:
            return
        self._spoken = span
        if not span:
            self.answer.setExtraSelections([])
            return
        mark = QTextEdit.ExtraSelection()
        cursor = QTextCursor(self.answer.document())
        cursor.setPosition(span[0])
        cursor.setPosition(span[1], QTextCursor.MoveMode.KeepAnchor)
        mark.cursor = cursor
        mark.format.setForeground(QColor(MINT))
        mark.format.setBackground(QColor(24, 86, 75, 135))
        self.answer.setExtraSelections([mark])

    def show_text(self, text, duration=12, *, draft=False, stage="", request="", additions=()):
        text = str(text).strip()
        if not text:
            return
        for line, value in (
            (self.request_line, "你  ·  " + request if request else ""),
            (
                self.addition_line,
                f"补充 {len(additions)}  ·  {additions[-1]}" if additions and not draft else "",
            ),
        ):
            line.setText(line.fontMetrics().elidedText(value, Qt.TextElideMode.ElideMiddle, 426))
            line.setVisible(bool(value))
        role = f"你  ·  补充 {len(additions)}" if additions else "你"
        self.speaker.setText(role if draft else "Galf")
        if self._spoken:
            self._spoken = None
            self.answer.setExtraSelections([])
        document = self.answer.document()
        if text != self._reply_text:
            if draft and self._reply_draft and text.startswith(self._reply_text):
                cursor = QTextCursor(document)
                cursor.movePosition(QTextCursor.MoveOperation.End)
                cursor.insertText(text[len(self._reply_text) :])
            else:
                self.answer.setPlainText(text)
            self._reply_text = text
        self._reply_draft = draft
        if document.textWidth() != 418:
            document.setTextWidth(418)
        height = max(29, min(92 if draft else 259, math.ceil(document.size().height()) + 8))
        self.answer.setFixedHeight(height)
        self.answer.moveCursor(
            QTextCursor.MoveOperation.End if draft else QTextCursor.MoveOperation.Start
        )
        self.task_status.setText(stage)
        self.task_status.setVisible(bool(stage))
        extra = (26 if request else 0) + (26 if additions and not draft else 0)
        self.reply.setFixedHeight(height + 42 + (29 if stage else 0) + extra)
        if self._editing():
            return
        self.reply.show()
        self.mode = "reply"
        self.hold_until = time.perf_counter() + max(duration, min(35, len(text) / 5))
        self.animate()

    def animate(self):
        if self.loop.interval() != 16:
            self.loop.setInterval(16)
        if not self.loop.isActive():
            self.previous = time.perf_counter()
            self.loop.start()
        self.update()

    def set_status(self, title, detail=""):
        if (title, detail) == (self.message, self.detail) and self.loop.isActive():
            return
        if title != self.message:
            self._last_title = self.message
            self.switch_time = time.perf_counter()
        self.message = title
        self.detail = detail
        self.animate()

    def log(self, text):
        if text == self.last_line:
            return
        self.last_line = text
        self.logs.appendPlainText(datetime.now().strftime("%H:%M:%S") + "   " + str(text))
        self.logs.verticalScrollBar().setValue(self.logs.verticalScrollBar().maximum())

    def track(self):
        busy = bool(self.engine and self.engine.busy)
        # Expose status without copying a transcript into the window title.
        live = bool(self.channel and self.channel.running)
        mode = "系统鼠标" if self.system_pointer.isChecked() else "后台模式"
        status = "执行中" if busy else "空闲"
        audio = "语音已开启" if live else "语音未开启"
        description = f"{mode}，{status}，{audio}"
        if self.qwen_only:
            description = "Qwen，" + description
        elif self._selection == "realtime":
            description = "豆包实时优先，DeepSeek 辅助，" + description
        elif self._selection in PLANNER_PROFILES:
            group, _, model = PLANNER_PROFILES[self._selection]
            description = f"{group} · 豆包实时 + {model}，{description}"
        if self._speaker_required:
            description += (
                "，" + self.speaker_status.text() if self._speaker_blocked else "，仅本人声音"
            )
        self._sync_speaker_state()
        if self._voice_tip:
            description += "，" + self._voice_tip
        if self.accessibleDescription() != description:
            self.setAccessibleDescription(description)
        self.ghost.hold(busy and not self._settled)
        hwnd = NativeDesktop.foreground()
        if hwnd and hwnd not in self.exclusions():
            self.last_foreign = hwnd
        if self.engine:
            self.engine.last_foreign = self.last_foreign
        error = self.voice.error if self.read_aloud.isChecked() else ""
        if error != self._voice_error:
            self._voice_error = error
            self.read_aloud.setToolTip(error or "使用本机语音，只播报最终回复。")
            self.badge.setText("播报不可用  ·  " + VERSION if error else VERSION)
        if self.channel and self.channel.running:
            self.small.setText(
                "本机识别  ·  说「停止」或双击 Esc"
                if getattr(self.channel, "local", False)
                else f"共享 {self.channel.images} 帧  ·  说「停止」或双击 Esc"
            )
        if (
            self.mode == "reply"
            and self.hold_until
            and time.perf_counter() > self.hold_until
            and not self.underMouse()
            and not self.voice.speaking
            and not busy
        ):
            self.collapse()
        if self.mode == "small" and self.state in _RESULT and time.perf_counter() > self.hold_until:
            self.state = "idle"
            self.set_status(
                self.listening() if self.channel and self.channel.running else self._idle_title()
            )

    def listening(self):
        if self.qwen_only:
            return "Qwen · 正在聆听"
        if self._selection == "realtime" and not getattr(self.channel, "local", False):
            return "豆包实时 · 聆听"
        return "本机听写" if getattr(self.channel, "local", False) else "正在聆听"

    @staticmethod
    def _turn_request(turn):
        for field in ("original_request", "user_request", "text", "transcript"):
            value = getattr(turn, field, "")
            if isinstance(value, str) and value.strip():
                return "" if contains_key(value) else value.strip()
        return ""

    def _sync_additions(self, *, render=True):
        """Join only final speech already accepted by the active task, never model goals."""
        if self._settled or not self._user or self.state in ("speech", "partial"):
            return
        turn = getattr(self.engine, "turn", None)
        parts = getattr(turn, "speech_additions", ())
        if not isinstance(parts, tuple) or not parts or parts == self._additions:
            return
        if getattr(turn, "generation", None) != getattr(self.engine, "generation", None):
            return
        if not all(isinstance(part, str) and part.strip() and not contains_key(part) for part in parts):
            return
        original = self._turn_request(turn)
        if not original or (self._user != original and self._user not in parts):
            return
        self._original, self._additions = original, parts
        if render and self.mode == "reply" and self._reply_draft:
            self.show_text(parts[-1], draft=True, request=original, additions=parts)

    def tick(self):
        now = time.perf_counter()
        dt = min(0.05, max(0.001, now - self.previous))
        self.previous = now
        live = bool(self.channel and self.channel.running)
        busy = bool(self.engine and self.engine.busy)
        if busy:
            self._sync_additions()
        self._sync_playback()
        body = self.drawer if self.mode == "controls" else self.reply if self.mode == "reply" else None
        if body is self.drawer:
            # Richer captions may wrap after the drawer first opened. Only
            # grow for the current disclosure and caption, never clip the stop controls.
            required = body.layout().heightForWidth(body.width())
            if required > body.height():
                body.resize(body.width(), required)
        detail = self._header_detail()
        target_w = 484 if body else (374 if detail else 328) + (8 if self.hover != -2 else 0)
        target_h = body.height() + 76 if body else (64 if detail else 56)
        self.w, self.vw = spring(self.w, self.vw, target_w, dt, 25)
        self.h, self.vh = spring(self.h, self.vh, target_h, dt, 22)
        w, h = round(self.w), round(self.h)
        if w != self.width() or h != self.height():
            self.setGeometry(self.cx - w // 2, self.top, w, h)
        fading = False
        for view, fade in self.effect.items():
            show = view is body
            if not show and not view.isVisible():
                continue
            alpha = min(1.0, max(0.0, (w - 385) / 85), max(0.0, (h - 64) / 45)) if show else 0.0
            old = fade.opacity()
            value = alpha + (old - alpha) * math.exp(-dt * (21 if show else 39))
            if abs(value - alpha) < 0.015:
                value = alpha
            else:
                fading = True
            if value != old:
                fade.setOpacity(value)
            transparent = not show or value < 0.55
            if view.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents) != transparent:
                view.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, transparent)
            view.move((w - view.width()) // 2, 54 + int((1 - value) * 8))
            if not show and value < 0.02:
                view.hide()
        level = self.magnitude if live else 0.0
        rate = 23 if level > self.amplitude else 8
        self.amplitude += (level - self.amplitude) * (1.0 - math.exp(-dt * rate))
        still = not self.vw and not self.vh and not fading and now - self.switch_time > 0.35
        if still:
            if not (live or busy or self.voice.speaking):
                self.loop.stop()
            elif self.loop.interval() != 32:
                self.loop.setInterval(32)
        self.update()

    def exclusions(self):
        return {int(w.winId()) for w in (self, self.owner, self.ghost, self.dialog) if w is not None}

    def show_browser(self):
        self.submit("打开浏览器")

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        now = time.perf_counter()
        w = self.width()
        h = self.height()
        opened = min(1.0, max(0.0, (h - 60) / 100))
        rad = min(29, (h - 11) / 2)
        p.setPen(Qt.PenStyle.NoPen)
        for j in range(6, 0, -1):
            p.setBrush(QColor(0, 0, 0, 5 + (6 - j) * 3))
            p.drawRoundedRect(
                QRectF(7 - j, 5 - j * 0.5, w - 14 + 2 * j, h - 12 + 1.4 * j), rad + j, rad + j
            )
        p.setPen(QPen(QColor(255, 255, 255, 48), 1.05))
        bg = QLinearGradient(0, 4, 0, h)
        bg.setColorAt(0, QColor("#101115") if opened else QColor("#060709"))
        bg.setColorAt(1, QColor("#050509"))
        p.setBrush(bg)
        p.drawRoundedRect(QRectF(7, 4, w - 14, h - 12), rad, rad)
        live = bool(self.channel and self.channel.running)
        busy = bool(self.engine and self.engine.busy)
        mid = 27 + min(4, max(0, (h - 56) / 2))
        accent = QColor("#ff9a85" if self.state == "error" else MINT)
        left = 34
        p.setBrush(QColor("#0c2422") if not busy else QColor("#151f31"))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QPointF(left, mid), 16, 16)
        if self._spoken_fraction is not None:
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(accent, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawArc(
                QRectF(left - 16, mid - 16, 32, 32), 90 * 16, -round(self._spoken_fraction * 5760)
            )
        elif busy:
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(accent, 1.7, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawArc(QRectF(left - 16, mid - 16, 32, 32), int(-(now % 1) * 360 * 16), 95 * 16)
        grad = QLinearGradient(left - 10, mid + 8, left + 10, mid - 10)
        grad.setColorAt(0, QColor("#64c6ff"))
        grad.setColorAt(1, accent)
        p.setPen(QPen(grad, 2.1, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        if self.state == "done":
            path = QPainterPath(QPointF(left - 6, mid))
            path.lineTo(left - 1, mid + 5)
            path.lineTo(left + 7, mid - 5)
            p.drawPath(path)
        else:
            for i in range(7):
                wave = 0.5 + 0.5 * math.sin(now * 10 + i * 1.28)
                amplitude = (1.4, 3.8, 7.2, 5.5, 8.2, 4.0, 1.8)[i]
                if live or busy:
                    amplitude = 1.5 + wave * (3.2 + self.amplitude * 7 if live else 5.0)
                x = left + (i - 3) * 3.15
                p.drawLine(QPointF(x, mid - amplitude), QPointF(x, mid + amplitude))
        detail = self._header_detail()
        short = bool(detail and (not opened or self.mode != "controls"))
        p.setFont(font(13 if short else 15, True))
        p.setPen(QColor("#f4f6fa"))
        baseline = mid - 2 if short else mid + 5
        fade = min(1.0, max(0.0, (now - self.switch_time) / 0.14)) if self._last_title else 1.0
        blend = 1.0 - (1.0 - fade) ** 3
        if blend < 1:
            p.setOpacity(1 - blend)
            p.drawText(
                60,
                round(baseline - 5 * blend),
                p.fontMetrics().elidedText(self._last_title, Qt.TextElideMode.ElideRight, w - 195),
            )
            p.setOpacity(blend)
        p.drawText(
            60,
            round(baseline + 5 * (1 - blend)),
            p.fontMetrics().elidedText(self.message, Qt.TextElideMode.ElideRight, w - 195),
        )
        p.setOpacity(1)
        if short:
            p.setFont(font(11))
            p.setPen(QColor("#afb4c0"))
            p.drawText(
                60,
                round(mid + 13),
                p.fontMetrics().elidedText(detail, Qt.TextElideMode.ElideRight, w - 190),
            )
        for i, x in enumerate((w - 107, w - 70, w - 33)):
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#333743" if self.hover == i else "#202329"))
            if i == 0 and live:
                p.setBrush(accent)
            p.drawEllipse(QPointF(x, mid), 15, 15)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(
                QPen(
                    QColor("#072923" if i == 0 and live else "#f2f4f8"),
                    1.55,
                    Qt.PenStyle.SolidLine,
                    Qt.PenCapStyle.RoundCap,
                )
            )
            if i == 0:
                p.drawRoundedRect(QRectF(x - 2.5, mid - 8, 5, 10), 2.5, 2.5)
                p.drawArc(QRectF(x - 5.5, mid - 7, 11, 12), 180 * 16, 180 * 16)
                p.drawLine(QPointF(x, mid + 5), QPointF(x, mid + 8))
            elif i == 1:
                p.drawRoundedRect(QRectF(x - 8, mid - 5, 16, 10), 2, 2)
                for dx in (-4, 0, 4):
                    p.drawPoint(QPointF(x + dx, mid - 2))
                p.drawLine(QPointF(x - 3, mid + 2), QPointF(x + 3, mid + 2))
            elif self.engine:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor("#ff776c"))
                p.drawRoundedRect(QRectF(x - 5, mid - 5, 10, 10), 2.7, 2.7)
            else:
                for dx in (-5, 0, 5):
                    p.drawPoint(QPointF(x + dx, mid))
        p.end()

    def part(self, x):
        return next(
            (
                i
                for i, cx in enumerate((self.width() - 107, self.width() - 70, self.width() - 33))
                if abs(x - cx) < 17
            ),
            -1,
        )

    def enterEvent(self, e):
        self.hover = -1
        self.animate()

    def mouseMoveEvent(self, e):
        self.hover = self.part(e.position().x()) if e.position().y() < 57 else -1
        mode = "系统鼠标" if self.system_pointer.isChecked() else "后台模式"
        self.setToolTip(
            [
                f"开启或关闭实时语音 · {mode} · 按设置共享画面",
                f"用键盘输入 · {mode}",
                "停止全部" if self.engine else "展开设置",
                "查看对话记录",
            ][self.hover]
        )
        self.animate()

    def leaveEvent(self, e):
        self.hover = -2
        self.animate()

    def mousePressEvent(self, e):
        if e.position().y() > 56:
            return
        n = self.part(e.position().x())
        if n == 0:
            self.voice_toggle()
        elif n == 2 and self.engine:
            self.stop()
        elif n == 1:
            self.reveal(True)
        elif self.mode != "small":
            self.collapse()
        else:
            self.reveal()

    def launch(self, coro):
        engine = self.engine
        job = asyncio.create_task(coro)
        self.jobs.add(job)

        def done(t):
            self.jobs.discard(t)
            if not t.cancelled() and (exc := t.exception()) and engine is self.engine:
                self.on_notice("error", describe(exc))

        job.add_done_callback(done)
        return job

    def enable_history(self):
        if not self.qwen_only:
            asyncio.get_event_loop().call_soon(ark_transport.warm)
        self.memory = TaskMemory(BASE / ".local" / "tasks.dpapi")
        self.recorder = Recorder()
        self.logs.setToolTip("本机加密保留最近 20 条任务与答复，最长 7 天。清除记忆会停止当前任务。")
        for entry in self.memory.recent():
            stamp = datetime.fromtimestamp(entry["at"]).strftime("%m-%d %H:%M")
            self.logs.appendPlainText(
                stamp + "  你  ·  " + entry["request"] + "\n" + "Galf  ·  " + entry["result"]
            )
        self.logs.verticalScrollBar().setValue(self.logs.verticalScrollBar().maximum())
        if self.memory.failed:
            self.transcript.setText("本机历史暂时无法读取，本次仍可继续使用。")

    def clear_memory(self):
        self.stop()
        self.memory.clear()
        self.logs.clear()
        self.last_line = self.last_answer = ""
        self._reply_text = ""
        self._reply_draft = False
        self._spoken = None
        self.answer.setExtraSelections([])
        self.answer.clear()
        self.request_line.clear()
        self.addition_line.clear()
        self.transcript.setText(
            "已清空当前任务记忆。" if not self.memory.failed else "会话已清理，本机记录未能清除。"
        )
        self.reveal()

    def ensure(self):
        if self._enrolling:
            return None
        if self.engine:
            return self.engine
        e = None

        def receive(kind, text):
            if e is not None and self.engine is e:
                self._engine_notice(e, kind, text)

        e = VirtualRuntime(
            receive,
            None,
            self.stop,
            excluded=self.exclusions(),
            share=self.share.isChecked(),
            system_pointer=self.system_pointer.isChecked(),
            autonomous=True,
            pointer=self.aim,
            model_led=True,
        )
        e.reply_voice = self.voice
        e.qwen_only = self.qwen_only
        e.planner_profile = self.planner_profile
        e.enhance = not e.qwen_only and (e.planner_profile != "legacy" or self.boost.isChecked())
        e.memory = self.memory
        e.recorder = self.recorder
        e.last_foreign = self.last_foreign
        try:
            e.arm()
        except Exception:
            self.launch(e.shutdown())
            self.on_notice("error", "未能启用桌面操作")
            return None
        self.engine = e
        self._speaker_session = self._speaker_required
        self._lock_speaker(True)
        self.model_picker.setEnabled(False)
        self.system_pointer.setEnabled(False)
        self.share.setEnabled(False)
        self.boost.setEnabled(False)
        self.brake.setEnabled(True)
        return e

    def aim(self, x, y, action, hwnd):
        if self._system_active():
            # The real cursor does the work; the AI cursor flies alongside so the user sees
            # where the agent acts. It never delays the action.
            self.ghost.aim(x, y, action, hwnd)
            return 0.0
        return self.ghost.aim(x, y, action, hwnd)

    def submit(self, manual=None):
        text = manual if isinstance(manual, str) else self.editor.text().strip()
        if not text:
            return
        if text in ("停", "停止", "取消", "暂停"):
            self.editor.clear()
            self.stop()
            return
        if contains_key(text) or not text.isprintable() or len(text) > 500:
            self.transcript.setText("请输入不含密钥的单行文字，最多 500 字")
            return
        self.voice.stop()
        self._settled = False
        self._silent = False
        e = self.ensure()
        if not e:
            return
        if getattr(e, "check_progress", None) and e.busy:
            from .continuation import progress_query

            if progress_query(text):
                self.editor.clear()
                self.collapse()
                self.request(text)
                if e.check_progress(text) is True:
                    return
        if self.channel:
            self.channel.invalidate()
        if not isinstance(manual, str):
            self.editor.clear()
        self.collapse()
        self.request(text)
        if e.qwen_only:
            e.start(None, text=text)
        else:
            e.start(None, _KeyboardFallback(), text=text)

    def mute_current(self):
        self._silent = True
        self.voice.stop()
        self._sync_playback()

    def toggle_replies(self, enabled):
        if not enabled:
            self.voice.stop()
            self._sync_playback()

    def request(self, text):
        self._before_speech = self._deferred_result = None
        self._user = self._original = text
        self._additions = ()
        self._user_at = time.perf_counter()
        self.draft = ""
        self._silent = self._editing()
        self._settled = False
        self.log("你  ·  " + text)
        self.transcript.setText("你  ·  " + text[-80:])
        self.state = "processing"
        self.set_status("正在处理")
        self.show_text(text, 12, draft=True)

    def voice_toggle(self):
        self.mute_current()
        self._clear_voice_tip()
        if self.mic_task and not self.mic_task.done():
            self.mic_task.cancel()
            return
        try:
            self._verify_voice_settings()
        except ProtocolFailure as exc:
            self.transcript.setText(("请先点「停止」更改语音设置。" if self.engine else "") + str(exc))
            self.reveal()
            return
        qwen_key = None
        if self.qwen_only:
            from .qwen_config import load_qwen

            try:
                qwen_key = load_qwen().strip()
            except Exception:
                # Keep loader errors, workstation details and key material out of the UI.
                qwen_key = ""
            if not qwen_key:
                self.configure()
                self.transcript.setText("未读取到 Qwen 密钥。" + _QWEN_HELP)
                return
        elif problem(load_key()):
            self.configure()
            return
        self._settled = False
        e = self.ensure()
        if e:
            self.transcript.setText("正在连接语音服务…")
            self.collapse()
            self.mic_task = self.launch(self.speak(e, qwen_key=qwen_key))

    async def speak(self, engine, *, qwen_key=None):
        self.voice_btn.setText("关闭语音")
        self.set_status("Qwen · 连接中" if self.qwen_only else "连接中")
        mic = asyncio.current_task()

        def receiver():
            # Reconnects reuse the same engine and mic task. Keep the transport
            # callbacks separate so the old connection cannot restart playback.
            session = self._audio_session = object()

            def receive(kind, text):
                if (
                    self.engine is engine
                    and self._audio_session is session
                    and self.mic_task is mic
                    and not mic.cancelling()
                ):
                    if kind == "error" and self._settled:
                        self._show_voice_tip("语音服务异常，请重新开麦", 8000)
                    else:
                        self.on_notice(kind, text)

            return receive

        async def fallback(error, stream):
            if self.engine is not engine or not engine.armed or mic.cancelling():
                return
            self._verify_voice_settings()
            from .local_voice import LocalVoice

            self.channel = LocalVoice(engine, receiver(), self.meter, self.channel.invalidate)
            self.policy()
            if not self._settled and not engine.busy:
                self.set_status("切换本机听写")
            async with engine.feed.active():
                await self.channel.run(stream)

        failures = 0
        unexpected_drop = False
        try:
            if self.qwen_only or getattr(engine, "qwen_only", False) is True:
                # A separate branch keeps Qwen audio out of both the Doubao
                # reconnect loop and its local transcription fallback.
                if not engine.armed or self.engine is not engine:
                    return
                try:
                    self._verify_voice_settings()
                    from .qwen_live import QwenDuplex

                    if not qwen_key:
                        from .qwen_config import load_qwen

                        qwen_key = load_qwen().strip()
                    if not qwen_key:
                        raise ProtocolFailure(_QWEN_HELP)
                    self.channel = QwenDuplex(engine, qwen_key, receiver(), self.meter)
                    await self.channel.run()
                except ProtocolFailure:
                    unexpected_drop = True
                    raise
                except Exception:
                    unexpected_drop = True
                    raise ProtocolFailure("Qwen 实时连接失败，请检查密钥、模型权限和网络。") from None
                return
            while engine.armed and self.engine is engine:
                self._verify_voice_settings()
                self.channel = Duplex(engine, load_key(), receiver(), self.meter)
                self.channel.on_exhausted = fallback
                started_at = time.perf_counter()
                try:
                    await self.channel.run()
                    break
                except (ConnectionClosed, TimeoutError, OSError, ProtocolFailure) as exc:
                    self._audio_session = None
                    if getattr(self.channel, "local", False):
                        unexpected_drop = True
                        raise
                    is_session_rotate = isinstance(exc, ProtocolFailure) and "会话已关闭" in str(exc)
                    is_transient = not isinstance(exc, ProtocolFailure) or is_session_rotate
                    if not is_transient:
                        unexpected_drop = True
                        raise
                    if time.perf_counter() - started_at >= 12.0:
                        failures = 0
                    else:
                        failures += 1
                    if failures >= 3:
                        unexpected_drop = True
                        raise
                    if not self._settled and not engine.busy:
                        self.set_status("重新连接")
                    else:
                        self._show_voice_tip("语音已断开，正在重连")
                    await asyncio.sleep(0.25 if is_session_rotate else 0.7 * failures)
        except Exception:
            # This also covers failure before a channel exists, e.g. a
            # disconnected microphone or an invalidated speaker profile.
            unexpected_drop = True
            raise
        finally:
            if self.engine is engine and self.mic_task is mic:
                self._audio_session = None
                self.magnitude = 0.0
                self.voice_btn.setText("开启实时语音")
                self.channel = None
                self._sync_speaker_state()
                self.transcript.setText(
                    self._speaker_warning or "麦克风已关闭。点「开启实时语音」后再说话。"
                )
                self.policy()
                self.small.setText(_STOP_HINT)
                if unexpected_drop:
                    self._show_voice_tip("语音已断开，请点麦克风重连", 0)
                elif self._settled:
                    self._show_voice_tip("麦克风已关闭")
                else:
                    self._clear_voice_tip()
                if unexpected_drop and not self._settled:
                    self.set_status("语音已断开", "请点击话筒重新开启")
                elif not engine.busy and not self._settled:
                    self.set_status("Galf Desk", "语音已关闭")

    def meter(self, n):
        self.magnitude = min(1.0, n / 1800)

    def _engine_notice(self, engine, kind, text):
        """Reject a detached task even when its engine has installed a new turn."""
        if engine is not self.engine:
            return
        if isinstance(getattr(engine, "tasks", None), set):
            try:
                caller = asyncio.current_task()
            except RuntimeError:
                caller = None
            if caller is not None and caller in engine.tasks and caller is not engine.task:
                return
        turn = getattr(engine, "turn", None)
        self.on_notice(
            kind,
            text,
            generation=getattr(turn, "generation", None),
            revision=getattr(turn, "speech_revision", None),
        )

    def _begin_speech(self):
        if self._before_speech is not None:
            return
        self._before_speech = (
            self.state,
            self.message,
            self.detail,
            self.mode,
            self._settled,
            self._silent,
            self._reply_text,
            self._reply_draft,
            self.hold_until,
            self.transcript.text(),
        )
        self.voice.stop()
        self._settled = False
        self._silent = self._editing()
        self.draft = ""

    def _clear_speech(self):
        """A discarded draft must not erase a task or the last accepted result."""
        previous, self._before_speech = self._before_speech, None
        delayed, self._deferred_result = self._deferred_result, None
        self.draft = ""
        if previous is None:
            return
        state, title, detail, mode, settled, silent, text, draft, until, transcript = previous
        self.state, self._settled, self._silent = state, settled, silent or self._editing()
        self.transcript.setText(transcript)
        self.set_status(title, detail)
        if self.mode == "reply":
            if mode == "reply" and text:
                self.show_text(
                    text,
                    draft=draft,
                    request=self._original if self._additions or not draft else "",
                    additions=self._additions,
                )
                self.hold_until = until
            else:
                self.collapse()
        if delayed:
            kind, message, generation, revision = delayed
            self.on_notice(kind, message, generation=generation, revision=revision)

    def on_notice(self, kind, text, *, generation=None, revision=None):
        """Only user input starts a new exchange. Late transport events never replace a reply."""
        turn = getattr(self.engine, "turn", None)
        if (
            self.quitting
            or (generation is not None and getattr(self.engine, "generation", None) != generation)
            or (revision is not None and getattr(turn, "speech_revision", None) != revision)
        ):
            return
        if kind == "mic_silent":
            # The device name comes from the local sound system, never from a model.
            device = "".join(ch for ch in str(text or "") if ch.isprintable())[:40]
            self._show_voice_tip(
                (f"麦克风“{device}”没有声音" if device else "麦克风没有声音")
                + "：在系统声音设置里把输入换成正在用的麦克风，再重启 Galf Desk",
                duration=15000,
            )
            return
        if kind in ("voice_status", "notice"):
            if isinstance(text, str):
                value = text.rstrip("。")
                tip = (
                    value
                    if kind == "voice_status" and value in _VOICE_STATUS
                    else _AUDIO_NOTICES.get(text)
                )
                # Keep a rejection legible if another brief noise immediately
                # starts checking; a successful new match always takes priority.
                if tip and not (
                    self._voice_tip in _REJECTED_VOICE
                    and self._voice_tip_timer.remainingTime() > 2800
                    and tip not in _REJECTED_VOICE
                    and tip != "声纹已通过，正在识别"
                ):
                    self._show_voice_tip(tip)
            return
        if kind == "live":
            self._sync_speaker_state()
            if self.channel and self.channel.running:
                self._clear_voice_tip()
                self.transcript.setText("语音已开启，请说话。")
        if kind == "acknowledgement":
            # A short positive aside must not own the pending task's result.
            if text and not contains_key(text):
                self.log("你  ·  " + text)
            self._clear_speech()
            return
        if self._settled and kind not in ("speech", "partial", "caption"):
            return
        if kind == "caption_clear":
            self._clear_speech()
            return
        if kind == "aside":
            if self._before_speech:
                return
            if not getattr(self.engine, "busy", False):
                kind = "answer"
        if kind in _RESULT or kind == "aside":
            text = final_text(text)
            if not text:
                return
            if contains_key(text):
                text = "回复中可能包含密钥，已隐藏。"
                self._silent = True
            if self._before_speech and (
                kind in ("answer", "done", "clarify") or (kind == "error" and generation is not None)
            ):
                self._deferred_result = (kind, text, generation, revision)
                return
            if generation is not None and self._user_at > getattr(turn, "started", float("inf")):
                original = self._turn_request(turn)
                if (
                    original
                    and kind not in ("aside", "stopped")
                    and self._user != original
                    and self._user not in getattr(turn, "speech_additions", ())
                ):
                    return
            self._sync_additions(render=False)
            self._before_speech = self._deferred_result = None
        if kind == "ignored":
            if self._before_speech:
                self._clear_speech()
                return
            self._settled = True
            self.ghost.hold(False)
            self.draft = ""
            self.collapse()
            self.set_status(
                self.listening() if self.channel and self.channel.running else self._idle_title()
            )
            return
        if kind == "aside":
            self.log("Galf  ·  " + text)
            self.show_text(text, 6, request=self._user)
            if self.read_aloud.isChecked() and not self._silent and not self._editing():
                self.voice.say(text, kind="answer")
            self._settled = False
            self.state = "processing"
            if turn:
                self._user = self._original = self._turn_request(turn) or self._user
                self._sync_additions(render=False)
            self.set_status("正在执行")
            return
        if kind in ("speech", "partial", "caption"):
            self._clear_voice_tip()
            if (
                self._settled
                and kind == "caption"
                and text == self._user
                and (not self.channel or time.perf_counter() - self._user_at < 2.0)
            ):
                return
            self._begin_speech()
            if kind == "speech":
                self.state = "speech"
                self.set_status("正在听")
                self.transcript.setText("正在听…")
                return
            text = str(text).strip()
            if not text or contains_key(text):
                if kind == "caption":
                    self._clear_speech()
                return
            if kind == "caption":
                self.request(text)
            else:
                if text == self.draft:
                    return
                self.draft = text
                self.state = "partial"
                self.transcript.setText("你  ·  " + text[-80:])
                self.set_status("正在听")
                self.show_text(
                    text,
                    10,
                    draft=True,
                    request=self._original if getattr(self.engine, "busy", False) else "",
                )
            return
        if kind == "stroke":
            points, hwnd = text
            self.ghost.trace(points, hwnd, duration=0.4)
            return
        if kind in _RESULT:
            message = text
            self.ghost.hold(False)
            self._settled = True
            self.state = kind
            self.last_answer = message
            self.set_status(_RESULT[kind])
            self.log("Galf  ·  " + message)
            self.show_text(
                message,
                32 if kind == "clarify" else 16,
                request=self._original or self._user or self.draft,
                additions=self._additions,
            )
            self.draft = ""
            if kind in ("stopped", "unclear"):
                self.voice.stop()
            elif self.read_aloud.isChecked() and not self._silent and not self._editing():
                self.voice.say(message, kind=kind)
            return
        if kind in _ACTIVITY:
            if self.state in ("speech", "partial"):
                return
            if self.state != "processing" and not (self.engine and self.engine.busy):
                return
            self.ghost.hold(True)
            self.state = "processing"
            self.set_status("正在执行")
            return
        if kind in ("live", "idle") and self.state not in ("processing", "speech", "partial"):
            self.state = "idle"
            self.set_status(self.listening())
            if kind == "live" and getattr(self.channel, "local", False):
                self.show_text("已切换到本机听写，仍可说出指令。", 6)

    def configure(self):
        if self.qwen_only:
            self.transcript.setText(_QWEN_HELP)
            self.reveal()
            return
        self.stop()
        self.dialog = KeyDialog(self)
        self.dialog.open()

    def stop(self):
        self.mute_current()
        self._settled = True
        self._user = self._original = self.draft = ""
        self._additions = ()
        self._before_speech = self._deferred_result = self._audio_session = None
        self.magnitude = 0.0
        engine, self.engine = self.engine, None
        self.ghost.hide()
        if engine:
            engine.disarm()
            if self.mic_task:
                self.mic_task.cancel()
            self.launch(engine.shutdown())
        self.mic_task = self.channel = None
        self._speaker_session = None
        self._clear_voice_tip()
        self._sync_speaker_state()
        self.transcript.setText(self._speaker_warning or "麦克风已关闭。点「开启实时语音」后再说话。")
        self.policy()
        self.voice_btn.setText("开启实时语音")
        self.model_picker.setEnabled(True)
        self._lock_speaker(self._enrolling)
        self.system_pointer.setEnabled(True)
        self.share.setEnabled(True)
        self.boost.setEnabled(self._selection == "doubao")
        self.brake.setEnabled(False)
        self.small.setText(_STOP_HINT)
        self.collapse()
        self.state = "stopped"
        self.hold_until = time.perf_counter() + 2
        self.set_status("Galf Desk", "已停止共享和操作")

    def closeEvent(self, event):
        if self.quitting:
            event.accept()
            return
        event.ignore()
        self.quitting = True
        self.stop()
        self.voice.close()
        self.loop.stop()
        self.tracker.stop()
        if self.dialog is not None:
            self.dialog.reject()
        self.ghost.close()
        self.hide()
        self.launch(self.shutdown())

    def disarm(self):
        self.stop()

    async def shutdown(self):
        await asyncio.gather(
            *(job for job in list(self.jobs) if job is not asyncio.current_task()),
            return_exceptions=True,
        )
        await ark_transport.close()
        if self.owner is not None:
            self.owner.close()
        else:
            QApplication.instance().quit()
