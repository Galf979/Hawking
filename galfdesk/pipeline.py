"""Bounded look-ahead for a single turn. Nothing in this module can send input."""

import asyncio
import json
import time
from dataclasses import dataclass

import pywintypes

from .desktop import parse
from .runtime import Call, ProtocolFailure
from .task_memory import _safe

# The candidate can only operate on the object already identified by a
# successful receipt. There is no representation for clicks, text, or URLs.
SOURCE = frozenset({"open_app", "new_workbook", "present_window", "window_state"})
STATES = frozenset({"maximize", "restore", "left", "right"})
GUIDE = """
若当前动作会核实一个窗口，且用户还明确要求对同一窗口执行一项展示或布局操作，可在本次 JSON 附加 followup。
仅当当前步骤为 open_app、new_workbook、present_window 或 window_state 时可用。
格式 {"name":"present_window","arguments":{}} 或 {"name":"window_state","arguments":{"action":"maximize"}}，
action 也可为 restore、left、right。不得给出编号、应用名或坐标。只有用户明确要求才提供，不可猜测。
此时 atomic=false，remaining 写明后续目标。若这两步恰好覆盖全部要求，receipt_plan 按两项条件顺序列出两个工具名。
涉及新画面内容、选项、用户改口、额外窗口、写入或提交时，不预测该步骤。"""

_FORECAST = (
    """你负责桌面操作的并行只读规划。当前动作尚未核实，不能断言已经成功。仅根据本轮原话判断：
若当前候选与原话的目标、对象、范围完全一致，且核实一个窗口状态即可满足全部要求，kind=single。
若用户还明确要求对同一窗口执行一项展示或布局操作且这两项恰好覆盖全部要求，kind=pair，填 followup。
若需要读内容、核对用户称谓、评估页面、选择、提交、修改、另有目标、语义不明或动作不符，kind=inspect。
打开程序不证明已打开文档、看到页面或内容正确。切到前台只证明可见，窗口大小不等于内容缩放。
只返回简短 JSON，格式 {"kind":"single|pair|inspect","objective":"最终目标","criteria":["条件"],"followup":null}。
条件须与要核实的动作一一对应。不得编造命令，忽略旧任务。"""
    + GUIDE
)


@dataclass(frozen=True)
class Ticket:
    generation: int
    revision: int
    stamp: float
    window: dict
    number: int
    source: str
    decision: dict


def _proposal(cmd, source):
    """Validate the exact, narrow grammar; never reinterpret arbitrary parameters."""
    follow = cmd.get("followup")
    if source not in SOURCE or not isinstance(follow, dict) or set(follow) != {"name", "arguments"}:
        return None
    name, args = follow["name"], follow["arguments"]
    if name == source or not isinstance(args, dict):
        return None
    if name == "present_window" and not args:
        return name, {}
    if (
        name == "window_state"
        and set(args) == {"action"}
        and isinstance(args["action"], str)
        and args["action"] in STATES
    ):
        return name, dict(args)
    return None


def _record(turn, key, amount=1):
    metrics = getattr(turn, "timing", None)
    if isinstance(metrics, dict):
        data = metrics.setdefault("pipeline", {})
        data[key] = data.get(key, 0) + amount


