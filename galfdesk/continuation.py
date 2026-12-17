"""Bind one short instruction to the right task without replaying its action list."""

import re
import time
from types import SimpleNamespace

from .contract import contains_key
from .runtime import ProtocolFailure
from .task_memory import _phrases, _short_text

_STATUS = re.compile(
    r"(?:(?:你|请问|现在|刚才|任务|进度|还|到底|目前|已经|这个任务|我交给你的任务|刚刚|做的|，|,|请|先|告诉我|一下)*)"
    r"(?:到哪(?:里|一步)?了|(?:进行|操作|做|执行|处理)到哪(?:里|一步)?了?|还要多久|多久能好|好了吗|还在(?:做|执行|处理|运行|继续)吗|做完了吗|完成了吗|进度(?:如何|怎么样|呢|多少)|怎么样了|在干嘛|在做什么|卡住了吗|是不是卡住了|还有多久|完成了多少)(?:啊|呢|呀|吗|了|嘛)*"
)


def progress_query(text):
    return isinstance(text, str) and bool(
        _STATUS.fullmatch(re.sub(r"\s+", "", text).strip("！？?。.,，"))
    )


def in_flight(runtime):
    turn = runtime.turn
    if not runtime.busy or turn is None or turn.result:
        return ""
    return (
        getattr(turn, "resolved_goal", "")
        or getattr(turn, "art_request", "")
        or turn.text
        or getattr(turn, "transcript", "")
        or getattr(turn, "user_request", "")
    )


def progress(runtime, text):
    """A side question must not start a new generation or consume the result."""
    if not progress_query(text) or not runtime.busy or not runtime.turn or runtime.turn.result:
        return False
    turn = runtime.turn
    elapsed = max(1, round(time.perf_counter() - turn.started))
    facts = _phrases(getattr(turn, "verified_facts", ()), limit=140)
    remaining = _short_text(getattr(turn, "remaining", ""), 140)
    if (
        getattr(turn, "pending_change", None)
        or getattr(turn, "uncertain", None)
        or getattr(getattr(turn, "control", None), "restrict", False)
    ):
        reply = "操作已发出，还在核对结果。"
    elif getattr(turn, "last_failure", ""):
        reply = "上一步没有完成，正在核对当前状态。"
    elif facts:
        fact = facts[-1].rstrip("。")
        reply = f"{fact}。仍在核对最终结果。"
    elif remaining:
        reply = f"任务还在进行。待核实的部分包括「{remaining}」。"
    else:
        reply = f"任务还在运行，已用 {elapsed} 秒，尚未确认完成。"
    runtime.notify("aside", reply)
    runtime.memory.remember(text, reply, "answer", category="status")
    return True


def snapshot(runtime):
    # The new turn must not get mistaken for its own predecessor.
    return SimpleNamespace(
        memory=runtime.memory,
        active_goal=in_flight(runtime),
        turn=runtime.turn if runtime.busy else None,
        busy=runtime.busy,
        question=runtime.question,
        enhance=runtime.enhance,
    )


async def run(turn, text):
    from . import intent_context
    from .conversation import Respond, act_on_context
    from .fast import Direct, Intent, excel_requested, match_command
    from .planner import Planner

    runtime = turn.runtime
    turn.check()
    context = getattr(turn, "source_context", None) or SimpleNamespace(
        memory=runtime.memory,
        active_goal="",
        turn=None,
        busy=False,
        question=None,
        enhance=runtime.enhance,
    )
    try:
        choice = await intent_context.resolve(context, text)
    except (TimeoutError, ProtocolFailure):
        # Resolve with the normal planner using the original words and evidence.
        choice = None
    turn.check()
    if choice:
        turn.context_turns = choice.context_turns
        if choice.mode in ("status", "clarify"):
            message = choice.answer.strip()
            if not message or contains_key(message):
                raise ProtocolFailure("未能确认你指的是哪个目标。")
            if choice.mode == "clarify":
                runtime.question = (text, message, time.perf_counter())
            turn.result = {
                "mode": "answer" if choice.mode == "status" else "clarify",
                "summary": message,
            }
            return
    goal = choice.goal if choice and choice.mode in ("amend", "replace", "continue") else text
    if not goal or len(goal) > 1200 or contains_key(goal):
        raise ProtocolFailure("无法核实新的任务目标。")
    turn.original_request = text
    turn.resolved_goal = goal
    if choice:
        turn.relation = {"continue": "continue", "amend": "correct"}.get(choice.mode, "new")
    turn.text = turn.transcript = goal
    if not choice and not act_on_context(runtime, text):
        return await Respond(text).run(turn, None)
    # Navigation, window state and new drawings can use deterministic native
    # executors. For a continuation, observe live state before any mutation.
    # A previous dispatch is not authority to replay a shortcut on an
    # amended request. Use the same live observation path as a continuation.
    summary = {}
    if choice and choice.mode == "amend" and hasattr(runtime.memory, "task_brief"):
        summary = runtime.memory.task_brief(text, relation="correct")
    needs_view = bool(summary.get("check_before_repeat") or summary.get("failed_attempts"))
    direct = None if needs_view else match_command(goal, runtime.screen.in_web)
    anchor = runtime.memory.task_anchor(age=1800)
    if (
        not needs_view
        and not direct
        and choice
        and choice.mode == "amend"
        and anchor
        and anchor.get("type") == "excel_art"
        and excel_requested(goal)
        and re.search("图|画|色|轮廓|线条|空心|实心|风格|绘制", text)
        and not re.search("别画|不要画|只选|不要修改|不用画|不改|不画|停止|取消", text)
    ):
        # Carry the original medium and dimensions even when the rewritten
        # goal omits them. A new drawing never overwrites a user's workbook.
        request = anchor.get("goal", anchor["request"]) + "\n用户最新修改意见优先：" + text
        direct = Intent("excel_art", request)
    if (
        direct
        and choice
        and choice.mode != "continue"
        and direct.operation in {"window", "present", "web_task", "excel_art", "wecom_tab", "browser"}
        and not direct.fresh
        and not direct.new_tab
    ):
        turn.timing["route"] = direct.operation
        return await Direct(direct, goal).run(turn, None)
    turn.quick = False
    await runtime.leave_panel(turn)
    turn.snapshot = await turn.observe()
    turn.check()
    await Planner(goal).continue_task(turn)
