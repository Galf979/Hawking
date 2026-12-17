"""Opt-in integration test. Only two subprocess HWND/PID pairs can receive events."""

import argparse
import asyncio
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import qasync
import win32api
import win32gui
from PySide6.QtWidgets import QApplication

from galfdesk.bench import feed_voice
from galfdesk.config import load_key, problem
from galfdesk.runtime import Call, describe
from galfdesk.seed import Seed
from galfdesk.speech import keyboard_cue, synthesize
from galfdesk.virtual import VirtualRuntime

COMMAND = "请从来源卡画面读出项目名称，保留原文、空格和数字。切换到接收单，将项目名称输入编辑框并点击一次确认按钮。核对已确认后结束。"


class Fixture:
    def __init__(self, role, alternate=False):
        self.messages = queue.Queue()
        self.proc = subprocess.Popen(
            [
                sys.executable,
                str(Path(__file__).with_name("desktop_fixtures.py")),
                role,
                *(["--alternate"] if alternate else []),
            ],
            stdout=subprocess.PIPE,
            stdin=subprocess.PIPE,
            encoding="utf8",
            env={**os.environ, "PYTHONUTF8": "1"},
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        for line in self.proc.stdout:
            self.messages.put(json.loads(line))

    def receive(self, kind):
        if kind == "state":
            self.send(kind)
        while True:
            row = self.messages.get(timeout=8)
            if row["event"] == kind:
                return row

    def send(self, cmd):
        self.proc.stdin.write(cmd + "\n")
        self.proc.stdin.flush()

    def close(self):
        if self.proc.poll() is None:
            try:
                self.send("close")
                self.proc.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                self.proc.terminate()
                self.proc.wait(timeout=3)
        self.proc.stdin.close()
        self.proc.stdout.close()


class LocalPlan:
    """Deterministic smoke test, not an AI inference. Real UIA, mouse, and keyboard."""

    def __init__(self, value):
        self.value = value

    async def run(self, turn, stream):
        turn.end_input = time.perf_counter()

        async def apply(name, **args):
            step = Call(f"check_{len(turn.seen)}", name, json.dumps(args, ensure_ascii=False))
            res = await turn.apply([step])
            if not res["ok"]:
                raise AssertionError(res["feedback"])

        dest = next(k for k, w in turn.windows.items() if "接收单" in w["title"])
        await apply("focus_window", window=dest)
        field = next(k for k, w in turn.elements.items() if w["role"] == "edit")
        await apply("click_control", id=field)
        await apply("write_text", text="预填")
        await apply("press", keys="ctrl+a")
        await apply("write_text", text=self.value)
        confirm = next(k for k, w in turn.elements.items() if w["name"] == "确认")
        await apply("click_control", id=confirm)
        await apply("finish", summary="已完成本机输入链路")


async def exercise(args, report):
    fixtures = []
    runtime = None
    anchor = win32api.GetCursorPos()
    active = win32gui.GetForegroundWindow()
    interrupted = False

    def notice(kind, info):
        nonlocal interrupted
        if kind == "stopped":
            interrupted = True
        print(kind, info, flush=True)

    def escape():
        nonlocal interrupted
        interrupted = True
        runtime.disarm()

    try:
        rows = []
        for role in ("source", "target"):
            f = Fixture(role, alternate=args.voice)
            fixtures.append(f)
            row = await asyncio.to_thread(f.receive, "ready")
            rows.append(row)
        # Windows venv launchers may create a separate interpreter process.
        allowed = {row["hwnd"]: row["pid"] for row in rows}
        runtime = VirtualRuntime(notice, None, escape, allowed=allowed, autonomous=True)
        await asyncio.sleep(0.22)
        for row in rows:
            h = row["hwnd"]
            if not runtime.screen.permitted(h):
                raise AssertionError("测试窗口目标变化")
        runtime.arm()
        await runtime.prime()
        initial = await runtime.screen.get(0)
        if args.preview:
            args.preview.write_bytes(initial.jpeg)
        if args.capture_only:
            report["ok"] = True
            return
        if args.live:
            key = load_key()
            if problem(key):
                raise AssertionError(problem(key))
            provider = Seed(key)
        else:
            provider = LocalPlan(rows[0]["text"])
        t0 = time.perf_counter()
        if args.voice:
            prompt = "把来源卡的项目名称原样填到接收单，然后点击确认。"
            task = await feed_voice(runtime, synthesize(prompt), provider, {})
        else:
            prompt = COMMAND
            task = runtime.start(keyboard_cue(), provider, text=COMMAND)
        report["prompt"] = prompt
        report["input"] = "Windows SAPI" if args.voice else "keyboard"
        turn = runtime.turn
        await task
        final = await asyncio.to_thread(fixtures[1].receive, "state")
        report.update(
            source=rows[0]["text"],
            read_back=final["text"],
            confirmed=final["result"],
            submits=final["submits"],
            tools=turn.trail,
            error=runtime.error,
            elapsed_ms=round((time.perf_counter() - t0) * 1000),
            desktop_frames=runtime.screen.serial,
        )
        if args.live:
            report["transport"] = vars(provider.stats)
        report["ok"] = bool(
            runtime.last
            and runtime.last["mode"] == "desktop"
            and final["text"] == rows[0]["text"]
            and final["result"] == "已确认 " + rows[0]["text"]
            and final["submits"] == 1
        )
        if args.preview:
            args.preview.write_bytes((await runtime.screen.get(0)).jpeg)
    finally:
        if runtime:
            await runtime.shutdown()
        report["foreground_unchanged"] = win32gui.GetForegroundWindow() == active
        report["cursor_unchanged"] = win32api.GetCursorPos() == anchor
        report["interrupted"] = interrupted
        for f in fixtures:
            await asyncio.to_thread(f.close)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--local", action="store_true")
    modes.add_argument("--live", action="store_true")
    modes.add_argument("--capture-only", action="store_true")
    parser.add_argument("--voice", action="store_true")
    parser.add_argument("--preview", type=Path)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    if args.voice and not args.live:
        parser.error("--voice requires --live")
    report = {
        "ok": False,
        "service": "Doubao Seed Realtime" if args.live else "local",
        "scope": "two test processes only",
    }
    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    loop = qasync.QEventLoop(app)
    asyncio.set_event_loop(loop)
    try:
        with loop:
            loop.run_until_complete(exercise(args, report))
    except asyncio.CancelledError:
        report["error"] = "已取消"
    except Exception as exc:
        report["error"] = str(exc) if isinstance(exc, (AssertionError, ValueError)) else describe(exc)
    raw = json.dumps(report, ensure_ascii=False, indent=2)
    print(raw)
    if args.report:
        args.report.write_text(raw + "\n", encoding="utf8")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
