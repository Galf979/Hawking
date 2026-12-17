"""Separate voice requests from untrusted model claims. Never derive an action from an answer."""

import re

from .continuation import progress_query
from .conversation import act_on_context, conversational
from .fast import wants_action
from .task_memory import references

_ACTION = (
    r"打开|点开|点击|播放|切换|进入|找到|看见|看到|查看|选中|定位|查到|搜到|查询|搜索|"
    r"读到|读取|核实|确认|验证|检查|提取|加载|启动|执行|输入|复制|粘贴|填写|写入|"
    r"编辑|更改|修改|设置|保存|创建|生成|绘制|绘画|画好|安装|删除|关闭|清空|"
    r"提交|上传|下载|发送|发出|转发|发布|转账|支付|付款|下单|购买|切到|完成|处理|办好|搞定|做完"
)
_ACTION_IN_CLAUSE = re.compile(_ACTION)
_CLAIM = re.compile(
    rf"(?:已经?|刚刚?|刚才|成功).{{0,22}}?(?:{_ACTION})"
    rf"|(?:^|我|我这边|帮你|替你|给你|为你|为您|任务|操作)(?:{_ACTION})(?:完成|成功|完毕|好了|好啦|了)"
    rf"|我(?:这边)?(?:帮你|为你|给你|替你|帮您|为您)?(?:{_ACTION})(?:的|到|过|是|如下|$)"
    r"|(?:结果|页面|列表|界面|窗口)(?:已经?|都|现在|刚刚|刚才|也|就|在这边|为你)*"
    r"(?:出来了|出现了|显示(?:了|出来|如下)|加载(?:完成|好了)|列出了|刷新了)"
    r"|(?:已经?|刚刚?|现在)(?:有了|出现了|显示出|列出|返回了).{0,16}(?:结果|条目|选项)"
    r"|(?:^|\s)(?:搞定|办好|做完|完成|弄好了|已就绪)(?:啦|了|哦)?$"
    r"|\b(?:i(?:'ve| have)?|we(?:'ve| have)?|successfully|already)\s+(?:just\s+|successfully\s+)?"
    r"(?:opened|clicked|played|found|checked|verified|saved|sent|submitted|changed|created|deleted|completed)\b",
    re.I,
)
_HYPOTHETICAL = re.compile(
    r"如果|假设|例如|比如|如何|可以(?:通过|先|点击)|尚未|还没|没有|无法|未能|没能|不确定|不能确认|是否|并未|并没有|并非"
)
_STATUS = re.compile(
    r"(?:做|办|弄|查|找到|看|执行|点击|打开|播放|保存|发|写|改|处理)(?:完|到|好|过)?了?(?:没(?:有)?|吗|么)[。？?!！]*$|(?:刚才|刚刚).*(?:做了什么|做过什么|结果是什么)"
    rf"|^(?:你|您|刚才|刚刚|已经|之前|现在)*(?:{_ACTION}).{{0,60}}(?:了|过)(?:吗|么|没|没有)[。？?!！]*$"
)
_QUESTION = re.compile(
    r"怎么(?:样|做|操作|使用|打开)|如何|为什么|为啥|什么意思|是什么|什么是|请教|举例|"
    r"解释|介绍一下|讲个|讲一|讲讲|讲解|原理|教程|如果|假如|你认为|你觉得|只是问|仅询问"
)
_NEGATIVE = re.compile(
    r"不要|先别|(?<![特区分识辨级类个差性])别(?!人|的)|不用|不必|不想|禁止|取消|停止|暂停|请勿|不许|无需|"
    r"(?:没(?:有)?|不是|谁)(?:要求|让|请|要)你|不(?:再|需要)(?:你|操作|执行)"
)
_DIRECT = re.compile(
    r"^(?:请|麻烦|现在|你|帮忙|我想|我要|给我|快点|快|赶紧|去|再|就|先|接着|继续|，|\s)*"
    r"(?:播放|点开|查找|查一下|找一下|找出|查看|切到|滚到|跳到|读取|转到|进入|运行|修改|编辑|保存)"
)
_FOLLOW = re.compile(
    r"^(?:请|你|帮忙|我想|我要|我是想|我是要|我说|让你|我让你|去|就|先|现在|快点|快|赶紧|倒是|再|直接|给我|那|，|\s)*"
    r"(?:看(?:看|一下|下)?|点|找|查|放|选|拿|读|用|换|要|继续|接着|做|执行|往下|重试)"
)
_PROMPT = re.compile(
    r"^(?:请|你|麻烦|那就|现在|倒是|快点|赶紧|快|接着|继续|再试|试试|行动|操作|执行|做|弄|去|啊|呀|吧|一下|一次|[，。！!、\s])+$"
)

