"""Bound the effects of a spreadsheet instruction using the user's current words.

No values or actions are generated here. The provider proposes the fields; this
module checks scope and provenance before the native adapter sees the proposal.
"""

import re
import unicodedata
from decimal import Decimal

from .contract import contains_key

_DIGITS = "零一二三四五六七八九"
_CN = r"[零〇一二两三四五六七八九十百千万]+"
_ROW = re.compile(rf"第?\s*([0-9]+|{_CN})\s*行(?!为|动|业)|\brow\s*([0-9]+)\b", re.I)
_CELL = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{1,3})([1-9][0-9]{0,6})(?![A-Za-z0-9])")
_COLUMN = re.compile(rf"第?\s*([0-9]+|{_CN}|[a-z]{{1,3}})\s*列|\bcolumn\s+([a-z]{{1,3}}|\d+)\b", re.I)
_TABLE = re.compile(r"工作簿|工作表|电子表格|单元格|表格|Excel|spreadsheet|worksheet", re.I)
_RECORD = re.compile(
    r"(?<!查看)(?<!打开)(?<!历史)(?<!浏览)(?<!选择)(?<!选中)(?<!点击)记录(?!表|本|文件|列表|按钮|页面|窗口|历史|[。!?！]?$)"
    r"|登记|录入|记(?:一下|入|上|下|账)|填写|填入|写(?:上|入|下|到|成)|输入(?!框|法)|键入|记个|放入|填上|填到|填个|填充文字"
    r"|(?:行|列|[A-Za-z]\d+)[, ]*(?:给我|帮我|请)?(?:写|填)(?!色|充颜色)|\b(?:record|enter|write|fill|input|type)\b",
    re.I,
)
_NEW = re.compile(
    r"(?:新建|创建|新开|另建|新做|建(?:个|一)|做一|做个|弄(?:一个|个)|开(?:一个|个|一)新|来(?:一个|个)新|打开.{0,4}(?:新的?|空白)).{0,15}?(?:工作簿|表格|电子表|表(?:[，,。 ]|$)|excel|xlsx|工作表)"
    r"|(?:excel|表格|工作簿).{0,9}(?:新建|新开|新文件)|\b(?:new|create|blank)\b.{0,25}\b(?:spreadsheet|workbook|excel|sheet)\b",
    re.I,
)
_DRAW = re.compile(
    r"绘图|绘制|作图|作画|绘画|画(?:个|几|一|出|点|上|条|幅|成|只|棵|在|好|到|下|些|完|得|的|错|了|张)"
    r"|(?:帮我|给我|请|重|再|来|用表格|直接|手|^)(?:去)?画(?!板|布|面|图软件)"
    r"|填色|上色|涂色|涂成|涂满|填充颜色|(?:方格|像素|单元格|表格|Excel|幻灯片|上面|中|里|上)画"
    r"|(?:格|表格|单元格).{0,8}(?:变成|改为|填充).{0,5}色|\b(?:draw|paint|sketch|color|colour|recolor)\b",
    re.I,
)
_EDIT_ART = re.compile(
    r"(?:擦|清空|删|撤|改|修|调整|添|加|补).{0,18}(?:页|图|线|笔|画|形状|对象|幻灯片)"
    r"|(?:画布|图形|图案|图画|笔迹|线条|幻灯片).{0,15}(?:擦|清空|删|撤|改|修|调整|添|加|补)"
    r"|(?:重画|重绘|撤销|撤回|重来)|\b(?:redraw|undo|erase|clear)\b",
    re.I,
)
_NEG = re.compile(
    r"不要|别再|先别|别画|别新建|禁止|不许|不用|无需|勿|没让|不需要|不想|怎么|如何|为什么|假如|如果|是否|只问|"
    r"假设|举例|解释|复述|原话|上次|刚才说|之前说|昨天说|是什么意思|能不能做到|\b(?:never|don't|without|how to|do not|example)\b",
    re.I,
)
_MONEY = re.compile(
    rf"(?:[¥￥$€]\s*[0-9]|(?:[0-9]|{_CN})\s*(?:块|元|美元|人民币)|应付|待付|收款|付款|账款|记账|金额|费用|欠款|\b(?:amount|payable|owe)\b)",
    re.I,
)
_NUMBERS = re.compile(r"(?<![A-Za-z0-9.])[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?![0-9.])")
_QUOTES = re.compile(
    r"""“[^”]*(?:”|$)|‘[^’]*(?:’|$)|「[^」]*(?:」|$)|『[^』]*(?:』|$)|"[^"]*(?:"|$)|(?<![a-zA-Z])'[^']*(?:'|$)|\x60[^\x60]*(?:\x60|$)"""
)


def _outside(text):
    """Mask user-supplied literal data without losing offsets for address validation."""
    return _QUOTES.sub(lambda m: " " * len(m.group()), text)


