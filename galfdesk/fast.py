"""Bounded, unambiguous requests. No network planner and no speculative actions."""

import re
import time
from dataclasses import dataclass

from .contract import contains_key
from .runtime import ProtocolFailure


@dataclass(frozen=True)
class Intent:
    operation: str
    argument: str = ""
    fresh: bool = False
    app: str = ""
    new_tab: bool = False


def excel_requested(text):
    return bool(re.search(r"excel|埃克塞尔|艾克赛尔|爱克塞尔|艾克塞尔|表格里|工作簿里", text, re.I))


def wants_action(text):
    if not text or re.search(
        r"(?:为什么|为啥|如何|怎么办|怎么做|能不能告诉我|怎么操作|不想|先别|不需要|暂停|取消|不要|无法|不执行|没执行)",
        text,
    ):
        return False
    return bool(
        re.search(
            r"打开|开启|帮我|给我|画一|绘制|生成|点击|关掉|输入|选中|切换|启动|搜索|滚动|拖动|拖拽|放大|缩小|新建|最大化|最小化|还原|分屏",
            text,
        )
    )


def match_command(sentence, browser_open=False):
    """Recognise complete imperative requests only. Never use page text here."""
    if not isinstance(sentence, str) or not sentence.strip() or contains_key(sentence):
        return None
    from .presentation import parse_present

    front = parse_present(sentence)
    if front is not None:
        return Intent("present", front)
    s = sentence.strip().strip("。！!.，, ")
    if browser_open and re.fullmatch(
        r"(?:你)?(?:打开浏览器了吗[?？,， ]*)?(?:我)?(?:怎么|咋)?(?:看不见|没看到|看不到)(?:网页|浏览器)?(?:啊|呢|呀)?",
        s,
    ):
        return Intent("browser", "浏览器", False)
    if len(s) > 250 or re.search(
        r"[?？;；\n]|能不能|是不是|为什么|为啥|如何|怎么|有没有|如果|假如|是否|举例|我说的是|打开了|开了吗",
        s,
    ):
        return None
    s = re.sub(
        r"^(?:(?:嗨|你好|那个|不是|不对|那|好的|好|麻烦|请你|请|先|你|帮我|给我|现在|立刻|马上|能否|去)[，,、\s]*)+",
        "",
        s,
    )
    s = re.sub(
        r"[，,]\s*(?:不要|别)(?:打开|动|用)(?:我|原来|已有|刚刚|目前|当前|现在|之前|这个|那个|的|浏览器|页面)+[呀啊吧呢]?$",
        "",
        s,
    )
    from .window_ops import parse_window_command

    if command := parse_window_command(s):
        action, app = command
        return Intent("window", action, app=app)
    if (
        excel_requested(s)
        and re.search(
            "绘制|画一|绘画|画个|画出|画只|画幅|画上|画棵|作画|画图|画成|画[朵颗个]|像素画|用.+画", s
        )
        and not re.search(
            r"^(?:别|不要|不用|禁止|取消|不想|先不|不要再|请勿|不需要|不必|别再)|(?:别|不要|请勿|不用)(?:在|给我|帮我)?(?:excel|画|绘制)|修改现有|当前工作簿|保存到|并发送|打开文件|不要画|不想画|不要再画|不要绘制",
            s,
            re.I,
        )
    ):
        return Intent("excel_art", sentence)
    if re.search(r"(?:不要|不用|别|不必|禁止|取消|不想|先不|不要再|勿|不开|请勿)", s):
        return None
    from .web_task import accepts

    if accepts(sentence):
        return Intent("web_task", sentence)
    from .wecom import request

    if tab := request(s):
        return Intent("wecom_tab", tab, app="企业微信")

    from .web_actions import web_request

    page = web_request(s, browser_open)
    if page:
        return Intent(page[0], page[1], app=page[2])
    compound = re.fullmatch(
        r"(?:打开|启动|调出|切到|切换到)\s*(.+?)[，,\s]*(?:并且|并|然后|再)?(?:把它|将它|让它)?(?:最大化|放大到最大|铺满屏幕)[啊吧]?",
        s,
        re.I,
    )
    if compound and (cmd := parse_window_command(compound[1] + "最大化")) and cmd[1]:
        return Intent("open_window", "maximize", app=cmd[1])
    # Resolve a speech homophone only with an explicit drawing context.
    if not re.search("流程|生产线|树形|结构|树状图|数据|系统|生产管理|目录", s):
        art = bool(re.search("画|绘制|绘个|做[一颗个]|生成|弄[一颗个]", s))
        if re.search(r"生产树|生蛋树|剩蛋树|圣诞数|圣诞树|圣蛋树", s):
            if art and excel_requested(s):
                return Intent("excel_art", sentence)
            if re.search("生产树|生蛋树|圣诞数|剩蛋树", s):
                return Intent("clarify", "你想在 Excel 里画圣诞树，还是要画生产流程树状图？")
    if re.fullmatch(r"(?:(?:向|往)?(上|下)(?:滚动|翻|滑|滚)(?:一点|一页|一下)?|翻到下页)", s):
        return Intent("scroll", "-4" if "上" in s else "4")
    if (
        re.fullmatch(
            r"(?:我)?(?:看不见|看不到|没看见|没看到)(?:你打开的|刚才的|这个)?(?:浏览器|网页)(?:啊|呀|呢)?",
            s,
        )
        and browser_open
    ):
        return Intent("browser")
    pattern = r"(?P<again>再|重新|另|另外|新|重)?(?:打开|启动|开|建|新建|调出|显示|运行|唤起|切到|切换到)(?:一下|一个|个|一遍|下)?(?:我的|一个新的|新|新的|这个|一个|个)?"
    browser = r"(?:(?:谷歌|Chrome|Edge|微软|系统|默认|独立|自带的|桌面|本机|电脑上的)?浏览器|Chrome|Edge|网页|标签页|新标签|新窗口)"
    extra = r"(?:啊|呀|呗|吧|呢|嘛|一下|哈|好吗)?"
    if re.fullmatch(pattern + "(?:浏览器)?(?:新)?标签(?:页)?" + extra, s, re.I):
        return Intent("browser", "浏览器", new_tab=True)
    if browser_open and re.fullmatch(r"(?:另|另外|再)(?:打开|开|建)(?:一个|个)?(?:新)?窗口" + extra, s):
        return Intent("browser", "浏览器", True)
    m = re.fullmatch(pattern + r"\s*" + browser + extra, s, re.I)
    if m or (
        browser_open and re.fullmatch(r"(?:再|重新|另外|另|新)(?:开|打开|建)(?:个|一个)" + extra, s)
    ):
        return Intent(
            "browser",
            "浏览器",
            bool(
                re.search("新窗口|新浏览器|另|新的|不要打开我|再(?:打开|开)(?:个|一个)", s)
                or "不要打开我" in sentence
            ),
        )
    if browser_open and re.fullmatch(r"打开一个" + extra, s):
        return Intent("browser", "浏览器", True)
    m = re.fullmatch(pattern + r"(?P<name>[\w \-]{1,30}?)" + extra, s, re.I)
    if m:
        from .launcher import canonical_name

        try:
            name = canonical_name(m["name"].strip())
        except ValueError:
            name = None
        if name:
            return Intent("app", name)
    prefix = (
        r"(?:"
        + pattern
        + r"\s*"
        + browser
        + r"[，, ]*(?:然后|并|帮我|去|在里面|再)*|(?:在|用)(?:我的)?"
        + r"\s*"
        + browser
        + r"(?:中|里|上)?(?:帮我|去)?)?"
    )
    m = re.fullmatch(
        prefix + r"(?:搜一下|搜索一下|搜一搜|搜索|搜|查询一下|查一下)\s*(?P<query>.+)", s, re.I
    )
    if m:
        q = m["query"].strip(" “”「」")
        if q and not re.search(
            "并|然后|再给|点击|打开|进入|告诉|总结|分析|访问|找到|帮我|整理|[，,。]", q
        ):
            return Intent("search", q, bool(re.search("新窗口|另开一个窗口", s[: m.start("query")])))
    return None