# Detect speech acts, independently of the application, target or desired artifact.
_CLAUSES = re.compile(r"[，。！？；,;!?\n]+|(?<=[吗嘛])(?=[\u3400-\u9fff])")
_LEAD = re.compile(
    r"^(?:可是|但是|不过|然而|所以|因此|那就|然后|接下来|随后|顺便|并且|其实|对了|嗯|呃|哎|诶|\s)+"
)
_SMALLTALK = re.compile(
    r"(?:你?好(?:的|吧|啊|呀|吗)?|您好|嗨|喂|你?在吗|你还在吗|你是谁|听得见吗|能听到吗|"
    r"谢谢你?啦?|没事|明白了|我?知道了|早上好|晚上好|再见|[嗯呃额啊哦唔噢诶哎哼哈唉]|hello|hi|ok)+",
    re.I,
)
_CONTACT = re.compile(
    r"^(?:喂|你好|请问|请|你|您|现在|还|能不能|可以|能|我说话|我说的|这里|那边)*"
    r"(?:听(?:得|不)?(?:见|到)(?:我(?:的)?(?:声音|说话|说的(?:话)?)?)?|在不在|在线|在|有声音)"
    r"(?:了|没|没有|吗|么|嘛|啊|呀|呢|吧)+$|^(?:在不在|听不听得见|听得见不)$"
)
_SEQUENCE = re.compile(
    r"^(?:好(?:的)?|那|请|你|嗯|呃|[，, ])*(?:然后|接下来|接着再|之后再|随后|再帮我|再给我|"
    r"还要|并且|顺便|补充(?:一句|一下)?|还有一点|在这之后|接着|下一步再|继续把|再把)"
)
_REVISION = re.compile(
    r"不对|不是这|我说的是|应该是|改成|改为|换成|换一个|算了|先停|等一下|重来|重新|另一个任务"
)
_ASKS = re.compile(r"[？?]|[吗嘛呢么][呀啊]?[。！! ]*$|什么|哪(?:里|儿|一步)|多久|是否|有没有|怎么")
_PERCEPTION = re.compile(
    r"^(?:请问|你|您|现在|目前|刚才|这边|那边|还|已经|到底|正|在|能不能|能|可不可以|可以|是不是|有没有|是否)*"
    r"(?:(?:听|看)(?:得?到|得?见|得?清|不见|不到|懂)|知道|理解|明白|记得|卡住|忙|干嘛|做什么)"
)
_DANGLING = re.compile(
    r"(?:^|[，,。；;\s])(?:将|把|给|用|在|和|以及|然后|还有|就是|那个|我想|我要|再|请|请你|你去|去|你?帮我|给我)$"
)
_PAST = re.compile(r"(?:了|过)(?:吗|么|没|没有)$|(?:请|要|让|要求)你(?:做|干)了?什么(?:来着|了)?$")
_EXPLAIN_OBJECT = re.compile(
    r"(?:把|将).{1,48}(?:如何|怎么|怎样|为什么|解释|讲明白|说清楚|说明白|翻译|描述|介绍|分析)"
)
_EXPLAIN = re.compile(
    r"^(?:请|你|您|麻烦|帮我|给我|我(?:是|明明|本来)?(?:要求|希望|想让|要|让)你|我想|能否|可以|能不能|能|先|只|就|想|重新|继续|接着)*"
    r"(?:教我|问问|请问|问一下|了解|怎么|怎样|如何|是什么|什么是|什么意思|为什么|为啥|"
    r"解释|介绍|回答|讲|说明|说说|说一下|告诉我|举例|翻译|你觉得|认为|会不会|能做什么|会什么)"
    r"|只是问|只想问|只要说明|别实际操作|不用实际操作|仅供讨论|是怎么|怎么回事|怎么做|是什么意思|说了什么"
    r"|^(?:how|why|what|explain|tell me)\b",
    re.I,
)
_REQUEST = re.compile(
    r"^(?:请|你|您|能否|能不能|能|可否|可以|麻烦|现在|先|只|就|直接|再|然后|赶紧|快点|去|帮我|给我|替我|为我)*"
    r"(?:我(?:是|明明|本来)?(?:要求|希望|想让|要|需要|请|让)你|(?:帮|给|替|为)我(?:把|将|在|用|去|做|处理|操作)|"
    rf"(?:{_ACTION})|操作|动手|开始做|照做|(?:把|将(?!来|会|要)).{{3,}}|(?:继续|重新|接着).+)"
    r"|^(?:你|您|请|麻烦|能否|能不能|可以|先|只|再|就|直接)*(?:替我|给我|帮我|你去|请去).{2,}"
    rf"|^(?:你|您|请|麻烦|先|就|再|去)*(?:在|用|从|到).{{1,72}}(?:{_ACTION}|找一下|搜一下)"
    r"|^(?:你|请|先|再|去|就|只)*(?:放大|缩小|找一下|搜一下|查一下|看一下|选一下)"
    r"|^(?:你|请|麻烦|再|先|只|就|直接|接着|帮我|给我|把页面|把网页)*(?:(?:往|向)[上下](?:滑|滚|翻|划)|滚动|滑动|翻页)"
    r"|^(?:please\s+)?(?:open|select|apply|create|move|save|edit|change|send|click|play|scroll)\b",
    re.I,
)
_PROMISE = re.compile(
    r"^(?:好(?:的|嘞)?|明白|收到|可以|没问题|那|接下来|这次|现在)*"
    r"(?:我(?:们|这边)?(?:马上|现在|这就|就|将|会|来|先|立刻|直接|正在|正要|准备|接着|继续|开始|给你|帮你|为你|替你)|"
    r"这就|马上|立刻|正在|现在就|即将|准备开始|稍等一下我|请稍等我)"
    r"|^(?:i(?:'ll| will| am going to|'m going to)|let me|we(?:'ll| will))\s+",
    re.I,
)
_ACK = re.compile(
    r"(?:好(?:的|嘞)?|明白了?|收到|没问题|可以|行|请?稍等(?:一下)?|等我一下|这就来|ok|sure)+",
    re.I,
)
_SPEECH_ONLY = re.compile(
    r"^(?:我(?:们|这边)?|好的|明白|现在|这就|就|先|能|可以|会|来|再|马上|直接|将|为您|为你|给你|替你|帮你)*"
    r"(?:解释|举例|讲|介绍|告诉|分析|说明|回答|描述|说|概括|总结|翻译|建议|推荐|列出|提供)"
)


