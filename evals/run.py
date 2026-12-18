"""Run real-application scenarios through the production keyboard or voice path.

    python -m evals.run                         # every scenario, keyboard path
    python -m evals.run web_shop calc_chain     # selected scenarios
    python -m evals.run --voice notepad_list    # synthesized speech through Seed Realtime
    python -m evals.run --setup-only            # open and close the apps, no model calls

The default is the product's system-pointer mode (real cursor and keyboard). A scenario only
starts after the user has been idle for --idle seconds, and it yields the moment the user
touches the mouse or keyboard; it is retried after the next idle period. The user's existing
windows are never targets. --pointer background tests HWND-bound input instead.
Results are appended to evals/results/runs.jsonl.
"""

import argparse
import asyncio
import json
import os
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

import qasync
from PySide6.QtWidgets import QApplication

from . import desktop
from .scenarios import SCENARIOS, Context

_GHOST = None
RESULTS = Path(__file__).resolve().parent / "results"


def _short(value, limit=240):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + "…"


def _timing(turn):
    data = dict(getattr(turn, "timing", None) or {})
    keep = {}
    for key, value in data.items():
        if isinstance(value, (int, float, str, bool)) or value is None:
            keep[key] = value
        elif isinstance(value, list) and len(value) <= 64:
            keep[key] = value
    return keep


def _dump_view(view):
    """EVAL_DUMP_VIEW=path appends every observation the planner saw, one JSON line each."""
    path = os.environ.get("EVAL_DUMP_VIEW")
    if path and isinstance(view, dict):
        with open(path, "a", encoding="utf-8") as fp:
            fp.write(json.dumps(view, ensure_ascii=False, default=str) + "\n")


def install_trace(sink):
    """Record each planner decision: the feedback the model saw and the JSON it returned."""
    from galfdesk import planner

    if getattr(planner.request_json, "_traced", False):
        planner.request_json._sink = sink
        return
    original = planner.request_json

    async def traced(system, payload, jpeg, *args, **kwargs):
        started = time.perf_counter()
        await asyncio.to_thread(_dump_view, payload.get("view"))
        entry = {
            "feedback": [_short(f, 220) for f in (payload.get("feedback") or [])][-6:],
            "attempts": [_short(a, 200) for a in (payload.get("attempts") or [])][-3:],
            "image": bool(jpeg),
            "controls": len((payload.get("view") or {}).get("controls") or []),
        }
        try:
            result = await original(system, payload, jpeg, *args, **kwargs)
            entry["reply"] = _short(result, 400)
            return result
        except Exception as exc:
            entry["error"] = f"{type(exc).__name__}: {_short(str(exc), 160)}"
            raise
        finally:
            entry["ms"] = round((time.perf_counter() - started) * 1000)
            traced._sink.append(entry)

    traced._traced = True
    traced._sink = sink
    planner.request_json = traced


def install_script(path):
    """Replay fixed decisions instead of asking the model, to debug the input layer deterministically.

    The file is a JSON list of planner replies. "id": "@focused" picks the control the observation
    marks as focused. Non-decision requests (intent, conversation) still go to the real model.
    """
    from galfdesk import planner

    steps = json.loads(Path(path).read_text(encoding="utf-8"))
    original = planner.request_json

    async def scripted(system, payload, jpeg, *args, **kwargs):
        view = payload.get("view")
        if not isinstance(view, dict):
            return await original(system, payload, jpeg, *args, **kwargs)
        if not getattr(planner.request_json, "_traced", False):
            await asyncio.to_thread(_dump_view, view)
        if not steps:
            return {"name": "stop", "arguments": {"summary": "脚本已执行完"}}
        step = json.loads(json.dumps(steps.pop(0)))
        for call in [step, *step.get("actions", [])]:
            arguments = call.get("arguments") or {}
            ref = arguments.get("id")
            if isinstance(ref, str) and ref.startswith("@"):
                controls = view.get("controls") or []
                if ref == "@focused":
                    found = [c.get("id") for c in controls if c.get("focused")]
                elif ref == "@multiline":
                    found = [c.get("id") for c in controls if c.get("multiline")]
                else:  # "@role:name" picks the first control of that role with exactly that name
                    role, _, label = ref[1:].partition(":")
                    found = [
                        c.get("id")
                        for c in controls
                        if c.get("role") == role and label in (c.get("name"), c.get("label"))
                    ]
                if found:
                    arguments["id"] = found[0]
                else:
                    arguments.pop("id")
        return step

    planner.request_json = scripted


