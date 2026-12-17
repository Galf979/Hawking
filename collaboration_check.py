"""Live opt-in test. Inject Windows SAPI packets at the input driver, never record the room."""

import argparse
import asyncio
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import qasync
from PySide6.QtCore import Qt
from PySide6.QtGui import QInputMethodEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from galfdesk.config import load_key, problem
from galfdesk.contract import ORIGINAL
from galfdesk.media import BLOCK, CHUNK
from galfdesk.panel import Panel
from galfdesk.runtime import describe
from galfdesk.seed import precise_sleep
from galfdesk.speech import synthesize


class TestSource:
    """Use a deterministic audio input and the production detector, callback and transport."""

    def __init__(self):
        self.queue = asyncio.Queue()
        self.task = None

    def stream(self, **params):
        self.callback = params["callback"]
        return self

    def start(self):
        self.task = asyncio.create_task(self.play())

    def abort(self):
        if self.task:
            self.task.cancel()

    def close(self):
        self.abort()

    async def play(self):
        deadline = time.perf_counter()
        while True:
            data = bytes(CHUNK) if self.queue.empty() else self.queue.get_nowait()
            self.callback(data, BLOCK, None, None)
            deadline = max(time.perf_counter() + 0.012, deadline + 0.020)
            await precise_sleep(deadline - time.perf_counter())

    def say(self, pcm):
        for i in range(0, len(pcm), CHUNK):
            self.queue.put_nowait(pcm[i : i + CHUNK])


def commit(field, text):
    field.setFocus()
    event = QInputMethodEvent()
    event.setCommitString(text)
    QApplication.sendEvent(field, event)


def submit(ui, text):
    commit(ui.editor, text)
    QTest.keyClick(ui.editor, Qt.Key.Key_Return)
    return ui.runtime.task


async def spin_until(predicate, limit=20):
    async with asyncio.timeout(limit):
        while not predicate():  # noqa: ASYNC110 - inspect Qt state
            await asyncio.sleep(0.01)


def check(condition, detail):
    if not condition:
        raise AssertionError(detail)


async def exercise(report, capture):
    ui = Panel()
    ui.setWindowTitle("Galf Desk  ·  协作验收  ·  合成语音输入")
    ui.mode(True)
    ui.show()
    source = TestSource()
    r = ui.runtime
    area = ui.area
    try:
        key = load_key()
        check(not problem(key), problem(key))
        audio = synthesize("请把我在模块三刚刚输入的标题原样保存，不要改动我的文字。")
        with patch("galfdesk.media.sd.RawInputStream", source.stream):
            ui.toggle_mic()
            await spin_until(lambda: source.task is not None or ui.mic_task.done())
            check(ui.listening, "语音连接失败")
            ui.entry("协作验收使用合成音频，没有录制房间声音")
            await submit(ui, "打开论文计划，只选中模块三。")
            check(
                area.selected == "module_3" and r.last and r.last["mode"] == "select",
                r.error or "未选中模块三",
            )
            report["keyboard_select"] = dict(r.last)
            check(ui.editor.hasFocus(), "键盘指令框失焦")
            old = submit(ui, "请将当前模块的标题改成临时测试版本。")
            before = r.turn
            await spin_until(lambda: before.pending or old.done())
            check(before.pending, r.error or "没有待提交动作")
            stamp = time.perf_counter()
            QTest.mouseClick(area.title, Qt.MouseButton.LeftButton)
            report["takeover_ms"] = round(1000 * (time.perf_counter() - stamp), 2)
            check(not r.busy and ui.listening, "手动接管时语音通道意外断开")
            QTest.keyClick(area.title, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
            commit(area.title, "手动草稿 A/B-42")
            await asyncio.sleep(1.1)
            check(area.writes == 0 and area.titles["module_3"] == ORIGINAL, "旧动作未失效")
            report["after_takeover"] = {
                "saved": area.titles["module_3"],
                "draft": area.title.text(),
                "writes": area.writes,
                "listening": ui.listening,
            }
            source.say(audio)
            await spin_until(lambda: r.busy and r.turn is not before)
            spoken = r.turn
            await asyncio.sleep(0.45)
            check(spoken.stream.recording, "音频流已提前结束")
            QTest.keyClicks(area.title, "-R2")
            check(r.turn is spoken and ui.listening, "边说边输入导致本轮被丢弃")
            await r.task
            expected = "手动草稿 A/B-42-R2"
            report["voice_save"] = {
                "actions": spoken.trail,
                "read_back": area.titles["module_3"],
                "writes": area.writes,
                "listening": ui.listening,
                "verified": bool(r.last),
            }
            check(
                r.last and area.titles["module_3"] == expected and area.writes == 1 and ui.listening,
                r.error or "最终标题与手写草稿不一致",
            )
            await asyncio.gather(*list(r.tasks), return_exceptions=True)
            ui.latency.setText("验收输入来自合成语音   ·   未启用硬件麦克风")
            ui.mic_badge.setText("测试音频")
            ui.entry("已核对人工追加内容，旧任务未保存")
            await asyncio.sleep(0.13)
            if capture:
                check(ui.grab().save(str(capture)), "验收窗口截图写入失败")
            ui.brake.click()
            await asyncio.gather(ui.mic_task, return_exceptions=True)
            check(not ui.listening and not r.busy, "停止后仍在监听或操作")
            report["ok"] = True
    finally:
        ui.filter_app.removeEventFilter(ui)
        ui.emergency()
        await asyncio.gather(*list(ui.tasks), return_exceptions=True)
        await r.shutdown()
        ui.screen.close()
        ui.hide()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--live", required=True, action="store_true", help="调用真实豆包语音接口，可能计费"
    )
    parser.add_argument("--report", type=Path)
    parser.add_argument("--capture", type=Path)
    args = parser.parse_args()
    report = {
        "at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "service": "Doubao Seed Realtime",
        "input": "Qt keyboard + Windows SAPI",
        "ok": False,
    }
    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    loop = qasync.QEventLoop(app)
    asyncio.set_event_loop(loop)
    try:
        with loop:
            loop.run_until_complete(exercise(report, args.capture))
    except (asyncio.CancelledError, Exception) as exc:
        report["error"] = str(exc) if isinstance(exc, AssertionError) else describe(exc)
    raw = json.dumps(report, ensure_ascii=False, indent=2)
    print(raw)
    if args.report:
        args.report.write_text(raw + "\n", encoding="utf8")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