def _parts(text):
    # Normalize only for classification. The final ASR string is the planner's input.
    for part in _CLAUSES.split(text or ""):
        part = _LEAD.sub("", re.sub(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])", "", part.strip()))
        if part:
            yield part


def smalltalk(text):
    return bool(_SMALLTALK.fullmatch(re.sub(r"[\s，。？！,?!、.]", "", text or "")))


def contact_check(text):
    """A microphone check can be followed by an observation or a separate command."""
    return any(_CONTACT.fullmatch(part) for part in _parts(text)) and not explicit_operation(text)


def keep_running(text):
    """Bare encouragement does not replace a task that is already running."""
    return bool(
        re.fullmatch(
            r"(?:好的?|对|是的?|行|嗯)+|(?:好的?|对|是的?|行|嗯|请|你|那|就)*(?:继续|接着)(?:吧|呀|啊|就好|就行)?"
            r"|(?:你|请|先)*(?:别|不要|不用)(?:停|停下|停止|暂停|取消)(?:继续(?:做|吧|就行)?)?",
            re.sub(r"[\s，。？！,?!、.]", "", text),
        )
    )


def bare_confirmation(text):
    """Return a response to a closed question, without inferring what it authorizes."""
    value = re.sub(r"[\s，。？！,?!、.]", "", text)
    if re.fullmatch(r"(?:好的?|对的?|是的?|没错|可以|行|确认|嗯)+", value):
        return True
    if re.fullmatch(r"(?:不|不是|不对|不行|不要|否|算了|不用了?|别了|不可以)+", value):
        return False
    return None


_COURTEOUS = re.compile(
    r"^(?:你|您|请你?|麻烦|现在|先|能不能|可不可以|能否|能|可以|可否)*"
    r"(?:帮我|给我|为我|替我|请你|麻烦你)(?:先|再|去|直接|把|将)*"
    rf"(?:{_ACTION}|找一下|搜一下|看一下|查一下)(?:一下)?(?:吗|么|嘛)$"
)
_FEEDBACK = re.compile(
    r"(?:啊|唉|哎|嗯|哦|诶|好(?:的|嘞)?|是(?:的|这个|那个|这样)|就是(?:这个|那个|这样)|"
    r"没错|对(?:的|了)?|(?:搜|找|选|点|猜|说|写|理解|听|看)对(?:了|的)?|你(?:搜|找|选|点|说|理解)对了)+"
)


