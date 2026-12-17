"""Short task history shared by typing, local speech and realtime speech.

Keep user requests, replies, attempt names and independently checked facts
separate. A record cannot dispatch actions or supply coordinates or ids.
"""

import json
import os
import re
import time
import unicodedata
from collections import deque

from .contract import contains_key
from .diagnostics import _ACTIONS, _ROUTES

RELATIONS = ("new", "continue", "correct", "undo", "question")
_EFFECTS = frozenset(
    ("confirmed", "dispatched", "unconfirmed", "failed", "aborted", "refused", "invalid")
)
_STATES = {
    "desktop",
    "done",
    "completed",
    "running",
    "failed",
    "interrupted",
    "answer",
    "stop",
    "clarify",
    "ignore",
    "select",
    "rename",
}
_OMITTED = "未保留回复原文"
_CATEGORIES = _ROUTES | {"status"}
_PRIVATE = re.compile(
    r"密码|口令|验证码|密钥|银行卡|身份证|登录|支付|私信|账号|手机号|发消息给|发送给|"
    r"私钥|令牌|动态码|安全码|授权码|联系方式|联系人|通讯录|通信录|收件人|发件人|"
    r"微信号|电话号码|邮箱|邮件|短信|消息|私聊|群聊|聊天记录|发给|转发给|发一条|"
    r"(?:给|向|跟|和)(?!我).{1,18}(?:发送|发个|发条|发[:：]|说[:：]|说一声|说一下|聊天|回复)|"
    r"(?i:bearer |cookie|api.?key|token[=:]|password|credentia[l]|[a-z]:[\\/])|"
    r"(?i:passphrase|passcode|access[ _-]?token|authorization|secret[ _-]?key|"
    r"private[ _-]?key|(?:token|secret|pin|otp)\s*[:=]|\b(?:contact|recipient|message|email)s?\b)|"
    r"[A-Za-z0-9_-]{32,}|@[\w.-]+|(?:\d[\s().+,/_-]*){8,}|[零〇一二三四五六七八九幺]{8,}"
)
_URL = re.compile(
    r"[a-z][a-z0-9+.-]{0,20}://|www\.|mailto:|(?:\d{1,3}\.){3}\d{1,3}|"
    r"(?:[a-z0-9_-]{1,63}\.)+(?!(?:exe|xlsx?|docx?|pptx?|pdf|csv|txt|md|png|jpe?g)(?![a-z0-9]))"
    r"(?:[a-z]{2,63}|xn--[a-z0-9-]+)(?!\.?[a-z0-9_-])|"
    r"[\u3400-\u9fff]{1,63}\.(?:中国|网络|公司|网址|在线|com|cn|net|org)",
    re.I,
)
_REF = re.compile(
    r"刚才|刚刚|之前|上次|上一[个次条步]|上面|前面|还记得|接着|继续|刚做|刚说|那[个张份次条]|这个|它|他的|她的|前一个|后一个|下来呢|结果呢|后来呢|还是|又失败|没成功|没做完|做过什么|刚打开|同样|照着|按原来|换个办法|重试|再试|再来|重新|调整|这次|那就|下一个|回到|换成|改成|改用"
)
_EDIT = re.compile(
    r"^(?:好[的吧]?[,， ]*|那就|请|帮我|给我|你|就|把它|那个|麻烦|我想|我要|改为)*"
    r"(?:第[零一二三四五六七八九十两\d]+[个张份条步项种部页]?|上一个|下一个|另一个|前者|后者|继续|接着|回去|返回|再[试来换画做]|重[新试画]|改[为成下用大]|改一下|换|调整|只[要用选]|"
    r"选[中第]|放大|缩小|换成|这次|这张|把刚|不是这个|不要这个|再简单|再大|再小|左边|右边|红色|绿色|蓝色|加上|去掉|少一点|多一点|大一点|小一点|刚才那个)"
)


def correction(text):
    return bool(
        _EDIT.search(text.strip()) and not re.search(r"吗|[?？]|为什么|怎么回事|能否解释", text)
    )


def references(text):
    return bool(
        correction(text)
        or _bare_reference(text)
        or _REF.search(text)
        or re.search(
            r"(?:他|她|它)(?:的|最新|刚发|最近)|日期最新|按(?:发布)?日期|(?:那|赶紧|快)你?(?:就|给我)?(?:打开|点开|播放)|看一下(?:他|她|它)",
            text,
        )
    )