async def _pcm_source(pcm):
    """Microphone-like packets: a little silence, the speech, then silence for as long as asked."""
    from galfdesk.live import NoiseGate
    from galfdesk.media import CHUNK

    gate = NoiseGate()
    at = -20 * CHUNK
    while True:
        data = pcm[at : at + CHUNK] if 0 <= at < len(pcm) else bytes(CHUNK)
        yield gate.filter(data)[0]
        at += CHUNK


async def run_one(scenario, args):
    from galfdesk.diagnostics import Recorder
    from galfdesk.island import _KeyboardFallback
    from galfdesk.task_memory import TaskMemory
    from galfdesk.virtual import VirtualRuntime

    ctx = Context(scenario.name, RESULTS / "work" / scenario.name)
    guard = desktop.Guard()
    notes = []
    decisions = []
    if args.trace:
        install_trace(decisions)
    runtime = None
    connection = None  # the voice channel, when one is open
    started = time.perf_counter()
    record = {
        "at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "scenario": scenario.name,
        "category": scenario.category,
        "mode": "voice" if args.voice else "utterance" if args.voice_utterance else "keyboard",
        "pointer": args.pointer,
        "profile": args.profile,
        "command": scenario.command,
    }
    try:
        primary = await asyncio.to_thread(scenario.setup, ctx)
        for pid in ctx.pids:
            guard.adopt(pid)
        record["setup_s"] = round(time.perf_counter() - started, 1)
        if args.setup_only:
            await asyncio.sleep(1.0)
            record["ok"] = None
            return record

        t0 = time.perf_counter()

        def notice(kind, info):
            if kind != "heartbeat" and len(notes) < 120:
                notes.append([round(time.perf_counter() - t0, 2), kind, _short(str(info), 160)])

        pointer = None
        if getattr(args, "ghost", False):
            # The product's visible AI cursor, flying to every point the agent acts on: checks
            # that it never disturbs the pixel checks before a click (it is excluded from capture).
            global _GHOST
            if _GHOST is None:
                from galfdesk.ghost import Ghost

                _GHOST = Ghost()
            system = args.pointer == "system"

            def pointer(x, y, action, hwnd):
                delay = _GHOST.aim(x, y, action, hwnd)
                return 0.0 if system else delay

        runtime = VirtualRuntime(
            notice,
            None,
            lambda: None,
            excluded=(),
            share=False,
            system_pointer=args.pointer == "system",
            autonomous=True,
            model_led=True,
            pointer=pointer,
        )
        manual = runtime._manual

        def user_input(kind):
            # Runs on the low-level hook thread. Injected input never reaches here.
            if kind in ("mouse", "key") and not record.get("yielded"):
                record["yielded"] = kind
                runtime.loop.call_soon_threadsafe(runtime.stop)
            manual(kind)

        runtime._manual = user_input  # arm() hands this to the input monitor
        guard.attach(runtime.screen.excluded)
        runtime.enhance = True
        runtime.planner_profile = args.profile
        runtime.qwen_only = False
        runtime.memory = TaskMemory()
        runtime.recorder = Recorder(RESULTS / "telemetry")
        runtime.last_foreign = primary
        runtime.reply_voice = None
        runtime.arm()
        t0 = time.perf_counter()
        evidence = {}
        # One instruction, spoken without a sentence-final pause in the middle: a pause longer
        # than the speech gate's end threshold would end the utterance there.
        spoken = scenario.command.rstrip("。").replace("。", "，") + "。"
        if args.voice:
            # The product's always-on voice channel (the island's Duplex), fed with speech.
            from galfdesk.config import load_key
            from galfdesk.live import Duplex
            from galfdesk.speech import synthesize

            link = Duplex(runtime, load_key(), notice)
            connection = asyncio.create_task(link.run(_pcm_source(synthesize(spoken))))
            try:
                await asyncio.wait_for(link.ready.wait(), 15)
            except TimeoutError:
                record["infra"] = "语音服务连接未就绪"  # the service, not the agent: rerun
                record["ok"] = None
                return record
            t0 = time.perf_counter()
            async with asyncio.timeout(45):
                while not runtime.task:
                    if connection.done():
                        await connection
                        raise RuntimeError("语音会话结束时没有开始任务")
                    await asyncio.sleep(0.025)
            task = runtime.task
        elif args.voice_utterance:
            # One-shot Seed session per utterance (the keyboard fallback's speech path).
            from galfdesk.bench import feed_voice
            from galfdesk.config import load_key
            from galfdesk.seed import Seed
            from galfdesk.speech import synthesize

            task = await feed_voice(runtime, synthesize(spoken), Seed(load_key()), evidence)
        else:
            task = runtime.start(None, _KeyboardFallback(), text=scenario.command)
        turn = runtime.turn
        try:
            await asyncio.wait_for(asyncio.shield(task), scenario.budget)
        except TimeoutError:
            record["harness_timeout"] = True
            runtime.stop()
            await asyncio.gather(task, return_exceptions=True)
        except Exception as exc:  # the task's own failure; recorded below
            record["task_exception"] = f"{type(exc).__name__}: {_short(str(exc), 160)}"
        record["elapsed_s"] = round(time.perf_counter() - t0, 1)
        first = getattr(turn, "first_action", None)
        if first:
            record["first_action_s"] = round(first - t0, 2)
        trail = list(getattr(turn, "trail", []) or [])
        record["calls"] = len(trail)
        record["failed_calls"] = sum(1 for row in trail if not (row[1] if len(row) > 1 else True))
        record["trail"] = [row[0] if len(row) > 0 else "?" for row in trail]
        record["error"] = runtime.error
        last = runtime.last or {}
        record["result_mode"] = last.get("mode")
        record["summary"] = _short(last.get("summary") or last.get("text") or "", 200)
        record["timing"] = _timing(turn)
        if evidence:
            record["voice"] = {k: v for k, v in evidence.items() if isinstance(v, (int, float))}
        ctx.data["summary"] = str(last.get("summary") or last.get("text") or "")
        await asyncio.sleep(0.6)  # let the target app flush (file writes, page loads)
        ok, detail = await asyncio.to_thread(scenario.check, ctx)
        record["ok"] = bool(ok)
        record["detail"] = _short(detail, 300)
        if record.get("yielded") and not ok:
            record["ok"] = None  # the user took over; inconclusive, rerun later
    except Exception as exc:
        # After the user took over, a check that cannot read the app (Excel left editing)
        # is as inconclusive as a failed one: rerun later.
        record["ok"] = None if record.get("yielded") else False
        record["harness_error"] = f"{type(exc).__name__}: {_short(str(exc), 200)}"
        record["traceback"] = traceback.format_exc(limit=4)[-800:]
    finally:
        record["notes"] = notes
        if decisions:
            record["decisions"] = decisions
        if connection is not None:
            connection.cancel()
            await asyncio.gather(connection, return_exceptions=True)
        guard.close()
        if guard.session_windows:
            # Reported, never read: the window holds the user's own earlier session.
            record["session_windows_hidden"] = len(guard.session_windows)
            print(f"WARN  {len(guard.session_windows)} 个会恢复用户会话的窗口在测试中出现，已对模型隐藏，请手动关闭", flush=True)
        if runtime:
            try:
                runtime.stop(log=False)
                await runtime.shutdown()
            except Exception:
                pass
        await asyncio.to_thread(ctx.teardown)
        await asyncio.to_thread(desktop.forget_quick_access, RESULTS / "work")
    return record