def positive_feedback(text):
    """An acknowledgment cannot grant a new action or cancel ongoing work."""
    clean = re.sub(r"[\s，。！,!、.]", "", text or "")
    return bool(clean and _FEEDBACK.fullmatch(clean))


def _status_clause(part):
    if _PAST.search(part) or progress_query(part):
        return True
    return bool(_STATUS.search(part) and not _COURTEOUS.fullmatch(part))


def _operation_clause(part):
    if (
        _CONTACT.fullmatch(part)
        or _EXPLAIN.search(part)
        or _EXPLAIN_OBJECT.search(part)
        or _NEGATIVE.search(part)
        or re.search(
            r"^(?:如果|假设|假如|你会|你是否|我只是)|能不能做到|这句话|是什么意思|怎么操作|如何操作|的区别|的原理",
            part,
        )
        or _status_clause(part)
    ):
        return False
    return bool(_REQUEST.search(part) or _COURTEOUS.fullmatch(part))


def explicit_operation(text):
    """Classify independent clauses without letting a trailing question erase a request."""
    return any(_operation_clause(part) for part in _parts(text))


def information_only(text):
    """An explanation, prohibition or capability question must not authorize a new action."""
    if not text or status_question(text) or smalltalk(text):
        return True
    if explicit_operation(text):
        return False
    return bool(
        _NEGATIVE.search(text)
        or _QUESTION.search(text)
        or any(
            _CONTACT.fullmatch(part)
            or _EXPLAIN.search(part)
            or _EXPLAIN_OBJECT.search(part)
            or re.match(r"^(?:如果|假如|假设|你会|你可以做|你是否)", part)
            for part in _parts(text)
        )
    )


def promises_action(text):
    for part in _parts(text):
        if (
            _HYPOTHETICAL.search(part)
            or _SPEECH_ONLY.search(part)
            or _EXPLAIN_OBJECT.search(part)
            or _NEGATIVE.search(part)
        ):
            continue
        if _PROMISE.search(part):
            return True
    return False


def needs_action_review(request, response):
    """A plain answer may not substitute for execution, even if it sounds confident."""
    return claims_completion(response) or promises_action(response) or explicit_operation(request)


def reports_current_view(text):
    """Allow perception language only when the caller has actually inspected the view."""
    if not isinstance(text, str) or not text.strip():
        return False
    if re.search(
        r"(?:已|已经|刚刚|成功|帮你|替你|为你|为您).{0,10}(?:打开|创建|发送|提交|点击|输入|删除|关闭|完成|修改|保存|切换|选择)",
        text,
    ):
        return False
    cleaned = re.sub(
        r"(?:我(?:这边)?|在)?(?:现在|目前|当前|刚才)?(?:已经|已|能|可以)?(?:从[^，。]{0,15})?(?:看到|看见|读到|辨认出)(?:了|的|是)?",
        "",
        text,
    )
    cleaned = re.sub(
        r"(?:现在|目前|当前)?(?:画面|窗口|页面|界面|屏幕|列表)(?:中|上|里|内)?(?:显示(?:了|着|的是|出|如下)?|列出(?:了|的是)?|出现(?:了|的是)?)",
        "",
        cleaned,
    )
    return bool(
        cleaned.strip(" ，。") and not promises_action(cleaned) and not claims_completion(cleaned)
    )


def claims_completion(text):
    """An answer can report a fact without claiming that a desktop action was taken."""
    for part in re.split(r"[，。；！\n,;!]|但是|不过", text):
        if not _HYPOTHETICAL.search(part) and _CLAIM.search(part.strip()):
            return True
    return False


def status_question(text):
    if progress_query(text):
        return True
    parts = tuple(_parts(text))
    return any(_status_clause(p) for p in parts) and not any(_operation_clause(p) for p in parts)


def previous_task(runtime, *, age=1800):
    memory = getattr(runtime, "memory", None)
    if memory and callable(getattr(memory, "task", None)):
        row = memory.task(age=age)
        if isinstance(row, dict):
            return row
    return {}