def _bare_reference(text):
    normal = re.sub(r"[\s，。！？、,.!?]", "", text)
    return bool(
        re.fullmatch(
            r"(?:嗯|那|你|先|请|麻烦|赶紧|快点|给我|帮我|就|再|继续|直接|现在|去)*"
            r"(?:打开|点开|点击|播放|执行|放出来|换一个|试一下|试一次|看看|继续|接着做|往下|做下去|"
            r"重试|再试|继续执行|接着来|换个办法|换种方法|处理剩下的|剩下的|继续做|resume|continue|retry)"
            r"(?:它|这个|那个|啊|呀|吧|呢|啦|下|一下|你在等我干啥|还等什么|还等啥|别等了)*",
            normal,
            re.I,
        )
    )


def _safe(s, limit):
    if not isinstance(s, str):
        return ""
    # Check the entire input, including any tail beyond the display limit.
    # Spaced Chinese ASR and full-width punctuation must not bypass the filter.
    folded = unicodedata.normalize("NFKC", s)
    folded = re.sub(
        r"[\u200b-\u200d\u2060\ufeff]|(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])", "", folded
    )
    if (
        contains_key(s)
        or _PRIVATE.search(s)
        or (folded != s and (contains_key(folded) or _PRIVATE.search(folded)))
        or _URL.search(folded)
    ):
        return ""
    return " ".join(s.split())[:limit]


def _short_text(value, limit):
    # Discard an overlong condition rather than truncating a possible negation.
    if not isinstance(value, str) or not value.isprintable() or len(value) > limit:
        return ""
    return _safe(value, limit)


def _phrases(values, limit=100, count=6):
    if not isinstance(values, (list, tuple)):
        return []
    return list(dict.fromkeys(s for v in values[:count] if (s := _short_text(v, limit))))


def _tools(values):
    if not isinstance(values, (tuple, list)):
        return []
    return [s for s in values if isinstance(s, str) and s in _ACTIONS][-8:]


def _effects(values):
    """Keep only known method names and outcomes, never the controller's payload."""
    if not isinstance(values, (tuple, list)):
        return []
    return [
        {"tool": event["tool"], "effect": event["effect"]}
        for event in values[-16:]
        if isinstance(event, dict)
        and isinstance(event.get("tool"), str)
        and event["tool"] in _ACTIONS
        and isinstance(event.get("effect"), str)
        and event["effect"] in _EFFECTS
    ]


def _record(data):
    """Rebuild from allowlisted fields on both ingestion and DPAPI migration."""
    request = _safe(data.get("request"), 500)
    status = data.get("state")
    if not request or not isinstance(status, str) or status not in _STATES:
        return None
    reply = _safe(data.get("result"), 360)
    omitted = not reply or reply == _OMITTED
    supplied = data.get("verified_facts")
    # Keep the most recent distinct read-backs, preserving their order.
    facts = []
    if isinstance(supplied, (list, tuple)):
        facts = _phrases(supplied[-32:][::-1], limit=140, count=32)[:6][::-1]
    category = data.get("type", "")
    row = {
        "at": data["at"],
        "request": request,
        "result": reply or _OMITTED,
        "state": status,
        "type": category if isinstance(category, str) and category in _CATEGORIES else "",
        "app": "" if omitted else _safe(data.get("app"), 45),
        "steps": _tools(data.get("steps")),
        "uncertain": bool(data.get("uncertain"))
        or (omitted and (not facts or status not in ("desktop", "done", "completed"))),
    }
    if data.get("relation") in RELATIONS:
        row["relation"] = data["relation"]
    if failed := _tools(data.get("failed_steps")):
        row["failed_steps"] = failed
    if effects := _effects(data.get("effects")):
        row["effects"] = effects
    # Only controller facts can carry verification. Tool names and an omitted
    # model explanation are not proof, even when the terminal state is desktop.
    if facts:
        row["verified_facts"] = facts
    if omitted:
        return row
    if status not in ("answer", "stop", "clarify", "ignore"):
        if (objective := _safe(data.get("goal"), 500)) and objective != request:
            row["goal"] = objective
        if conditions := _phrases(data.get("criteria")):
            row["criteria"] = conditions
        if pending := _short_text(data.get("remaining"), 140):
            row["remaining"] = pending
    launch = data.get("launch")
    if isinstance(launch, dict) and launch.get("via") in ("desktop", "direct"):
        if name := _safe(launch.get("name"), 72):
            row["launch"] = {"name": name, "via": launch["via"]}
    return row


def _terms(text):
    s = re.sub(
        r"帮我|我要|给我|一下|打开|点击|把|请|什么|如何|这个|那个|我们|能不能|能否|你能|\W",
        "",
        text.lower(),
    )
    return {s[i : i + 2] for i in range(len(s) - 1)}