def idle_seconds():
    import win32api

    return max(0, (win32api.GetTickCount() - win32api.GetLastInputInfo()) & 0xFFFFFFFF) / 1000


def user_app_open():
    """The user's own Galf Desk is open. Spoken tasks make no keyboard or mouse input, so idle
    time alone would start a run in the middle of one."""
    import os

    import win32gui
    import win32process

    found = []

    def visit(h, _):
        if (
            win32gui.IsWindowVisible(h)
            and win32gui.GetWindowText(h).startswith("Galf Desk")
            and win32process.GetWindowThreadProcessId(h)[1] != os.getpid()
        ):
            found.append(h)
        return True

    win32gui.EnumWindows(visit, None)
    return bool(found)


async def wait_idle(seconds):
    shown = None
    while busy := "app" if user_app_open() else "idle" if idle_seconds() < seconds else None:
        if shown != busy:
            print(
                "WAIT  你的 Galf Desk 开着，关掉后再开始（语音操作没有键鼠输入，不能只看空闲时间）"
                if busy == "app"
                else f"WAIT  等待你空闲 {seconds:.0f} 秒后开始（系统鼠标模式会使用真实光标）",
                flush=True,
            )
            shown = busy
        await asyncio.sleep(1.0)


async def main_async(args):
    names = args.scenarios or list(SCENARIOS)
    unknown = [n for n in names if n not in SCENARIOS]
    if unknown:
        raise SystemExit(f"未知场景: {unknown}. 可选: {list(SCENARIOS)}")
    RESULTS.mkdir(parents=True, exist_ok=True)
    if args.script:
        install_script(args.script)
    rows = []
    for round_ in range(args.repeat):
        for name in names:
            for _attempt in range(3):
                if args.pointer == "system" and not args.setup_only:
                    await wait_idle(args.idle)
                record = await run_one(SCENARIOS[name], args)
                if record.get("infra") and _attempt < 2:
                    print(f"RETRY {name:18} {record['infra']}，重试", flush=True)
                    continue
                if not record.get("yielded") or record.get("ok") is not None:
                    break
                print(f"YIELD {name:18} 检测到你的操作，已停止，空闲后重试", flush=True)
            record["round"] = round_ + 1
            rows.append(record)
            with (RESULTS / "runs.jsonl").open("a", encoding="utf-8") as fp:
                fp.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
            status = {True: "PASS", False: "FAIL", None: "SKIP" if record.get("yielded") or record.get("infra") else "SETUP"}[
                record.get("ok")
            ]
            print(
                f"{status:5} {name:18} {record.get('elapsed_s', '-'):>6}s "
                f"calls={record.get('calls', '-')} failed={record.get('failed_calls', '-')} "
                f"first={record.get('first_action_s', '-')}s "
                f"| {record.get('detail') or record.get('harness_error') or ''}",
                flush=True,
            )
            if record.get("ok") is False and args.verbose:
                print("   trail:", record.get("trail"), flush=True)
                print("   error:", record.get("error"), "| summary:", record.get("summary"), flush=True)
                for note in record.get("notes", [])[-25:]:
                    print("   ", note, flush=True)
    done = [r for r in rows if r.get("ok") is not None]
    if done:
        passed = sum(1 for r in done if r["ok"])
        print(f"\n{passed}/{len(done)} passed", flush=True)
    return 0 if all(r.get("ok") is not False for r in rows) else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("scenarios", nargs="*")
    parser.add_argument("--voice", action="store_true", help="合成语音经产品的常开语音通道（Duplex）")
    parser.add_argument("--voice-utterance", action="store_true", help="合成语音经单句豆包会话（键盘回退的语音路径）")
    parser.add_argument("--profile", default="realtime", choices=("realtime", "deepseek", "evolving", "turbo", "legacy"))
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--setup-only", action="store_true")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--trace", action="store_true", help="记录每次规划决策的反馈与模型回答")
    parser.add_argument("--pointer", default="system", choices=("system", "background"))
    parser.add_argument("--ghost", action="store_true", help="显示产品的 AI 光标，验证它不干扰点击核对")
    parser.add_argument("--script", help="用 JSON 文件里的固定决策代替模型（调试输入层）")
    parser.add_argument("--idle", type=float, default=90.0, help="系统鼠标模式下，开始前需要的用户空闲秒数（你在用电脑时不打扰你）")
    args = parser.parse_args()
    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    loop = qasync.QEventLoop(app)
    asyncio.set_event_loop(loop)
    with loop:
        return loop.run_until_complete(main_async(args))


if __name__ == "__main__":
    sys.exit(main())