class Direct:
    """Run the same guarded tools as the model, with OS/page read-back before success."""

    def __init__(self, intent, transcript):
        self.intent = intent
        self.transcript = transcript
        self.quick = True
        self.started = time.perf_counter()

    async def run(self, turn, audio):
        intent = self.intent
        turn.transcript = self.transcript
        turn.end_input = self.started
        turn.check()
        if intent.operation == "context":
            from .continuation import run

            await run(turn, self.transcript)
            return
        start = time.perf_counter()
        try:
            turn.fresh = intent.fresh
            turn.new_tab = intent.new_tab
            if intent.operation == "clarify":
                turn.runtime.question = (self.transcript, intent.argument, time.perf_counter())
                turn.result = {"mode": "clarify", "summary": intent.argument}
                return
            if intent.operation == "web_task":
                from .web_task import run

                name = "web_task"
                turn.resolved_goal = intent.argument
                message = await run(turn, intent.argument)
                if turn.result:
                    return
            elif intent.operation == "present":
                name = "present_window"
                message = await turn.present_target(intent.argument)
            elif intent.operation == "wecom_tab":
                name = "wecom_tab"
                message = await turn.run_action(name, {"label": intent.argument})
            elif intent.operation in ("page_click", "page_fill"):
                name = "write_text" if intent.operation == "page_fill" else "click_control"
                message = await turn.page_action(intent)
                if turn.result:
                    return
            elif intent.operation in ("window", "open_window"):
                name = "window_state"
                args = {"action": intent.argument}
                if intent.app:
                    args["app"] = intent.app
                turn.want_open = intent.operation == "open_window"
                message = await turn.run_action(name, args)
            elif intent.operation == "excel_art":
                name = "excel_art"
                turn.art_request = intent.argument
                message = await turn.run_action(name, {"subject": intent.argument[-500:]})
            elif intent.operation == "scroll":
                name = "scroll"
                await turn.runtime.leave_panel(turn)
                turn.snapshot = await turn.observe()
                message = await turn.run_action(name, {"steps": int(intent.argument)})
                if turn.unverified:
                    raise ValueError("滚动后没有看到变化，可能已到页边或应用不支持后台滚动")
            elif intent.operation == "app":
                name = "open_app"
                message = await turn.run_action(name, {"name": intent.argument})
            else:
                name = "web_search" if intent.operation == "search" else "open_app"
                args = {"query": intent.argument} if name == "web_search" else {"name": "浏览器"}
                message = await turn.run_action(name, args)
        except InterruptedError as exc:
            turn.trail.append((intent.operation, False))
            raise ProtocolFailure("操作已中断，未重发动作。请核对当前窗口。") from exc
        except (ValueError, OSError, RuntimeError) as exc:
            turn.trail.append((intent.operation, False))
            if isinstance(exc, ProtocolFailure):
                raise
            from .background import UnsupportedAction

            if (
                isinstance(exc, UnsupportedAction)
                and turn.runtime.enhance
                and turn.target
                and not turn.pending_change
                and not turn.unverified
                and not turn.refreshes
            ):
                from .planner import Planner

                turn.last_failure = str(exc)
                turn.last_failure_name = name
                if await turn.recover_view(str(exc)):
                    turn.quick = False
                    await Planner(self.transcript).continue_task(turn)
                    return
            raise ProtocolFailure(
                str(exc)[:180]
                if isinstance(exc, (ValueError, RuntimeError))
                else "应用无法启动，请检查安装路径和权限"
            ) from exc
        turn.check()
        turn.trail.append((name, True))
        turn.verified = time.perf_counter()
        turn.result = {
            "mode": "desktop",
            "summary": message,
            "local": True,
            "first_ms": round(((turn.first_action or start) - self.started) * 1000),
            "verified_ms": round((turn.verified - self.started) * 1000),
        }


async def direct_if_possible(runtime, text, *, typed=False):
    plan = runtime.direct(text)
    if not plan:
        return None
    task = runtime.start(None, Direct(plan, text), text=text if typed else "")
    await task
    return runtime.last