_SAFE = {"observe", "clarify", "stop", "answer", "ignore", "finish", "write_row"}
# Reading data from somewhere else or computing across rows is a general multi-step task,
# not the one-row entry fast path. It keeps the normal planner with its own safety checks.
_BEYOND_ENTRY = re.compile(
    r"网页|页面|网站|浏览器|(?:从|把).{0,16}(?:抄|复制|读出|读取|摘录)|抄到|抄进|复制到"
    r"|平均|求和|合计|总和|总价|公式|算出|每行|每一行|多行|逐行|几行"
    r"|\b(?:average|sum|total|formula|browser|web ?page|copy)\b",
    re.I,
)
GUIDE = """本轮是向原工作表登记一行数据。按原话提取数据，不参考以前的值。仅使用 write_row，
row 为从 1 开始的整数行号，column 是起始列（从 1 开始）。values 按列给出普通文字和数字组成的 JSON 数组。
姓名原样保留，金额按数值写入，不添加表头、单位或解释。仅登记，无付款、发送、绘图或另建授权。
不要把行号或口述动词作为单元格值。若缺少可核实的原表或必要信息，明确说明缺口，不得尝试其他写入。"""


def request(turn):
    first = next(
        (
            s
            for k in ("original_request", "text", "transcript", "user_request")
            if isinstance((s := getattr(turn, k, None)), str) and s.strip()
        ),
        "",
    )
    extra = getattr(turn, "speech_additions", ())
    return unicodedata.normalize("NFKC", " ".join([first, *[s for s in extra if isinstance(s, str)]]))


def _number(v):
    if v.isdigit():
        return int(v) if len(v) < 9 else 0
    n = total = group = 0
    for c in v.replace("〇", "零").replace("两", "二"):
        if c in _DIGITS:
            n = 10 * n + _DIGITS.index(c)
        elif c == "万":
            total += (group + n or 1) * 10000
            group = n = 0
        else:
            group += (n or 1) * {"十": 10, "百": 100, "千": 1000}[c]
            n = 0
    return total + group + n


def _col(v):
    if not v.isascii() or v.isdigit():
        return _number(v)
    n = 0
    for c in v.upper():
        n = 26 * n + ord(c) - 64
    return n


def _active(text, pattern):
    for clause in re.split(r"[。；;，,！!\n]", text):
        if not _NEG.search(clause) and pattern.search(clause):
            return True
    return False


def _context(turn):
    target = getattr(turn, "target", None) or {}
    return bool(
        getattr(turn, "row_binding", None)
        or target.get("exe", "").casefold() in ("et.exe", "excel.exe")
        or (
            target.get("exe", "").casefold() == "wps.exe"
            and re.search(r"\.xls[xmb]?|工作簿|表格|\.et\b", target.get("title", ""), re.I)
        )
    )


def _entry(turn, words):
    # "写到 E 列，从 E1 开始" fills a column from data on the sheet: a general edit, not one
    # row recorded from the user's own words, so it must not lock the tools to write_row.
    if _COLUMN.search(words) and not _ROW.search(words):
        return False
    return bool(
        _RECORD.search(words)
        and not _BEYOND_ENTRY.search(words)
        and (_ROW.search(words) or _CELL.search(words))
        and (
            _context(turn)
            or getattr(turn, "row_locked", False)
            or _TABLE.search(words)
            or _MONEY.search(words)
        )
    )


def row_intent(turn):
    return _entry(turn, _outside(request(turn)))


def fast_path(turn):
    """The one-row entry path is in use: the user named the row or cell, the workbook is
    bound, and this turn has not already gone on with the general tools."""
    return bool(
        row_intent(turn) and getattr(turn, "row_binding", None) and not getattr(turn, "row_general", False)
    )


def single_row_goal(turn):
    words = _outside(request(turn))
    return bool(
        _entry(turn, words)
        and not re.search(
            r"保存|发送|发给|支付给|转账|导出|打印|排序|另存|下一行|第二步|接着|再(?:帮|把|给|去|点|打开|写|填)|然后(?:再|把|将|请|发|打|去|存|写|填)|\b(?:save|send|print|export|sort)\b",
            words,
            re.I,
        )
    )


def _record_scope(turn, words):
    return _entry(turn, words) or bool(
        _RECORD.search(words)
        and not _BEYOND_ENTRY.search(words)
        and _MONEY.search(words)
        and (_context(turn) or _TABLE.search(words) or re.search("记账|登记|记录|账本", words))
    )


def is_record(turn):
    return _record_scope(turn, _outside(request(turn)))


def _creation(words):
    """Only an explicit creation *before* data entry can authorize a new document."""
    instruction = words[: match.start()] if (match := _RECORD.search(words)) else words
    for clause in re.finditer(r"[^。；;，,！!\n]+", instruction):
        m = _NEW.search(clause[0])
        if m and not _NEG.search(clause[0]):
            return clause.start() + m.end()
    return 0


