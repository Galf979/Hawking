"""Qt panel with a scoped pointer, user priority, and a passive launch state."""

import asyncio
import time
from datetime import datetime
from html import escape
from pathlib import Path

from PySide6.QtCore import QEvent, QPointF, Qt, QTimer
from PySide6.QtGui import QColor, QIcon, QKeySequence, QPainter, QPen, QPixmap, QPolygonF, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QProgressBar,
    QStackedWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .config import load_key, problem
from .contract import CORRECT, RENAME, contains_key
from .credentials import KeyDialog
from .demo import start_demo
from .media import Screen, listen
from .runtime import Runtime, describe
from .sandbox import Sandbox, button, label, row, stack
from .seed import Seed, Standby, check_service
from .speech import keyboard_cue


def icon():
    pix = QPixmap(76, 76)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setBrush(QColor("#7ce2c9"))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(0, 0, 76, 76, 19, 19)
    p.setPen(QPen(QColor("#123741"), 6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    for x, h in zip((16, 27, 38, 49, 60), (11, 26, 44, 26, 11), strict=True):
        p.drawLine(x, 38 - h // 2, x, 38 + h // 2)
    p.end()
    return pix


class Pointer(QWidget):
    """This overlay is a sibling of the sandbox, excluded from captured frames."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFixedSize(45, 45)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.hide)
        self.hide()

    def indicate(self, point):
        self.move(point.x() - 14, point.y() - 14)
        self.raise_()
        self.show()
        self.timer.start(480)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(QColor("#2bac90"), 1.5))
        p.setBrush(QColor(25, 170, 136, 60))
        p.drawEllipse(2, 2, 24, 24)
        p.setPen(QPen(QColor("#ffffff"), 1.8))
        p.setBrush(QColor("#06705d"))
        p.drawPolygon(QPolygonF([QPointF(x, y) for x, y in [(14, 14), (35, 24), (26, 27), (23, 36)]]))
        p.end()


class Takeover:
    """Measure displacement over a short gesture, so stationary jitter does not accumulate."""

    def __init__(self):
        self.anchor = None
        self.last = 0

    def moved(self, x, y, now):
        if self.anchor is None or now - self.last > 0.25:
            self.anchor = (x, y)
        self.last = now
        return (x - self.anchor[0]) ** 2 + (y - self.anchor[1]) ** 2 >= 36**2


class Panel(QWidget):
    def __init__(self):
        super().__init__()
        self.setObjectName("root")
        self.setWindowTitle("Galf Desk   ·   语音与键盘协作")
        self.setStyleSheet((Path(__file__).with_name("style.qss")).read_text(encoding="utf-8"))
        self.resize(1120, 765)
        self.setMinimumSize(985, 655)
        self.setWindowIcon(QIcon(icon()))
        self.mic_task = self.test_task = self.auto_task = self.preview_task = None
        self.dialog = None
        self.deskbar = None
        self.exiting = False
        self.gesture = Takeover()
        self.online = False
        self.listening = False
        self.voice_provider = None
        self.tasks = set()
        self.area = Sandbox()
        self.screen = Screen(self.area)
        self.runtime = Runtime(self.area, self.screen, self.on_event)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        bar = QFrame()
        bar.setObjectName("header")
        top = QHBoxLayout(bar)
        top.setContentsMargins(26, 17, 26, 17)
        top.setSpacing(14)
        logo = label("")
        logo.setPixmap(
            icon().scaled(
                37, 37, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
            )
        )
        self.settings = button("语音设置", self.configure, "nav")
        self.brake = button("停止    Esc", self.emergency, "stop")
        stack(
            top,
            logo,
            label("Galf Desk", "brand"),
            label("   /   豆包 Seed Realtime", "engine"),
            1,
            button("桌面控制", self.desktop_mode, "nav"),
            self.settings,
            self.brake,
        )
        root.addWidget(bar)
        body = QHBoxLayout()
        body.setContentsMargins(24, 20, 24, 10)
        body.setSpacing(18)
        left = QVBoxLayout()
        left.setSpacing(13)
        reset = button("重置副本", self.reset, "link")
        left.addLayout(row(label("独立测试窗口", "h3"), label("仅在内存中编辑", "tag"), 1, reset))
        left.addWidget(self.area, 1)
        body.addLayout(left, 6)
        right = QVBoxLayout()
        right.setSpacing(14)
        control = QFrame()
        control.setObjectName("card")
        box = QVBoxLayout(control)
        box.setContentsMargins(20, 18, 20, 19)
        box.setSpacing(13)
        self.local_tab = button("本地演示", lambda: self.mode(False), "tab")
        self.live_tab = button("实时协作", lambda: self.mode(True), "tab")
        self.tabs = QButtonGroup(self)
        for tab in [self.local_tab, self.live_tab]:
            tab.setCheckable(True)
            self.tabs.addButton(tab)
        self.local_tab.setChecked(True)
        box.addLayout(row(self.local_tab, self.live_tab, gap=6))
        self.views = QStackedWidget()
        self.views.setMinimumHeight(174)
        demo = QWidget()
        layout = QVBoxLayout(demo)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        self.command = label(RENAME, "voice", True)
        self.run = button("演示改名", self.demo, "primary")
        self.change = button("演示中途改口", self.change_demo)
        stack(
            layout,
            label("示例指令   /   本机模拟，不调用模型", "meta"),
            self.command,
            1,
            row(self.run, self.change),
        )
        self.views.addWidget(demo)
        live = QWidget()
        live_box = QVBoxLayout(live)
        live_box.setContentsMargins(0, 0, 0, 0)
        live_box.setSpacing(10)
        self.meter = QProgressBar()
        self.meter.setTextVisible(False)
        self.meter.setRange(0, 3500)
        self.meter.setValue(0)
        self.headset = QCheckBox("播放语音回复（建议使用耳机）")
        self.mic = button("开启语音", self.toggle_mic, "primary")
        self.ping = button("验证连接", self.verify)
        self.ping.setToolTip("只验证会话创建，不上传音视频")
        self.trial = button("语音验收", self.acceptance)
        self.trial.setToolTip("用两句合成普通话做改名和改口测试，将调用真实模型")
        self.editor = QLineEdit()
        self.editor.setAccessibleName("给助手的文字指令")
        self.editor.setPlaceholderText("输入指令，回车发送    Ctrl+L")
        self.editor.setClearButtonEnabled(True)
        self.editor.setToolTip("按 Ctrl+L 聚焦。输入时暂停旧动作，回车发送，无需打开麦克风。")
        self.submit = button("发送", self.send_text, "primary")
        self.submit.setEnabled(False)
        self.editor.textChanged.connect(lambda value: self.submit.setEnabled(bool(value.strip())))
        self.editor.textEdited.connect(lambda _: self.take_control(command=True))
        self.editor.returnPressed.connect(self.send_text)
        self.command_key = QShortcut(QKeySequence("Ctrl+L"), self)
        self.command_key.activated.connect(self.focus_command)
        self.mic_badge = label("麦克风关闭", "meta")
        stack(
            live_box,
            row(self.editor, self.submit, gap=7),
            label("指令、发言和测试区画面会发给豆包，可能计费。", "meta", True),
            row(self.headset, 1, self.mic_badge),
            self.meter,
            row(self.mic, self.ping, self.trial, gap=7),
        )
        self.views.addWidget(live)
        box.addWidget(self.views)
        right.addWidget(control)
        info = QFrame()
        info.setObjectName("card")
        feed = QVBoxLayout(info)
        feed.setContentsMargins(20, 16, 20, 15)
        feed.setSpacing(11)
        self.status = label("就绪", "status")
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.log.document().setMaximumBlockCount(140)
        self.log.setMinimumHeight(113)
        self.caption = label("在左侧点击或移动鼠标可随时接管。", "meta", True)
        self.caption.setMaximumHeight(72)
        rule = QFrame()
        rule.setObjectName("rule")
        rule.setFixedHeight(1)
        stack(feed, row(label("操作记录", "h3"), 1, self.status), rule)
        feed.addWidget(self.log, 1)
        feed.addWidget(self.caption)
        right.addWidget(info, 1)
        body.addLayout(right, 4)
        root.addLayout(body, 1)
        bottom = QHBoxLayout()
        bottom.setContentsMargins(27, 4, 27, 15)
        self.capture = label("窗口采集待机", "meta")
        self.latency = label("麦克风已关闭", "meta")
        stack(bottom, self.capture, 1, self.latency)
        root.addLayout(bottom)
        self.cursor_mark = Pointer(self)
        self.area.show_click = lambda pt: self.cursor_mark.indicate(self.area.mapTo(self, pt))
        self.shortcut = QShortcut(QKeySequence("Esc"), self)
        self.shortcut.activated.connect(self.emergency)
        self.filter_app = QApplication.instance()
        self.filter_app.installEventFilter(self)
        for widget in [self.area, *self.area.findChildren(QWidget)]:
            widget.setMouseTracking(True)
        self.entry("测试副本已就绪，未连接云端")
        self.entry("选择演示，或切换到实时协作")

    def eventFilter(self, obj, event):
        if self.exiting or self.area.dispatching or not isinstance(obj, QWidget):
            return False
        t = event.type()
        command = obj is self.editor
        if not command and not (obj is self.area or self.area.isAncestorOf(obj)):
            return False
        if t == QEvent.Type.FocusOut and not command:
            self.area.composing = False
        if t == QEvent.Type.InputMethod:
            if not command:
                self.area.composing = bool(event.preeditString())
            if event.preeditString() or event.commitString():
                self.take_control(command=command)
        elif event.spontaneous() and self.runtime.busy:
            if t in (QEvent.Type.MouseButtonPress, QEvent.Type.KeyPress, QEvent.Type.Wheel):
                if not command or t == QEvent.Type.MouseButtonPress:
                    saving_preview = self.area.preview is not None and (
                        (obj is self.area.save_button and t == QEvent.Type.MouseButtonPress)
                        or (
                            t == QEvent.Type.KeyPress
                            and obj in (self.area.title, self.area.save_button)
                            and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space)
                            and (obj is self.area.save_button or event.key() != Qt.Key.Key_Space)
                        )
                    )
                    self.take_control(command=command)
                    if saving_preview:
                        self.entry("试填已撤销。请确认当前标题后再保存。")
                        return True
            elif (
                t == QEvent.Type.MouseMove
                and not command
                and self.runtime.turn
                and self.runtime.turn.end_input
            ):
                p = event.globalPosition()
                if self.gesture.moved(p.x(), p.y(), time.perf_counter()):
                    self.take_control()
        return False

    def take_control(self, *, command=False):
        turn = self.runtime.turn
        if not self.runtime.busy or not turn:
            return
        if not command and getattr(turn.stream, "recording", False):
            # This is part of a concurrent utterance. The next tool must re-check the view.
            return
        if not self.online or (self.test_task and not self.test_task.done()):
            self.emergency()
            return
        self.runtime.stop(False)
        self.cursor_mark.hide()
        self.entry("已取消旧动作，保留手写草稿")
        self.set_status("手动接管")
        if self.listening:
            self.caption.setText("仍在聆听。你可以继续打字，或说出下一步。")
        else:
            self.stop_preview()
            self.caption.setText("输入新指令并回车，助手会读取当前编辑内容。")

    def focus_command(self):
        if not self.online:
            self.mode(True)
        if self.editor.isEnabled():
            self.editor.setFocus()
            self.editor.selectAll()

    def send_text(self):
        text = self.editor.text().strip()
        if not self.online or not text or not self.editor.isEnabled():
            return
        if text.rstrip("。！! ") in ("停止", "暂停", "停", "先停一下", "取消", "取消任务"):
            self.runtime.stop(False)
            self.cursor_mark.hide()
            if not self.listening:
                self.stop_preview()
            self.editor.clear()
            self.entry("已取消当前任务，麦克风状态不变")
            self.set_status("已暂停")
            return
        if len(text) > 300 or not text.isprintable() or contains_key(text):
            self.entry("请输入不含密钥的单行指令，最多 300 字", True)
            return
        provider = self.voice_provider
        if provider is None:
            key = load_key()
            if problem(key):
                self.configure()
                return
            provider = Seed(key, audible=self.headset.isChecked())
        self.runtime.delay = 0.012
        self.runtime.grace = 0.95
        self.start_preview()
        self.runtime.start(keyboard_cue(), provider, text=text)
        self.entry("键入   /   " + text)
        self.editor.clear()
        self.editor.setFocus()

    def job(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)

        def finished(t):
            self.tasks.discard(t)
            if not t.cancelled() and (exc := t.exception()):
                self.on_event("error", describe(exc))

        task.add_done_callback(finished)
        return task

    def set_status(self, text, alert=False):
        self.status.setText(text)
        self.status.setObjectName("alert" if alert else "status")
        self.status.style().unpolish(self.status)
        self.status.style().polish(self.status)

    def entry(self, text, alert=False):
        color = "#ab412c" if alert else "#30495b"
        stamp = datetime.now().strftime("%H:%M:%S")
        self.log.append(
            f'<p style="margin:3px 0 6px 0"><span style="color:#8a9aa5">{stamp}　</span>'
            f'<span style="color:{color}">{escape(text)}</span></p>'
        )
        self.log.verticalScrollBar().setValue(self.log.verticalScrollBar().maximum())

    def on_event(self, tag, text):
        if self.exiting:
            return
        if tag == "caption":
            self.caption.setText("听到  /  " + text)
            return
        if tag == "listening":
            return
        if tag == "notice":
            self.entry(text, True)
            return
        if tag == "pending" and not self.listening:
            text = "即将保存，按 Esc 可取消"
        if tag == "verified":
            self.set_status("已核验")
            return
        if tag == "connect":
            self.gesture = Takeover()
            if self.online:
                typed = self.runtime.turn and self.runtime.turn.text
                self.caption.setText("键入  /  " + typed if typed else "正在接收新的语音指令…")
        if (
            self.online
            and tag in ("done", "error", "stopped")
            and self.caption.text().startswith("正在接收")
        ):
            self.caption.setText("本轮未返回完整字幕，请查看操作记录。")
        if tag in ("action", "retry", "pending", "error", "stopped", "done", "interrupt"):
            self.entry(text, tag in ("pending", "error", "retry", "interrupt"))
        status = {
            "connect": "连接中",
            "ready": "接收中",
            "infer": "等待决策",
            "action": "执行中",
            "retry": "重新定位",
            "pending": "等待保存",
            "done": "已核验",
            "error": "未完成",
            "stopped": "已停止",
            "interrupt": "已打断",
            "speaking": "模型响应" if self.online else "演示中",
        }
        self.set_status(status.get(tag, "执行中"), tag in ("pending", "retry", "error"))
        if tag in ("error", "done", "stopped"):
            self.run.setEnabled(True)
            self.change.setText("演示中途改口")
            self.change.setEnabled(True)
            if not self.online or (
                not self.listening and not (self.test_task and not self.test_task.done())
            ):
                self.stop_preview()
        if tag == "done" and self.online and self.runtime.turn:
            turn = self.runtime.turn
            if turn.end_input and turn.verified:
                tail = "继续聆听" if self.listening else "麦克风关闭"
                start = turn.started if turn.text else turn.end_input
                unit = "提交到核验" if turn.text else "末包到核验"
                self.latency.setText(f"{unit}   {1000 * (turn.verified - start):.0f} ms    ·    {tail}")

    def start_preview(self):
        def update(frame, count, changes):
            self.capture.setText(
                f"仅测试区   ·   {frame.width} × {frame.height}   ·   本地采样 {count} 帧   ·   变化 {changes} 帧"
            )

        if not self.preview_task or self.preview_task.done():
            self.preview_task = self.job(self.screen.monitor(update))

    def stop_preview(self):
        if self.preview_task:
            self.preview_task.cancel()
            self.preview_task = None
        self.capture.setText("窗口采集待机")

    def emergency(self):
        self.runtime.stop()
        for task in [self.auto_task, self.test_task, self.mic_task]:
            if task:
                task.cancel()
        self.stop_preview()
        self.cursor_mark.hide()
        self.listening = False
        self.voice_provider = None
        self.latency.setText("麦克风已关闭")

    def reset(self):
        self.emergency()
        self.area.reset()
        self.command.setText(RENAME)
        self.caption.setText("在左侧点击或移动鼠标可随时接管。")
        self.log.clear()
        self.entry("已恢复初始文档")
        self.set_status("就绪")

    def mode(self, online):
        if self.online == online:
            return
        self.emergency()
        self.online = online
        (self.live_tab if online else self.local_tab).setChecked(True)
        self.views.setCurrentIndex(int(online))
        self.log.clear()
        self.entry("可直接打字，也可开启语音同时操作" if online else "本地演示使用固定测试脚本")
        self.set_status("就绪")
        self.caption.setText(
            "试一试  /  打开论文计划，选中模块三" if online else "点击「演示中途改口」可验证取消保存。"
        )
        if online:
            self.editor.setFocus()

    def drafts_in_use(self):
        if self.area.user_drafts:
            self.entry("测试会重置文档。请先保存手写草稿，或点「重置副本」放弃草稿。", True)
            return True
        return False

    def demo(self, checked=False, interrupt=False):
        if self.drafts_in_use():
            return
        self.reset()
        self.start_preview()
        self.run.setEnabled(False)
        self.change.setText("现在改口")
        self.runtime.delay = 0.14
        self.runtime.grace = 1.65
        self.entry("模拟指令已收到")
        task, _ = start_demo(self.runtime)
        if interrupt:

            async def inject():
                while not task.done():
                    if self.runtime.turn and self.runtime.turn.pending:
                        await asyncio.sleep(0.38)
                        if self.runtime.task is task and not task.done():
                            self.correct()
                        return
                    await asyncio.sleep(0.025)

            self.auto_task = self.job(inject())

    def correct(self):
        self.command.setText(CORRECT)
        self.caption.setText("改口  /  " + CORRECT)
        self.change.setEnabled(False)
        start_demo(self.runtime, True)

    def change_demo(self):
        if self.runtime.busy:
            self.correct()
        else:
            self.demo(interrupt=True)

    def desktop_mode(self):
        from .island import Island

        self.emergency()
        if self.deskbar is None:
            self.deskbar = Island(self)
        self.hide()
        self.deskbar.present()

    def configure(self):
        self.emergency()
        self.dialog = KeyDialog(self)
        self.dialog.accepted.connect(lambda: self.entry("已更新本机密钥，点击验证连接以检查服务"))
        self.dialog.open()

    def verify(self):
        key = load_key()
        if problem(key):
            self.configure()
            return

        async def do_test():
            self.ping.setEnabled(False)
            self.trial.setEnabled(False)
            self.mic.setEnabled(False)
            self.set_status("验证中")
            try:
                await check_service(key)
                self.entry("豆包会话创建及关闭均已确认")
                self.set_status("连接正常")
            finally:
                self.ping.setEnabled(True)
                self.trial.setEnabled(True)
                self.mic.setEnabled(True)

        self.test_task = self.job(do_test())

    def acceptance(self):
        from .bench import run_case

        if self.drafts_in_use():
            return
        if problem(load_key()):
            self.configure()
            return

        async def test():
            self.views.setEnabled(False)
            self.runtime.delay = 0.012
            self.runtime.grace = 0.95
            self.log.clear()
            self.start_preview()
            self.latency.setText("合成语音验收   ·   麦克风关闭")
            try:
                for correction in (False, True):
                    if self.drafts_in_use():
                        return
                    self.entry("合成语音测试   ·   " + ("保存前改口" if correction else "改名后核验"))
                    result = await run_case(self.runtime, True, correction)
                    if not result["ok"]:
                        self.on_event("error", "界面最终状态未通过验收")
                        return
                self.entry("两项真实模型验收均已通过")
            finally:
                self.stop_preview()
                self.views.setEnabled(True)
                self.latency.setText("麦克风已关闭")

        self.test_task = self.job(test())

    def toggle_mic(self):
        if self.mic_task and not self.mic_task.done():
            self.mic_task.cancel()
            return
        key = load_key()
        if problem(key):
            self.configure()
            return
        self.mic_task = self.job(self.voice(key))

    async def voice(self, key):
        standby = Standby(key)
        self.mic.setText("关闭语音")
        self.headset.setEnabled(False)
        self.ping.setEnabled(False)
        self.trial.setEnabled(False)
        self.set_status("建立连接")
        try:
            await standby.ready()
            self.voice_provider = Seed(key, audible=self.headset.isChecked(), standby=standby)
            self.runtime.provider = self.voice_provider
            self.listening = True
            self.mic_badge.setText("● 正在聆听")
            self.mic_badge.setObjectName("status")
            self.mic_badge.style().polish(self.mic_badge)
            self.runtime.delay = 0.012
            self.runtime.grace = 0.95
            self.start_preview()
            self.set_status("聆听中")
            self.entry("已开启语音。可随时改口或按 Esc 停止。")
            self.latency.setText("麦克风开启   ·   16 kHz")
            await listen(self.runtime, lambda level: self.meter.setValue(min(3500, level)))
        finally:
            self.listening = False
            self.voice_provider = None
            if getattr(self.runtime.provider, "standby", None) is standby:
                self.runtime.provider = None
            if self.online and not (self.runtime.turn and self.runtime.turn.text):
                self.runtime.stop(False)
                self.stop_preview()
                self.set_status("就绪")
            self.mic_badge.setText("麦克风关闭")
            self.mic_badge.setObjectName("meta")
            self.mic_badge.style().polish(self.mic_badge)
            self.meter.setValue(0)
            self.mic.setText("开启语音")
            self.ping.setEnabled(True)
            self.trial.setEnabled(True)
            self.headset.setEnabled(True)
            self.latency.setText("麦克风已关闭")
            await standby.close()

    def closeEvent(self, event):
        if self.exiting:
            event.accept()
            return
        event.ignore()
        self.exiting = True
        self.filter_app.removeEventFilter(self)
        self.emergency()
        self.hide()
        asyncio.get_running_loop().create_task(self.shutdown())

    async def shutdown(self):
        if self.deskbar is not None:
            self.deskbar.disarm()
            await asyncio.gather(*list(self.deskbar.jobs), return_exceptions=True)
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*list(self.tasks), return_exceptions=True)
        await self.runtime.shutdown()
        self.screen.close()
        QApplication.instance().quit()
