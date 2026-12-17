"""An utterance owns one generation. Only this module can dispatch UI actions."""

import asyncio
import json
import time
from dataclasses import dataclass
from threading import Event

from websockets.exceptions import ConnectionClosed, InvalidStatus

from .contract import LABELS, MODULES, validate

# One turn may run a long task; it ends earlier when the planner stops making progress.
TURN_SECONDS = 600


class ProtocolFailure(Exception):
    """Local, non-sensitive diagnostic message."""


def describe(exc):
    if isinstance(exc, InvalidStatus):
        status = exc.response.status_code
        reason = {
            401: "请检查语音项目与密钥",
            403: "请检查权限及服务开通情况",
            404: "请检查业务空间与模型",
            429: "请检查可用额度与限流",
        }.get(status, "请检查连接设置")
        return f"握手失败 HTTP {status}，{reason}"
    if isinstance(exc, TimeoutError):
        return "等待超时，已停止本轮"
    if isinstance(exc, (ConnectionClosed, OSError)):
        return "连接中断，请检查网络、地域和服务配置"
    if isinstance(exc, ProtocolFailure):
        return str(exc)
    return "任务未完成 · " + type(exc).__name__


@dataclass(frozen=True)
class Call:
    id: str
    name: str
    arguments: str


class BaseTurn:
    """A scoped capability handed to the transport. It becomes unusable at interruption."""

    model_options = {}

    def __init__(self, runtime, generation, *, text="", stream=None):
        self.text = text
        self.stream = stream
        self.runtime = runtime
        self.generation = generation
        self.snapshot = {}
        self.seen = set()
        self.no_change = 0
        self.blocked = set()
        self.trail = []
        self.result = None
        self.failures = 0
        self.pending = False
        self.pending_event = asyncio.Event()
        self.started = time.perf_counter()
        self.end_input = self.first_action = self.verified = None

    def check(self):
        r = self.runtime
        if r.generation != self.generation or r.fence.is_set():
            raise asyncio.CancelledError

    def event(self, tag, text):
        self.check()
        if tag == "pending":
            self.pending_event.set()
        self.runtime.notify(tag, text)

    async def current_frame(self):
        self.check()
        frame = await self.runtime.screen.get()
        self.check()
        return frame

    async def prepare(self):
        self.check()


