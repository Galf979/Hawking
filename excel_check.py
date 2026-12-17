"""Use the production voice channel on a new, isolated Excel document."""

import argparse
import asyncio
import json
import sys
import time
import zipfile
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree

import qasync
import win32gui
from PySide6.QtWidgets import QApplication

from galfdesk.config import load_key
from galfdesk.island import Island
from galfdesk.live import Duplex, NoiseGate
from galfdesk.media import CHUNK
from galfdesk.panel import Panel
from galfdesk.speech import synthesize
from galfdesk.virtual import VirtualRuntime

PHRASE = "帮我在 Excel 里面画一棵圣诞树。"


async def pcm_source(pcm):
    gate = NoiseGate()
    at = -20 * CHUNK
    while True:
        data = pcm[at : at + CHUNK] if 0 <= at < len(pcm) else bytes(CHUNK)
        yield gate.filter(data)[0]
        at += CHUNK


async def execute(args, report):
    panel = Panel()
    bar = Island(panel)
    panel.deskbar = bar
    bar.read_aloud.setChecked(False)
    if not args.hidden:
        bar.present()
    bar.share.setChecked(False)
    trace = []
    stamp = time.perf_counter()

    def event(kind, text):
        if kind in {"speech", "partial", "caption", "progress", "error", "done", "clarify", "notice"}:
            trace.append([round(time.perf_counter() - stamp, 3), kind, text])
            print(kind, text, flush=True)
        bar.on_notice(kind, text)

    rt = VirtualRuntime(event, None, bar.stop, allowed={}, share=False, pointer=bar.aim)
    rt.arm()
    rt.art_test = True
    rt.art_visible = not args.hidden
    rt.art_preview = args.pdf
    rt.art_dir = args.output
    rt.enhance = True
    rt.screen.get = no_capture
    bar.engine = rt
    bar.brake.setEnabled(True)
    link = None
    connection = None
    try:
        if args.voice:
            audio = synthesize(PHRASE)
            link = Duplex(rt, load_key(), event, bar.meter)
            bar.channel = link
            connection = asyncio.create_task(link.run(pcm_source(audio)))
            await asyncio.wait_for(link.ready.wait(), 15)
            async with asyncio.timeout(18):
                saved = False
                while not rt.task:
                    if connection.done():
                        await connection
                        break
                    if (
                        not saved
                        and bar.state == "partial"
                        and len(bar.draft) > 5
                        and bar.height() > 100
                    ):
                        bar.grab().save(str(args.output / "transcription.png"))
                        saved = True
                    await asyncio.sleep(0.025)
        else:
            rt.start(None, text=PHRASE)
        if not rt.task:
            raise RuntimeError("未收到动作")
        await asyncio.wait_for(asyncio.shield(rt.task), 62)
        item = rt.last_artifact
        if not item:
            raise RuntimeError(rt.error or "Excel 没有返回已保存的工作簿")
        path = Path(item["path"])
        with zipfile.ZipFile(path) as f:
            count = pics = cells = 0
            if "xl/drawings/drawing1.xml" in f.namelist():
                root = ElementTree.fromstring(f.read("xl/drawings/drawing1.xml"))
                count = len(root.findall(".//{*}sp"))
                pics = len(root.findall(".//{*}pic"))
            if item.get("mode") == "cells":
                sheet = ElementTree.fromstring(f.read("xl/worksheets/sheet1.xml"))
                cells = len(sheet.findall(".//{*}c"))
        report.update(
            workbook=path.name,
            elapsed_ms=item["ms"],
            excel_count=item["shape_count"],
            saved_shapes=count,
            saved_cells=cells,
            visible=bool(win32gui.IsWindowVisible(item["hwnd"])),
            pictures=pics,
            trace=trace,
            frames_shared=link.images if link else 0,
            voice=bool(args.voice),
        )
        report["ok"] = bool(
            item.get("verified")
            and (count > 0 or (cells > 0 and cells == item.get("cell_count") and not count))
            and count == item["shape_count"]
            and not pics
            and (args.hidden or report["visible"])
        )
        await asyncio.sleep(0.42)
        if not args.hidden:
            bar.grab().save(str(args.output / "completed.png"))
    finally:
        report["trace"] = trace
        if connection:
            connection.cancel()
            await asyncio.gather(connection, return_exceptions=True)
        bar.stop()
        bar.voice.close()
        bar.loop.stop()
        bar.tracker.stop()
        bar.hide()
        await asyncio.gather(*list(bar.jobs), return_exceptions=True)
        panel.filter_app.removeEventFilter(panel)
        panel.screen.close()


async def no_capture(*_):
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--voice", action="store_true", help="Use real billed Seed voice API and local synthetic audio"
    )
    parser.add_argument("--pdf", action="store_true")
    parser.add_argument("--hidden", action="store_true")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    loop = qasync.QEventLoop(app)
    asyncio.set_event_loop(loop)
    report = {"ok": False, "phrase": PHRASE}
    try:
        with loop, patch("galfdesk.native._send", side_effect=AssertionError("禁止物理输入")) as inputs:
            loop.run_until_complete(execute(args, report))
            report["system_input_calls"] = inputs.call_count
    finally:
        (args.output / "excel-check.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8"
        )
    print("PASS" if report["ok"] else "FAIL")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
