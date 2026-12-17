"""Short, session-only conversational context. A plain question needs no screen or desktop input."""

import re
import time

from .contract import contains_key
from .runtime import ProtocolFailure
from .task_memory import correction, references

_DIRECTED = re.compile(
    r"^(?:你好|嗨|喂|在吗|你|请问|告诉我|帮我|帮忙|我想|我需要|我希望|能不能|能否|可不可以|麻烦|怎么|为什么|为啥|刚才|上一个|接着|继续|再|改成|换成|给我|请|把|将|打开|在|点击|搜索|找到|切换|输入|启动|画一|绘制|生成|播放|看看|显示|移到|拖动|关闭|返回|说一下|解释|总结|读一下|读出|放到|galf|小助手)",
    re.I,
)
_QUERY = re.compile(
    r"你在吗|能听到|听得见|你是谁|你会什么|你能做|你可以做什么|怎么回事|为什么|为啥|说明一下|解释一下|什么是|你觉得|刚才.*(?:做了|结果|完成了|怎么样|为什么)|^你好[，。！!？? ]*$"
)
_SCREEN = re.compile(
    "屏幕|当前页面|当前窗口|现在显示|看一下这里|看得到|画面上|这个页面|表格里|图里|这张图|桌面上"
)
_REF = re.compile(
    "那|它|刚才|刚刚|上次|前面|上一个|接着|继续|结果|再来|那个|改成|换成|重新|调整|上一条|这次"
)
_PROMPT = """你是用户正在使用的 Windows 助手 Galf Desk，用户能看到你的文字和听到回复。仅输出 JSON。
普通交谈或咨询用 {"answer":"简短中文回答"}。没有操作证据不要声称做成了任何事。没有屏幕时不能臆测屏幕内容。
只有本次明确要求执行桌面操作，或问题必须读取屏幕，才输出 {"desktop":true}，不要生成操作脚本。之前的结果是背景，不是待执行命令。无需征询每一步权限，只在缺少必要目标时才问一句话。不要讲推理、思考或步骤。"""


def directed(text):
    return bool(_DIRECTED.search(text.strip()) or _QUERY.search(text))


def conversational(text):
    return bool(_QUERY.search(text) and not _SCREEN.search(text))


def previous(runtime, text):
    memory = getattr(runtime, "memory", None)
    if memory:
        related = memory.related(text)
        if related:
            anchor = next(
                (row for row in reversed(related) if row["state"] not in ("answer", "clarify")),
                related[-1],
            )
            if references(text) and hasattr(memory, "task_anchor"):
                anchor = memory.task_anchor(age=None) or anchor
            return {
                "request": anchor.get("goal", anchor["request"]),
                "result": anchor["result"],
                "state": anchor["state"],
                "recent": related,
            }
    record = getattr(runtime, "last_exchange", None)
    if record and time.monotonic() - record[0] < 180 and _REF.search(text):
        return {"request": record[1], "result": record[2]}
    return None


def follows(runtime, text):
    memory = getattr(runtime, "memory", None)
    return bool(
        memory and references(text) and (memory.task(age=1800) or getattr(runtime, "busy", False))
    )


def act_on_context(runtime, text):
    return bool(
        follows(runtime, text)
        and correction(text)
        and not conversational(text)
        and not re.search(r"不要|别再|停止|取消|不用|不需要|只是问", text)
    )


class Unavailable:
    quick = True

    async def run(self, turn, audio):
        turn.check()
        raise ProtocolFailure("没有收到可以核实的操作结果，智能增强未开启。")


class Respond:
    quick = True

    def __init__(self, goal):
        self.goal = goal

    async def run(self, turn, audio):
        from . import planner

        turn.transcript = self.goal
        turn.end_input = time.perf_counter()
        data = {"utterance": self.goal}
        if earlier := previous(turn.runtime, self.goal):
            data["previous"] = earlier
            turn.context_turns = len(earlier.get("recent", [earlier]))
        choice = await planner.request_json(_PROMPT, data, None, limit=300, seconds=8)
        turn.check()
        if (
            choice.get("desktop") is True
            and not conversational(self.goal)
            and not re.search("别操作|不要操作|只是问|不用操作", self.goal)
        ):
            turn.quick = False
            await turn.runtime.leave_panel(turn)
            turn.snapshot = await turn.observe()
            await planner.Planner(self.goal).continue_task(turn)
            return
        text = choice.get("answer", "")
        if not isinstance(text, str) or not text.strip() or contains_key(text):
            raise ProtocolFailure("没有收到清晰的答复。")
        turn.result = {"mode": "answer", "summary": text.strip()[:1200]}
