"""Resolve explicit page labels, independently of browser chrome and toolbar controls."""

import re
import unicodedata

from .desktop import RISK

_SELECTABLE = {
    "button",
    "hyperlink",
    "tabitem",
    "radiobutton",
    "checkbox",
    "menuitem",
    "listitem",
    "splitbutton",
    "treeitem",
}
_PAGE = re.compile(
    r"^(?:请|帮我|麻烦|给我|在|用|把|将|到|这个|当前|我的|的|\s)*"
    r"(?P<app>chrome|谷歌浏览器|edge|微软浏览器|浏览器|网页|页面)"
    r"(?:里|上|内|中|的|面|网页|页面|帮我|给我|\s)*",
    re.I,
)


def normalize(label):
    return (
        re.sub(r"\s+", "", unicodedata.normalize("NFKC", label)).casefold().strip("。.!！“”‘’「」\"'")
    )


def web_request(text, bound=False):
    """Only exact, single targets. Complex instructions stay with the planner."""
    match = _PAGE.match(text)
    if not match and not bound:
        return None
    app = match["app"].casefold() if match else ""
    if app in ("网页", "页面"):
        app = "浏览器"
    command = text[match.end() :] if match else text
    if re.search(
        r"还是|或者|然后|之后|同时|并且|再点|先点|不要|不点|不能|不准|不用|别|如果|是否|怎么|为什么|[?？]",
        command,
    ):
        return None
    click = re.fullmatch(
        r"(?:点击|点开|点一下|单击|按一下|点按|点)(?:一下)?\s*(.+?)\s*(?:这个按钮|那个按钮|按钮|这个链接|链接)?[吧啊]?",
        command,
    )
    if click:
        label = re.sub(r"^(?:当前|这个)?(?:网页|页面)(?:中|上)?的", "", click[1]).strip(" “”「」'\"")
        if (
            not label
            or len(label) > 64
            or RISK.search(label)
            or re.search(
                r"最大化|还原窗口|最小化|缩放|放大|缩小|，|,|并|输入|打开|新标签|地址栏|第.个|一下",
                label,
            )
        ):
            return None
        return "page_click", label, app
    write = re.fullmatch(
        r"(?:在|把|往)?(?:当前|这个|页面上|网页里)?(?:的)?(?:搜索框|输入框|文本框)(?:里|中|内|的内容)?(?:改成|改为|填入|输入|替换为|填写)\s*(.{1,240})",
        command,
    )
    if write and not re.search("回车|提交|点击|搜索一下|执行|并|再按|再搜|[，,]", write[1]):
        return "page_fill", write[1].strip(" “”「」"), app
    return None


def locate(items, operation, label):
    if operation == "page_fill":
        found = [i for i, e in items.items() if e.get("in_document") and e["role"] == "edit"]
    else:
        key = normalize(label)
        found = [
            i
            for i, e in items.items()
            if e.get("in_document") and e["role"] in _SELECTABLE and normalize(e["name"]) == key
        ]
    if len(found) > 1:
        raise ValueError("页面上有多个匹配控件，需要按周围文字区分位置")
    return found[0] if found else None


def identifier(control):
    return control.get("runtime_id") or (
        control["role"],
        control["name"],
        control.get("parent"),
        control["x"],
        control["y"],
    )


def page_shape(items):
    """Ignore address bar, tabs, tooltips, hover, clocks, and transient ids."""
    return frozenset(
        (e["role"], normalize(e["name"]))
        for e in items.values()
        if e.get("in_document") and e["role"] in _SELECTABLE - {"listitem", "treeitem"}
    )
