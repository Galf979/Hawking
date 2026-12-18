"""Hardware smoke check and repeatable, no-speaker two-utterance acceptance."""

import argparse
import asyncio
import json
import platform
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import qasync
import sounddevice as sd
from PySide6.QtWidgets import QApplication

from galfdesk.bench import run_case
from galfdesk.config import MODEL, load_key, problem
from galfdesk.contract import CORRECT, RENAME
from galfdesk.panel import Panel
from galfdesk.runtime import describe
from galfdesk.seed import check_service
from galfdesk.speech import detect, synthesize


def microphone():
    with sd.RawInputStream(samplerate=16000, channels=1, dtype="int16", blocksize=320) as stream:
        packets = [stream.read(320) for _ in range(45)]
    return {
        "bytes": sum(len(d) for d, _ in packets),
        "overflows": sum(o for _, o in packets),
        "signal": any(np.frombuffer(p, "<i2").any() for p, _ in packets),
    }


async def exercise(args, report):
    window = Panel()
    window.setWindowTitle("Galf Desk   ·   合成语音验收" if args.acceptance else "Galf Desk   ·   自检")
    window.show()
    try:
        if args.acceptance:
            window.mode(args.live)
            window.trial.setEnabled(False)
            window.local_tab.setEnabled(False)
            window.live_tab.setEnabled(False)
            window.views.setEnabled(False)
            window.settings.setEnabled(False)
            window.entry("正在自动验收，音频来自本机普通话合成")
        await asyncio.sleep(0.16)
        shot = await window.screen.get(0)
        report["screen"] = {
            "width": shot.width,
            "height": shot.height,
            "bytes": len(shot.jpeg),
            "source": shot.source,
            "mss_ok": bool(window.screen.grabs),
        }
        if args.mic:
            report["microphone"] = await asyncio.to_thread(microphone)
            if report["microphone"]["bytes"] != 28800 or report["microphone"]["overflows"]:
                raise RuntimeError("麦克风检查未通过")
        if args.live:
            key = load_key()
            if problem(key):
                report["error"] = problem(key)
                return
            await check_service(key)
            report["handshake"] = "session.created / session.closed"
            print("豆包实时会话创建与关闭已确认", flush=True)
        if args.acceptance:
            samples = [synthesize(t) for t in (RENAME, CORRECT)]
            speech = [detect(p) for p in samples]
            report["speech_segments"] = [x.count("start") for x in speech]
            if not all(s.count("start") == s.count("end") == 1 for s in speech):
                raise RuntimeError("语音分段不符合预期")
            window.start_preview()
            for i in range(args.repeat):
                for correction in [False, True]:
                    window.log.clear()
                    case = "interrupt" if correction else "rename"
                    title = "保存前改口" if correction else "改名后核验"
                    window.entry(f"第 {i + 1} 轮   ·   {title}   ·   合成语音")
                    window.caption.setText("输入来自 Windows 普通话合成语音")
                    window.latency.setText("合成语音测试   ·   麦克风关闭")
                    result = await run_case(window.runtime, args.live, correction, samples)
                    result.update(case=case, run=i + 1)
                    report["cases"].append(result)
                    print(json.dumps(result, ensure_ascii=False), flush=True)
                    if args.capture_dir:
                        args.capture_dir.mkdir(parents=True, exist_ok=True)
                        window.latency.setText("合成语音验收   ·   麦克风关闭")
                        await asyncio.sleep(0.1)
                        path = args.capture_dir / f"{case}-{i + 1}.png"
                        if not window.grab().save(str(path)):
                            raise RuntimeError("无法保存验收画面")
                    if not result["ok"]:
                        return
        report["ok"] = True
    finally:
        report["samples"] = window.screen.samples
        report["mss_grabs"] = window.screen.grabs
        report["changed_frames"] = window.screen.changes
        window.filter_app.removeEventFilter(window)
        window.stop_preview()
        await asyncio.gather(*list(window.tasks), return_exceptions=True)
        await window.runtime.shutdown()
        window.screen.close()
        window.hide()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mic", action="store_true", help="检查本机麦克风，不保存或上行录音")
    parser.add_argument("--live", action="store_true", help="使用火山引擎真实接口，可能计费")
    parser.add_argument("--acceptance", action="store_true", help="合成两句普通话并运行两个验收场景")
    parser.add_argument("--repeat", type=int, choices=range(1, 6), default=1)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--capture-dir", type=Path, help="仅保存测试面板的结果画面")
    args = parser.parse_args()
    report = {
        "at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "platform": (
            "Windows 11 build " + str(sys.getwindowsversion().build)
            if sys.platform == "win32" and sys.getwindowsversion().build >= 22000
            else platform.platform()
        ),
        "python": platform.python_version(),
        "provider": "Doubao Seed Realtime" if args.live else "local simulation",
        "model": MODEL if args.live else None,
        "cases": [],
        "ok": False,
    }
    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    loop = qasync.QEventLoop(app)
    asyncio.set_event_loop(loop)
    try:
        with loop:
            loop.run_until_complete(exercise(args, report))
    except asyncio.CancelledError:
        report["error"] = "验收已取消"
    except Exception as exc:
        report["error"] = str(exc) if type(exc) is RuntimeError else describe(exc)
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    if args.report:
        args.report.write_text(payload + "\n", encoding="utf-8")
    if not args.acceptance or not report["ok"]:
        print(payload)
    print("PASS" if report["ok"] else "FAIL")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