def interrupts_operation(text):
    """Fence clear steering immediately. An uncertain utterance can only pause a step."""
    if smalltalk(text) or status_question(text) or keep_running(text) or side_question(text):
        return False
    if explicit_operation(text):
        return True
    return any(
        not _EXPLAIN.search(part)
        and not _EXPLAIN_OBJECT.search(part)
        and (_NEGATIVE.search(part) or _REVISION.match(part))
        for part in _parts(text)
    )


def side_question(text):
    """A question during execution may refer to the screen without changing the task."""
    if not _ASKS.search(text):
        return False
    for part in _parts(text):
        if (
            _CONTACT.fullmatch(part)
            or _EXPLAIN.search(part)
            or _EXPLAIN_OBJECT.search(part)
            or re.match(r"^(?:假设|如果|假如)", part)
        ):
            continue
        if _NEGATIVE.search(part) or _REVISION.match(part):
            return False
        if _PERCEPTION.search(part):
            continue
        if _REQUEST.search(part) or re.search(r"帮我|给我|替我|麻烦|请你|一下", part):
            return False
    return True


def interruption_kind(text):
    """Only fixed diagnostic labels leave this function, never the utterance."""
    negative = bool(_NEGATIVE.search(text))
    if bare_confirmation(text) is False or (negative and not explicit_operation(text)):
        return "voice_stop"
    if negative or _REVISION.search(text):
        return "speech_correction"
    return "new_intent"


def incomplete_phrase(text):
    """A dangling conjunction or verb prefix alone cannot authorize an operation."""
    clean = (text or "").strip(" 。！？!?…")
    return bool(
        _DANGLING.search(clean)
        and not _NEGATIVE.search(clean)
        and not _REVISION.search(clean)
        and not explicit_operation(clean)
    )


def continuation_piece(text, previous):
    """Only an explicit sequence or an overlapping unfinished qualifier may join a live turn."""
    if not previous or _NEGATIVE.search(text) or _REVISION.search(text) or information_only(text):
        return False
    if _SEQUENCE.match(text.strip()) and explicit_operation(text):
        return True
    clean = text.strip(" 。！？!?…")
    if not incomplete_phrase(clean):
        # A short qualifier can repeat the exact noun at the end of the
        # command, without a fresh imperative of its own.
        if (
            len(clean) <= 32
            and "的" in clean
            and not explicit_operation(clean)
            and not _ACTION_IN_CLAUSE.match(clean)
            and not re.match(r"^(?:我|你|他|她|请|给|帮)", clean)
            and not re.search(r"吗|么|呢|[?？]", text)
        ):
            tail = clean.rsplit("的", 1)[-1]
            return len(tail) >= 2 and tail.isalnum() and previous.strip(" 。！？!?…").endswith(tail)
        return False
    # A deliberately narrow lexical overlap check avoids appending unrelated
    # background speech to the user's goal. A bare conjunction supplies no detail.
    body = _DANGLING.sub("", clean)
    return any(body[i : i + 2].isalnum() and body[i : i + 2] in previous for i in range(len(body) - 1))


def needs_semantic_review(runtime, request, response, *, interrupted=False):
    """Choose whether the planner needs to interpret a turn, never what it should execute."""
    if information_only(request):
        return False
    if interrupted or needs_action_review(request, response):
        return True
    # An ungrounded acknowledgement is not a useful answer. In a recent task
    # context even a reply with no recognizable verb can be a correction.
    parts = tuple(_parts(response))
    return bool(
        not parts
        or all(_ACK.fullmatch(part) for part in parts)
        or getattr(runtime, "busy", False)
        or getattr(runtime, "question", None)
        or previous_task(runtime, age=180)
    )


def requires_execution(runtime, text):
    """Only the user's own request, possibly referring to unfinished work, permits a retry."""
    if not text or status_question(text) or _NEGATIVE.search(text):
        return False
    if _QUESTION.search(text) or conversational(text):
        return False
    if (
        wants_action(text)
        or _DIRECT.search(text)
        or act_on_context(runtime, text)
        or getattr(runtime, "question", None)
    ):
        return True
    prior = previous_task(runtime)
    unfinished = prior.get("uncertain") or prior.get("state") in (
        "failed",
        "interrupted",
        "running",
        "clarify",
    )
    if not unfinished:
        return False
    if _PROMPT.fullmatch(text) and re.search(r"快点|赶紧|继续|接着|再试|操作|执行|做|弄|行动", text):
        return True
    dependent = references(text) or re.search(
        r"他|她|它|那个|这个|前面|上面|最[新近]|第[一二三四五六七八九十\d]", text
    )
    return bool(dependent and _FOLLOW.search(text))