def _new_binding(turn):
    """A suite can reuse an existing window for a different spreadsheet."""
    proof = getattr(turn, "workbook_receipt", None) or {}
    sheet = getattr(getattr(turn, "row_binding", None), "sheet", None)
    win = getattr(turn, "target", None) or {}
    return bool(
        sheet
        and proof.get("file")
        and (proof.get("hwnd"), proof.get("pid"))
        == (sheet.root, sheet.pid)
        == (win.get("hwnd"), win.get("pid"))
        and str(sheet.file).replace("\\", "/").rsplit("/", 1)[-1].casefold() == proof["file"].casefold()
    )


def allowed(turn, name):
    words = _outside(request(turn))
    data = _record_scope(turn, words)
    if name == "new_workbook":
        return bool(_creation(words) and not getattr(turn, "workbook_sent", False))
    if name == "write_row":
        return bool(
            _entry(turn, words)
            and _active(words, _RECORD)
            and getattr(turn, "row_binding", None)
            and not getattr(turn, "_row_started", False)
            and (not _creation(words) or _new_binding(turn))
        )
    if name in ("draw_path", "paint_sheet", "excel_art"):
        if data:
            return False
        instruction = words[: match.start()] if (match := _RECORD.search(words)) else words
        if name == "draw_path":
            return _active(instruction, _DRAW) or _active(instruction, _EDIT_ART)
        return _active(instruction, _DRAW) and (name != "excel_art" or _active(instruction, _NEW))
    if data:
        if _context(turn) and not fast_path(turn):
            # Inside a spreadsheet the general tools (name box, write_text with their overwrite
            # and formula checks) make the entry when the one-row path is not usable: no row
            # was named, or the workbook could not be bound. Locked to write_row, "在表格里记一下
            # 张三 300 元" could only ask back. Elsewhere bookkeeping words stay locked: they
            # must not be typed into a chat or a form.
            return True
        return name in _SAFE
    return True


def _without_addresses(words, row, col, width):
    outside = _outside(words)
    row_refs = list(_ROW.finditer(outside))
    cell_refs = list(_CELL.finditer(outside))
    col_refs = list(_COLUMN.finditer(outside))
    rows = {_number(m[1] or m[2]) for m in row_refs} | {int(m[2]) for m in cell_refs}
    if rows != {row}:
        raise ValueError("行号与本轮要求不一致或有多个行号。")
    # When the user names multiple cells their order is significant.
    columns = [(m.start(), _col(m[1] or m[2])) for m in col_refs]
    columns.extend((m.start(), _col(m[1])) for m in cell_refs)
    ordered = [v for _, v in sorted(columns)]
    if (ordered or [1])[0] != col or (len(ordered) > 1 and ordered != list(range(col, col + width))):
        raise ValueError("起始列或写入范围与本轮要求不一致。")
    content = list(words)
    for m in (*row_refs, *col_refs, *cell_refs):
        content[m.start() : m.end()] = " " * (m.end() - m.start())
    return "".join(content)


# What may remain between literal fields in a spoken payment record. Never
# drop an unmatched part of the payload in order to infer someone's name.
_CONNECTOR = re.compile(
    r"(?:[\s,。:、;!！.，；：]|我想|我要|请你|你|请|麻烦|帮忙|帮我|给我|替我|给|一下|一笔|一条|"
    r"先|还要|然后|接下来|再|以及|并且|和|分别|依次|把|将|在|到|第|从|开始|起|当前|这个|这张|"
    r"原表|这份|的|里面|里|中|上|下|按列|这一笔|呃|嗯|啊|吧|了|就|只|"
    r"工作簿|工作表|电子表格|表格|单元格|WPS|Excel|记录|登记|录入|记账|记入|记上|记下|写入|"
    r"写上|写到|写下|写|填写|填入|填上|填到|填|输入|键入|放入|记|"
    r"收款人|付款人|客户名称|客户|姓名|名字|名称|人名|人员|对方|员工|同事|商品|项目|金额|"
    r"应付款|付款|支付|应付|待付|要付|需付|付给|付|应收|收款|欠款|欠|费用|公司|"
    r"人民币|美元|元整|块钱|元钱|元|块|钱|¥|￥|€|\$|合计|总计|一共|共计|是|为|要|"
    r"\b(?:please|in|into|to|and|then|the|at|record|input|fill|write|put|enter|amount|name|"
    r"payable|is|owe|dollars|yuan|rmb|from|column|starting|worksheet|workbook|spreadsheet)\b)",
    re.I,
)
_REVOKED = re.compile(
    r"(?:别|不要|取消|禁止|不许|停止|不必|不要再|勿|无需|不要给我|没有让你|没让你)(?:再|帮我|给我)?"
    r"(?:写|填|录入|输入|记|登记|操作)|取消任务|暂停|停止|算了|先等等|等一下|"
    r"假如|假设|只问|举例|复述|转述|解释|上次说|之前说|刚才说|昨天说|例如|比如|\b(?:do not|never|cancel|stop|if)\b",
    re.I,
)
_NOT_EXTERNAL = re.compile(
    r"(?:不(?:要|必|用|需要|允许|许)|别|无需|禁止|勿)(?:再|实际|真的|去|真|给我)*"
    r"(?:转账|汇款|付款|支付|打款|发送(?:消息)?|发消息|新建(?:工作簿|表格|文件)?|另建(?:工作簿|表格|文件)?|绘图|画图|保存)"
)