class Turn(BaseTurn):
    def __init__(self, runtime, generation, **kwargs):
        super().__init__(runtime, generation, **kwargs)
        self.initial = runtime.area.titles.copy()
        self.writes = runtime.area.writes
        self.snapshot = runtime.area.observed()

    def finish(self, args):
        area = self.runtime.area
        key = args["module"]
        i = MODULES.index(key)
        if (
            area.page != "document"
            or area.selected != key
            or not area.buttons[i].isChecked()
            or area.preview is not None
            or area.title.text()
            != (
                area.user_drafts.get(key, area.titles[key])
                if args["mode"] == "select"
                else area.titles[key]
            )
        ):
            raise ValueError("选中项或草稿未通过核对")
        expected = self.initial.copy()
        if args["mode"] == "rename":
            expected[key] = args["expected_title"]
        if area.titles != expected:
            raise ValueError("保存的标题与目标不一致")
        if args["mode"] == "select" and area.writes != self.writes:
            raise ValueError("只选中任务不允许保存标题")
        self.result = dict(
            mode=args["mode"],
            module=key,
            title=area.titles[key],
            steps=len(self.seen),
            writes=area.writes - self.writes,
        )
        return LABELS[i] + "已选中，标题未变" if args["mode"] == "select" else LABELS[i] + "标题已核对"

    async def shortcut(self, name, args):
        """One model request, multiple bounded input events. Every substep is interruptible."""
        r = self.runtime
        area = r.area
        if name == "open_document":
            steps = [
                ("type_text", {"target": "search", "text": args["query"]}),
                ("click", {"target": "find"}),
                ("click", {"target": "paper"}),
            ]
        else:
            if area.selected != args["module"] or area.page != "document":
                raise ValueError("请先选中正确的模块")
            current = area.title.text()
            if name == "save_draft":
                if area.preview or area.selected not in area.user_drafts:
                    raise ValueError("没有待保存的手写草稿")
                target = current
            elif name == "append_title":
                target = current + args["suffix"]
            else:
                target = args["text"]
            if not target.strip() or len(target.encode("utf-16-le")) > 120:
                raise ValueError("标题为空或超过 60 个字符，请重新决定")
            if current == area.titles[area.selected] == target:
                return "回读确认标题已是目标值"
            steps = []
            if current != target:
                steps.append(("type_text", {"target": "title", "text": target}))
            steps.append(("click", {"target": "save"}))
        for op, fields in steps:
            self.check()
            previous = area.observed()
            if fields["target"] == "save":
                self.pending = True
                self.event("pending", "即将保存，可说话打断")
                await asyncio.sleep(r.grace)
            else:
                await asyncio.sleep(r.delay)
            self.check()
            if area.observed() != previous:
                raise ValueError("控件发生变化，请重新规划")
            self.check()
            note = area.execute(op, fields)
            if self.first_action is None:
                self.first_action = time.perf_counter()
            self.event("action", note)
            self.pending = False
            await asyncio.sleep(0.01)
        self.check()
        if name == "open_document":
            if area.page != "document":
                raise ValueError("未打开文档")
            return "已核对文档"
        if area.selected != args["module"] or area.titles[args["module"]] != target:
            raise ValueError("保存结果不符")
        return "保存结果已回读"

    async def apply(self, calls):
        """Handle one response. Refuse batches rather than replay queued mutations."""
        self.check()
        if self.result is not None:
            raise ProtocolFailure("本轮已结束")
        if not calls or len(calls) > 8:
            raise ProtocolFailure("模型未返回可执行的工具调用")
        for call in calls:
            if not isinstance(call.id, str) or not call.id or call.id in self.seen:
                raise ProtocolFailure("工具调用 ID 重复或缺失，已阻止重复执行")
            self.seen.add(call.id)
        if len(self.seen) > 24:
            raise ProtocolFailure("已达到单轮操作上限")
        area = self.runtime.area
        call = calls[0]
        ok = False
        try:
            if len(calls) != 1:
                raise ValueError("一次只可调用一个工具，本批次均未执行")
            args = validate(call.name, call.arguments)
            self.pending = area.is_save(call.name, args)
            if self.pending:
                self.event("pending", "即将保存，可说话打断")
            await asyncio.sleep(self.runtime.grace if self.pending else self.runtime.delay)
            self.check()
            if area.observed() != self.snapshot and call.name not in ("observe", "stop"):
                raise ValueError("窗口在推理期间有变化，请按最新界面重新决定")
            signature = (
                call.name,
                json.dumps(args, sort_keys=True),
                json.dumps(self.snapshot, sort_keys=True),
            )
            if signature in self.blocked:
                raise ValueError("相同位置的操作无变化，已拦截重复动作。请重新观察或滚动定位。")
            self.check()
            if call.name == "finish":
                message = self.finish(args)
                self.verified = time.perf_counter()
            elif call.name in ("open_document", "rename_selected", "append_title", "save_draft"):
                message = await self.shortcut(call.name, args)
            elif call.name == "stop":
                area.discard()
                self.result = {"mode": "stop"}
                message = "已按要求停止"
            else:
                message = area.execute(call.name, args)
                if call.name != "observe" and self.first_action is None:
                    self.first_action = time.perf_counter()
            ok = True
            self.failures = 0
        except (ValueError, json.JSONDecodeError) as exc:
            message = "无效的工具参数" if isinstance(exc, json.JSONDecodeError) else str(exc)
            self.failures += 1
        finally:
            self.pending = False
            self.pending_event.clear()
        self.event("action" if ok else "retry", message)
        if self.verified is not None:
            self.event("verified", message)
        if self.failures >= 4:
            raise ProtocolFailure("连续四次校验未通过，已暂停")
        # Allow Qt to finish layout before returning screen geometry.
        await asyncio.sleep(0.008)
        self.check()
        after = area.observed()
        if ok and call.name not in ("observe", "finish", "stop"):
            if after == self.snapshot:
                self.no_change += 1
                self.blocked.add(signature)
                if self.no_change >= 2:
                    ok = False
                    message = "连续操作无变化。请重新读取控件或滚动后选择其他操作。"
                    self.event("retry", message)
            else:
                self.no_change = 0
        self.snapshot = after
        self.trail.append((call.name, ok))
        image = self.runtime.screen.latest
        return {
            "ok": ok,
            "message": message,
            "view": self.snapshot,
            "frame": image.serial if image else 0,
        }