class TaskMemory:
    limit = 20
    age = 7 * 86400

    def __init__(self, path=None):
        self.path = path
        self.records = deque(maxlen=self.limit)
        self.failed = False
        self.epoch = 0
        # In-memory boundary only. An omitted private turn must not turn a
        # later "continue" into a reference to a different, older task.
        self._context_limit = self.limit
        if path is not None:
            self.load()

    def load(self):
        import win32crypt

        if not self.path.is_file():
            return
        try:
            raw = win32crypt.CryptUnprotectData(self.path.read_bytes(), None, None, None, 1)[1]
            rows = json.loads(raw)
            if not isinstance(rows, list):
                raise ValueError("历史记录格式无效")
            now = time.time()
            self.records.clear()
            for data in rows[-self.limit :]:
                stamp = data.get("at") if isinstance(data, dict) else None
                if type(stamp) not in (float, int) or not now - self.age <= stamp <= now:
                    continue
                if row := _record(data):
                    self.records.append(row)
            if list(self.records) != rows:
                self.save()
        except Exception:
            self.failed = True

    def save(self):
        if self.path is None:
            return
        import win32crypt

        try:
            self.path.parent.mkdir(exist_ok=True, parents=True)
            if self.path.parent.is_symlink():
                raise OSError
            raw = json.dumps(list(self.records), ensure_ascii=False).encode("utf8")
            encrypted = win32crypt.CryptProtectData(raw, "Galf Desk recent tasks", None, None, None, 1)
            tmp = self.path.with_suffix(".dpapi.tmp")
            tmp.write_bytes(encrypted)
            os.replace(tmp, self.path)
            self.failed = False
        except Exception:
            self.failed = True

    def clear(self):
        self.epoch += 1
        self.records.clear()
        self._context_limit = self.limit
        self.save()

    def remember(
        self,
        text,
        result,
        status,
        *,
        steps=(),
        category="",
        app="",
        uncertain=False,
        goal="",
        launch=None,
        criteria=(),
        relation="",
        remaining="",
        failed_steps=(),
        verified_facts=(),
        effects=(),
    ):
        row = _record(
            {
                "at": time.time(),
                "request": text,
                "result": result,
                "state": status,
                "type": category,
                "app": app,
                "steps": steps,
                "uncertain": uncertain,
                "goal": goal,
                "launch": launch,
                "criteria": criteria,
                "relation": relation,
                "remaining": remaining,
                "failed_steps": failed_steps,
                "verified_facts": verified_facts,
                "effects": effects,
            }
        )
        if not row:
            if isinstance(text, str) and text.strip() and not _safe(text, 500):
                self._context_limit = 0
            return
        if (
            self.records
            and self._context_limit
            and self.records[-1] == {**row, "at": self.records[-1]["at"]}
            and row["at"] - self.records[-1]["at"] < 1.5
        ):
            return
        self.records.append(row)
        self._context_limit = min(self.limit, self._context_limit + 1)
        self.save()

    def recent(self):
        now = time.time()
        return [row for row in self.records if 0 <= now - row["at"] <= self.age]

    def context_rows(self):
        """Visible context since the last privacy boundary; never persist that boundary."""
        return self.recent()[-self._context_limit :] if self._context_limit else []

    def task_brief(self, text="", *, relation="", age=1800):
        """Rebuild a read-only summary on demand, without extending any record's lifetime."""
        from .task_summary import summarize

        now = time.time()
        rows = [row for row in self.context_rows() if age is None or now - row["at"] <= age]
        return summarize(rows, text, relation)

    def task(self, *, age=None):
        for row in reversed(self.context_rows()):
            if age and time.time() - row["at"] > age:
                return None
            if row["state"] != "answer" and row.get("relation") != "question":
                return row
        return None

    def task_anchor(self, *, age=1800):
        """Keep a self-contained goal across chat, questions and brief retry prompts."""
        for row in reversed(self.context_rows()):
            if age and time.time() - row["at"] > age:
                break
            if row["state"] in ("answer", "clarify", "ignore") or row.get("relation") == "question":
                continue
            if row.get("goal") or not _bare_reference(row["request"]):
                return row
        return None

    def related(self, text):
        if not _safe(text, 500):
            return []
        rows = self.context_rows()
        if not rows:
            return []
        if re.fullmatch(r"(你好|早上好|在吗|嗨|你是谁|谢谢)[。！!？? ]*", text):
            return []
        recent = references(text)
        key = _terms(text)
        matches = [r for r in rows if len(key & _terms(r["request"])) >= 2]
        if not recent and not matches:
            return []
        picked = matches[-2:]
        if recent:
            anchor = self.task_anchor(age=None)
            if anchor and anchor not in picked:
                picked.append(anchor)
            picked.extend(rows[-3:])
        ordered = [r for r in rows if r in picked][-5:]
        result = [{k: v for k, v in row.items() if k not in ("at", "effects") and v} for row in ordered]
        if result and recent and (brief := self.task_brief(text)):
            result[-1]["task_context"] = brief
        return result