def _value_spans(content, values):
    """Align fields in the given order. Compare numbers as whole decimal tokens."""
    price = bool(_MONEY.search(_outside(content)))
    if price and not any(type(v) in (int, float) for v in values):
        raise ValueError("登记金额必须作为数字，不能用整句文字代替。")
    quotes = list(_QUOTES.finditer(content))

    def quoted(start, end):
        return next((m for m in quotes if m.start() <= start and end <= m.end()), None)

    cursor = 0
    gaps = []
    for idx, value in enumerate(values):
        if isinstance(value, str):
            part = unicodedata.normalize("NFKC", value)
            start = content.find(part, cursor)
            end = start + len(part)
            quote = quoted(start, end)
            if quote:
                if quote.group()[1:-1] != part:
                    raise ValueError("不能截断引号中的单元格文字。")
                start, end = quote.span()
            elif price and (
                re.search(r"[,，;；。]|然后|应付|要付|给我", part)
                or _CONNECTOR.fullmatch(part)
                or _RECORD.search(part)
                or _MONEY.search(part)
            ):
                raise ValueError("请仅填写用户指定的字段，不能把口述动词或金额写入姓名。")
        else:
            amount = Decimal(str(value))
            candidates = [
                (m.start(), m.end())
                for m in _NUMBERS.finditer(content)
                if m.start() >= cursor
                and not quoted(*m.span())
                and Decimal(m[0].replace(",", "")) == amount
            ]
            if price:
                candidates.extend(
                    m.span()
                    for m in re.finditer(rf"{_CN}(?=\s*(?:元|块|美元))", content)
                    if m.start() >= cursor and not quoted(*m.span()) and _number(m[0]) == amount
                )
            start, end = min(candidates, default=(-1, -1))
        if start < cursor:
            raise ValueError("拟写入的文字、金额或顺序不符合本轮原话。")
        gap = content[cursor:start]
        if idx and not gap and isinstance(value, str) and isinstance(values[idx - 1], str):
            raise ValueError("不能随意拆分一个字段为多列。")
        gaps.append(gap)
        cursor = end
    gaps.append(content[cursor:])
    if any(_NUMBERS.search(gap) or _QUOTES.search(gap) for gap in gaps):
        raise ValueError("还有未核对的数字或引号中的字段，未写入。")
    if (price or any(type(v) in (int, float) for v in values)) and any(
        _CONNECTOR.sub("", gap) for gap in gaps
    ):
        raise ValueError("姓名、金额或其他部分与原话不完整匹配，未写入。")


def check(turn, name, args):
    if not allowed(turn, name):
        raise ValueError("本轮未授权这项操作。登记不能用绘图、新建、按键或发送代替。")
    if name != "write_row":
        return
    from .sheet_values import validate

    row, col, values = validate(args)
    words = request(turn)
    outside = _outside(words)
    if contains_key(words) or _REVOKED.search(outside) or not _active(outside, _RECORD):
        raise ValueError("本轮没有可确定的写入授权。")
    if pos := _creation(outside):
        # Never use the name of a new workbook as a source of user data.
        words = words[pos:]
    words = list(words)
    for m in _NOT_EXTERNAL.finditer(_outside("".join(words))):
        words[m.start() : m.end()] = " " * (m.end() - m.start())
    content = _without_addresses("".join(words), row, col, len(values))
    _value_spans(content, values)


def verified(turn, args):
    proof = getattr(turn, "row_receipt", None) or {}
    win = getattr(turn, "target", None) or {}
    return bool(
        win.get("hwnd")
        and win.get("pid")
        and (
            proof.get("hwnd"),
            proof.get("pid"),
            proof.get("row"),
            proof.get("column"),
            proof.get("count"),
        )
        == (win["hwnd"], win["pid"], args["row"], args["column"], len(args["values"]))
        and getattr(turn, "row_revision", None) == getattr(turn, "speech_revision", 0)
        and not turn.pending_change
        and not turn.uncertain
    )