class Runtime:
    turn_type = Turn
    stop_message = "已停止，保留手写草稿"

    def __init__(self, area, screen, notify, *, delay=0.012, grace=0.95):
        self.area, self.screen, self.notify = area, screen, notify
        self.delay, self.grace = delay, grace
        self.generation = 0
        self.fence = Event()
        self.cutoff = 0
        self.task = self.turn = self.provider = None
        self.tasks = set()
        self.last = None
        self.error = None
        self._pulse = None
        self.journal = []
        self.question = None

    @property
    def busy(self):
        return bool(self.task and not self.task.done())

    def stop(self, log=True):
        self.cutoff = time.perf_counter_ns()
        self.fence.set()
        self.generation += 1
        if self.busy:
            self.task.cancel()
        if self.area is not None:
            self.area.discard()
        self.task = self.turn = None
        if log:
            self.notify("stopped", self.stop_message)

    def start(self, audio, provider=None, *, text=""):
        interrupted = self.busy
        self.stop(log=False)
        if interrupted:
            self.notify("interrupt", "收到新指令，已取消旧动作")
        if provider is not None and not text:
            self.provider = provider
        current = provider if provider is not None else self.provider
        if current is None:
            raise ValueError("未设置连接")
        self.fence.clear()
        self.last = self.error = None
        self.turn = self.turn_type(self, self.generation, text=text, stream=audio)
        self.turn.quick = bool(getattr(current, "quick", False))
        self.task = asyncio.create_task(self._run(self.turn, current, audio))
        self.tasks.add(self.task)
        self.task.add_done_callback(self.tasks.discard)
        return self.task

    async def _run(self, turn, provider, audio):
        async def pulse():
            while True:
                await asyncio.sleep(1.6)
                turn.check()
                self.notify("heartbeat", f"{time.perf_counter() - turn.started:.0f}")

        watcher = asyncio.create_task(pulse())
        try:
            async with asyncio.timeout(TURN_SECONDS):
                await turn.prepare()
                await provider.run(turn, audio)
            turn.check()
            if not turn.result:
                raise ProtocolFailure("模型已结束，但没有完成校验")
            self.last = turn.result
            if self.last["mode"] != "clarify":
                self.question = None
            if self.last["mode"] == "ignore":
                self.notify("ignored", "")
            elif self.last["mode"] == "stop":
                self.notify("stopped", self.last.get("summary") or "模型已停止操作")
            elif self.last["mode"] == "desktop":
                self.notify("done", self.last["summary"])
            elif self.last["mode"] == "clarify":
                self.notify("clarify", self.last["summary"])
            elif self.last["mode"] == "answer":
                self.notify("answer", self.last["summary"])
            else:
                self.notify(
                    "done",
                    f"校验通过   ·   {len(turn.seen)} 步   ·   {(turn.verified or time.perf_counter()) - turn.started:.1f} 秒",
                )
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            if turn.generation == self.generation:
                self.error = describe(ex)
                if self.area is not None:
                    self.area.discard()
                self.notify("error", self.error)
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            self.journal.append(
                {
                    "generation": turn.generation,
                    "actions": list(turn.trail),
                    "state": "finished"
                    if turn.result
                    else "superseded"
                    if self.generation != turn.generation
                    else "failed",
                    "ms": round(1000 * (time.perf_counter() - turn.started)),
                }
            )
            self.journal = self.journal[-20:]
            if hasattr(turn, "advisor"):
                turn.advisor.cancel()

    async def shutdown(self):
        self.stop(log=False)
        await asyncio.gather(*list(self.tasks), return_exceptions=True)