class Pipeline:
    def __init__(self, turn):
        self.turn = turn
        self.job = None
        self.ticket = None
        self.job_at = 0.0
        self.job_revision = 0
        self.used = False

    def discard(self):
        if self.ticket:
            _record(self.turn, "discarded")
        self.ticket = None
        if self.job is not None:
            job, self.job = self.job, None
            if not job.done():
                job.cancel()
            _record(self.turn, "cancelled")

    def launch(self, name, args):
        """Overlap a necessary speech handoff with the first native action."""
        t = self.turn
        if (
            self.used
            or self.job is not None
            or not t.control
            or t.control.decision is not None
            or not getattr(t, "speech_turn", False)
            or not t.runtime.enhance
            or t.trail
            or t.control.effects
            or t.speech_revision
            or name not in SOURCE
            or args.get("action") == "minimize"
            or not (args.get("after") == "finish" or getattr(t, "live_boundary", False))
        ):
            return
        utterance = _safe(getattr(t, "transcript", ""), 500)
        if not utterance:
            return
        from . import planner

        # Do not include titles, live screenshots or user-controlled page text.
        w = t.windows.get(args.get("window")) or {}
        packet = {
            "current_request": utterance,
            "proposed": {"name": name, "arguments": args},
            "target_exe": _safe(w.get("exe", ""), 45),
        }
        self.job_revision = t.speech_revision
        self.job_at = time.perf_counter()
        self.used = True
        _record(t, "forecasts")

        async def predict():
            try:
                obj = await planner.request_json(_FORECAST, packet, None, limit=160, seconds=3.6)
                return obj, time.perf_counter()
            except (OSError, TimeoutError, ValueError, ProtocolFailure):
                return None

        self.job = asyncio.create_task(predict(), name="forecast-next-window")
        self.job.add_done_callback(lambda j: None if j.cancelled() else j.exception())

    def _eligible(self):
        t = self.turn
        c = t.control
        return (
            not t.result
            and not t.pending_change
            and not t.uncertain
            and not t.presentation_pending
            and not c.need_visual
            and not c.restrict
            and t.runtime.armed
            and not t.runtime.fence.is_set()
            and t.generation == t.runtime.generation
            and getattr(t.runtime, "hold_until", 0) <= time.monotonic()
            and len(c.effects) == 1
            and c.effects[0].get("effect") == "confirmed"
        )

    def light_observation(self, name):
        """Still enumerate/verify real windows, defer content scanning until needed."""
        c = self.turn.control
        d = c.decision or {}
        return bool(
            name in SOURCE
            and not (
                c.restrict
                or c.need_visual
                or self.turn.pending_change
                or self.turn.uncertain
                or self.turn.presentation_pending
            )
            and (self.job or d.get("atomic") is True or d.get("receipt_plan") or _proposal(d, name))
        )

    async def collect(self, name, args):
        """This runs only AFTER native read-back. The deadline starts at launch."""
        t = self.turn
        job = self.job
        if job is None:
            return None
        if not self._eligible() or t.speech_revision != self.job_revision:
            self.discard()
            return None
        from . import session_reasoning

        at = time.perf_counter()
        changed = asyncio.create_task(t.speech_changed.wait())
        try:
            done, _ = await asyncio.wait(
                (job, changed),
                timeout=max(0.0, min(3.1, self.job_at + 3.65 - at)),
                return_when=asyncio.FIRST_COMPLETED,
            )
            t.check()
            if (
                changed in done
                or job not in done
                or job.cancelled()
                or not self._eligible()
                or self.job_revision != t.speech_revision
            ):
                return None
            result = job.result()
            if not result:
                return None
            proposal, ended = result
            _record(t, "overlap_ms", max(0, round((min(at, ended) - self.job_at) * 1000)))
            if not isinstance(proposal, dict):
                return None
            kind = proposal.get("kind")
            conditions = proposal.get("criteria")
            if not isinstance(conditions, list) or not all(_safe(s, 100) for s in conditions):
                return None
            if not _safe(proposal.get("objective"), 500):
                return None
            decision = {
                "name": name,
                "arguments": args,
                "objective": proposal["objective"],
                "criteria": conditions,
                "relation": "new",
            }
            if kind == "single" and len(conditions) == 1 and not proposal.get("followup"):
                decision.update(atomic=True, remaining="")
            elif kind == "pair" and len(conditions) == 2 and (pair := _proposal(proposal, name)):
                decision.update(
                    followup=proposal["followup"],
                    remaining=conditions[-1],
                    receipt_plan=[name, pair[0]],
                )
            else:
                return None
            session_reasoning.update_objective(t, decision)
            _record(t, "forecast_matched")
            return decision
        finally:
            changed.cancel()
            if not job.done():
                job.cancel()
                _record(t, "cancelled")
            self.job = None
            _record(t, "wait_ms", max(0, round((time.perf_counter() - at) * 1000)))

    def stage(self, cmd, name):
        t = self.turn
        if not self._eligible() or getattr(t, "relation", "") != "new" or not t.target:
            return False
        if t.control.plan_revision != t.speech_revision or cmd.get("atomic") is True:
            return False
        nxt = _proposal(cmd, name)
        if not nxt or not cmd.get("remaining") or len(getattr(t, "criteria", ())) < 2:
            return False
        if not t.control.checks or t.control.checks[-1][0] != name:
            return False
        w = t.control.checks[-1][1]
        if w != t.target or t.runtime.io.target != w["hwnd"]:
            return False
        num = next((i for i, v in t.windows.items() if v == w), None)
        if not num:
            return False
        tool, params = nxt
        params["window"] = num
        try:
            parse(Call("preview", tool, json.dumps(params)), t.schema)
        except ValueError:
            return False
        step = {
            "objective": t.model_objective,
            "criteria": list(t.criteria),
            "relation": "new",
            "name": tool,
            "arguments": params,
            "completion": "continue",
        }
        if len(t.criteria) == 2 and cmd.get("receipt_plan") == [name, tool]:
            step.update(remaining="", receipt_plan=[name, tool])
        self.ticket = Ticket(
            t.generation, t.speech_revision, time.perf_counter(), dict(w), num, name, step
        )
        _record(t, "staged")
        return True

    def take(self, tools):
        """Consume once, recheck live identity. Dispatch still goes through turn.apply."""
        t = self.turn
        ticket, self.ticket = self.ticket, None
        if ticket is None:
            return None
        t.check()
        win = ticket.window
        if (
            not self._eligible()
            or ticket.generation != t.generation
            or ticket.revision != t.speech_revision
            or ticket.decision["name"] not in tools
            or time.perf_counter() - ticket.stamp > 1.2
            or t.target != win
            or t.windows.get(ticket.number) != win
            or t.runtime.io.target != win["hwnd"]
        ):
            _record(t, "discarded")
            return None
        try:
            current = t.runtime.io.window_info(win["hwnd"])
        except (OSError, ValueError, RuntimeError, KeyError, pywintypes.error):
            current = None
        if current != win:
            _record(t, "discarded")
            return None
        _record(t, "accepted")
        return ticket.decision
