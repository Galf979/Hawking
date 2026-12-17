"""An optional one-step semantic prediction. An earlier ID is never reused."""

import re
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from .decision_flow import record

GUIDE = """
如果用户要求连续导航，并说出了下一步要点开的标签、链接或网页导航按钮全名，请在选择第一步的同一份 JSON
顶层另附 next_visible={"role":"button","label":"下一步原话中的完整名称"}，role 按实际对象取 button、tabitem 或 hyperlink。
必须写明 remaining。仅在新画面出现唯一同名控件时才会使用它。
只在原话授权这一步时给出，不得预测坐标、编号、输入、提交或删除。结果需另行查看。"""
_RISK = re.compile(
    r"不|没|别|禁止|取消|仅|只看|询问|如果|[？?]|提交|发送|发给|支付|确认|购买|删除|授权|登录|退出|注销|付款|清空|下载|订阅|同意|上传|共享|安装|转账|关闭|重置"
    r"|\b(?:if|only|without|not|send|delete|confirm|pay|buy|download|sign|logout|submit|install|remove)\b",
    re.I,
)


@dataclass(frozen=True)
class Candidate:
    revision: int
    generation: int
    bound: tuple
    label: str
    role: str
    created: float


def _named_navigation(command, reply):
    """Some models name the exact next target in remaining instead of next_visible.

    A candidate is still independently required to match the latest user's explicit
    sequential request, a real page transition, and exactly one live accessible button.
    """
    remaining = command.get("remaining")
    if not isinstance(remaining, str) or _RISK.search(remaining):
        return None
    changes = (reply.get("observation") or {}).get("changes") or {}
    labels = [
        name.removeprefix("button · ")
        for name in changes.get("controls_added", ())
        if isinstance(name, str) and name.startswith("button · ")
    ]
    matching = [
        label
        for label in labels
        if re.match(
            r'^(?:再|然后|接着|请)*(?:点击|打开|进入|点开)[「『“‘"\s]*'
            + re.escape(label)
            + r'(?:[」』”’"。，,！!\s]|并|后|再|$)',
            remaining,
        )
    ]
    if len(matching) == 1:
        return {"role": "button", "label": matching[0]}
    return None


def propose(turn, command, reply, revision):
    hint = command.get("next_visible")
    if hint is None and command.get("name") in ("click_control", "click_point"):
        hint = _named_navigation(command, reply)
    if (
        not isinstance(hint, dict)
        or set(hint) != {"label", "role"}
        or command.get("name")
        not in (
            "focus_window",
            "present_window",
            "web_open",
            "web_search",
            "scroll",
            "click_control",
            "click_point",
        )
        or not reply.get("ok")
        or reply.get("verified") is False
        or not command.get("remaining")
        or command.get("atomic")
        or command.get("followup")
        or not turn.target
        or turn.result
        or turn.speech_revision != revision
        or command.get("relation", "new") not in ("new", "continue")
        or turn.pending_change
        or turn.uncertain
        or turn.control.restrict
        or turn.control.need_visual
    ):
        return None
    if (
        command["name"] == "scroll"
        and (getattr(turn, "scroll_receipt", None) or {}).get("state") != "moved"
    ):
        return None
    label, role = hint["label"], hint["role"]
    if (
        role not in ("tabitem", "hyperlink", "button")
        or not isinstance(label, str)
        or not 2 <= len(label) <= 50
    ):
        return None
    if role == "button" or command["name"] in ("click_point", "click_control"):
        changes = (reply.get("observation") or {}).get("changes") or {}
        if (
            not isinstance(command.get("remaining"), str)
            or label not in command["remaining"]
            or f"{role} · {label}" not in changes.get("controls_added", ())
            or not (changes.get("controls_removed") or changes.get("page_title"))
        ):
            return None
    latest = (getattr(turn, "speech_additions", ()) or (turn.text or getattr(turn, "transcript", ""),))[
        -1
    ]
    if (
        not latest
        or _RISK.search(latest)
        or not label.isprintable()
        or label not in latest
        or (
            role == "button"
            and not re.search(
                r'(?:然后|再|接着|随后|并|之后)(?:请|再)?(?:点击|打开|进入|点开)[「『“‘"\s]*'
                + re.escape(label)
                + r'(?:[」』”’"。，,！!\s]|$)',
                latest,
            )
        )
        or not re.search(
            r'(?:点开|切到|打开|点击|切换到|进入|选中|open |select |click )[「『“‘"\s]*'
            + re.escape(label),
            latest,
            re.I,
        )
    ):
        return None
    record(turn, "candidates")
    return Candidate(
        revision,
        turn.generation,
        tuple(turn.target.get(k) for k in ("hwnd", "pid", "title")),
        label,
        role,
        time.perf_counter(),
    )


def _safe_link(item):
    try:
        document, target = (urlsplit(item[k]) for k in ("expected_document", "expected_href"))
        return (
            item.get("in_document")
            and item.get("public_target")
            and document.scheme == target.scheme == "https"
            and target.hostname
            and document.netloc == target.netloc
            and not target.username
            and not target.password
            and not target.query
            and not target.fragment
            and not _RISK.search(target.path)
        )
    except (KeyError, TypeError, AttributeError, ValueError):
        return False


def resolve(turn, hint, tools, scope):
    """Only a unique live node can become a proposal for the normal guarded dispatcher."""
    turn.check()
    if (
        scope != "window"
        or "click_control" not in tools
        or not turn.target
        or turn.result
        or turn.generation != hint.generation
        or turn.speech_revision != hint.revision
        or time.perf_counter() - hint.created > 1.15
        or tuple(turn.target.get(k) for k in ("hwnd", "pid", "title")) != hint.bound
        or turn.runtime.io.target != hint.bound[0]
        or turn.allowed(hint.bound[0]) != turn.target
        or getattr(turn.runtime, "hold_until", 0) > time.monotonic()
        or turn.pending_change
        or turn.uncertain
        or turn.control.restrict
        or turn.presentation_pending
        or getattr(turn, "read_next", None)
    ):
        return None
    matches = [(idx, e) for idx, e in turn.elements.items() if e.get("name") == hint.label]
    if len(matches) != 1:
        return None
    idx, item = matches[0]
    if (
        item.get("role") != hint.role
        or not item.get("runtime_id")
        or item.get("selected")
        or item.get("wecom")
        or (hint.role == "button" and not item.get("in_document"))
        or (hint.role == "hyperlink" and not _safe_link(item))
        or not any(
            n.get("id") == idx and n.get("name") == hint.label and n.get("role") == hint.role
            for n in turn.snapshot.get("controls", [])
        )
    ):
        return None
    record(turn, "matched")
    return {"name": "click_control", "arguments": {"id": idx}, "completion": "continue"}
