"""Only user-supplied synthetic text and in-memory bindings. No UI or credentials."""

from types import SimpleNamespace as NS

import pytest

from galfdesk import sheet_scope as scope


def turn(text="", **kwargs):
    base = dict(
        text=text,
        target={"hwnd": 12, "pid": 7, "exe": "et.exe"},
        row_binding=True,
        speech_revision=0,
        uncertain=set(),
        pending_change=None,
    )
    return NS(**{**base, **kwargs})


def row(t, values, n=1, c=1):
    scope.check(t, "write_row", {"row": n, "column": c, "values": values})


@pytest.mark.parametrize(
    ("text", "values", "n", "c"),
    [
        ("第一行给我记录一下，林夕，然后要付50块钱。", ["林夕", 50], 1, 1),
        ("在表格的第二行，从 B 列开始输入白杨，应付款 28.5 元。", ["白杨", 28.5], 2, 2),
        ("在A1写甲，B1写金额50元", ["甲", 50], 1, 1),
        ("在第十二行登记客户顾青，金额 1,210.50 元", ["顾青", 1210.5], 12, 1),
        ("在第六行登记，周宁，应付一百二十元", ["周宁", 120], 6, 1),
        ("在第3行第4列填入金额67元", [67], 3, 4),
        ("第一行输入「不要画图」，金额９８元", ["不要画图", 98], 1, 1),
        ("第一行记录“B20”", ["B20"], 1, 1),
        ("Write row 4 column AA, Lina, amount 250", ["Lina", 250], 4, 27),
        ("第5行写入“新建表格”和“发送消息”", ["新建表格", "发送消息"], 5, 1),
    ],
)
def test_bound_current_values(text, values, n, c):
    t = turn(text)
    assert scope.row_intent(t)
    row(t, values, n, c)
    assert not scope.allowed(t, "paint_sheet")
    assert not scope.allowed(t, "new_workbook")


@pytest.mark.parametrize(
    "values",
    [
        [50],
        ["林夕"],
        ["林夕", "50"],
        ["林", 50],
        ["夕", 50],
        ["林", "夕", 50],
        ["林夕", 500],
        ["林夕", 5],
        [50, "林夕"],
        ["林夕", 50, 50],
        ["林夕", 1],
        ["任意名字", 50],
        ["记录", 50],
        ["林夕", "然后", 50],
        ["林夕，然后要付", 50],
    ],
)
def test_wrong_partial_and_reordered_amounts(values):
    t = turn("第一行给我记录一下，林夕，然后要付50块钱。")
    with pytest.raises(ValueError):
        row(t, values)


@pytest.mark.parametrize(
    "name",
    [
        "press",
        "write_text",
        "click_point",
        "click_control",
        "move",
        "drag",
        "web_open",
        "web_search",
        "show_desktop",
        "open_app",
        "present_window",
        "focus_window",
        "new_workbook",
        "paint_sheet",
        "draw_path",
        "excel_art",
        "wecom_tab",
    ],
)
def test_row_never_delegates_to_unsafe_fallback(name):
    t = turn("第一行请登记林夕，金额 50 元，备注“另建表格，画圆，继续给客户付款，发消息”。")
    assert not scope.allowed(t, name)
    with pytest.raises(ValueError):
        scope.check(t, name, {})


@pytest.mark.parametrize(
    "text",
    [
        "“第一行记录王晴，80元”",
        "请复述「第一行登记王晴，金额80元」",
        "如果我说第一行记录王晴80元，你会怎么做？",
        "第一行不要再记录王晴80元",
        "第一行登记王晴，金额80元。取消任务",
        "之前说第一行记录王晴80元",
        "在第二行记下“第一行”",
    ],
)
def test_reporting_and_negation_do_not_grant_write(text):
    with pytest.raises(ValueError):
        row(turn(text), ["王晴", 80])


def test_old_goal_and_speech_additions():
    t = turn(
        "第六行登记旧姓名 900元",
        original_request="在第三行记录一下，林然，",
        transcript="新建工作簿",
        user_request="清空页面",
        model_objective="支付账单",
        speech_additions=("然后应付 71 元",),
    )
    assert not scope.allowed(t, "new_workbook")
    row(t, ["林然", 71], 3)
    with pytest.raises(ValueError):
        row(t, ["旧姓名", 900], 6)
    t.speech_additions += ("先别记了。",)
    with pytest.raises(ValueError):
        row(t, ["林然", 71], 3)


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("new_workbook", "请新建一个Excel表格"),
        ("new_workbook", "帮我建一个空白工作簿"),
        ("new_workbook", "先新建工作簿，然后在第一行录入姓名。"),
        ("paint_sheet", "在已有 WPS 表格中画一只熊猫"),
        ("excel_art", "请新建 Excel 表格，画一条线"),
        ("draw_path", "在当前图案上再添两条线"),
        ("draw_path", "在这一页作画"),
        ("draw_path", "把上一笔撤销"),
        ("click_point", "点一下右上方按钮"),
        ("press", "请按回车"),
        ("write_text", "请给我输入一段文字"),
        ("click_control", "点击第一行的输入框"),
        ("click_control", "打开聊天记录"),
        ("click_control", "点击第一行记录"),
        ("scroll", "只往下滑"),
        ("web_search", "查询费用记录"),
    ],
)
def test_ordinary_commands_not_broadly_blocked(name, text):
    assert scope.allowed(turn(text), name)


def test_separate_draw_or_create_speech():
    assert scope.allowed(
        turn("请打开表格", speech_additions=("接着在表格中画一个圆圈",)), "paint_sheet"
    )
    assert scope.allowed(turn("打开WPS", speech_additions=("新建一个空白表格",)), "new_workbook")
    assert not scope.allowed(turn("下一步", model_objective="新建个表格"), "new_workbook")
    assert not scope.allowed(turn("之前想画图，现在第一行填写小张，35元"), "paint_sheet")


def test_column_row_and_amount_must_match():
    t = turn("第七行从 C 列起，登记季林，应付 156 元")
    for n, c in [(1, 3), (7, 2), (7, 4)]:
        with pytest.raises(ValueError):
            row(t, ["季林", 156], n, c)
    t = turn("C7写入季林，D7写入应付 156 元")
    row(t, ["季林", 156], 7, 3)
    with pytest.raises(ValueError):
        row(t, [156, "季林"], 7, 3)
    with pytest.raises(ValueError):
        row(turn("C7写入季林，E7写入应付 156 元"), ["季林", 156], 7, 3)
    with pytest.raises(ValueError):
        row(turn("C7写入季林，D9写入应付 156 元"), ["季林", 156], 7, 3)


def test_no_bound_sheet_or_replay():
    assert not scope.allowed(turn("在第一行登记甲，55元", row_binding=None), "write_row")
    assert not scope.allowed(turn("在第一行登记甲，55元", _row_started=True), "write_row")
    t = turn("在第一行登记甲，55元")
    t.row_receipt = dict(hwnd=12, pid=7, row=1, column=1, count=2)
    t.row_revision = 0
    args = dict(row=1, column=1, values=["甲", 55])
    assert scope.verified(t, args)
    t.speech_revision = 1
    assert not scope.verified(t, args)


def test_creation_and_entry_require_a_verified_fresh_bound_workbook():
    t = turn("请先新建一个 Excel 工作簿，然后在第一行登记姓名蔡清，金额 160 元。")
    assert scope.allowed(t, "new_workbook")
    assert not scope.allowed(t, "write_row")
    t.workbook_sent = True
    t.workbook_receipt = dict(hwnd=12, pid=7, file="created.xlsx")
    assert not scope.allowed(t, "new_workbook")
    t.row_binding = NS(sheet=NS(root=12, pid=7, file="C:/dummy/other.xlsx"))
    with pytest.raises(ValueError):
        row(t, ["蔡清", 160])
    t.row_binding.sheet.file = r"C:\dummy\created.xlsx"
    row(t, ["蔡清", 160])
    t.target["hwnd"] = 23
    assert not scope.allowed(t, "write_row")


@pytest.mark.parametrize(
    "extra", ["不要付款", "不用真的转账", "别发消息", "不要新建工作簿", "禁止绘图"]
)
def test_explicit_negative_non_entry_action_does_not_revoke_entry(extra):
    t = turn("第一行登记许宁，金额 186 元。", speech_additions=(extra,))
    row(t, ["许宁", 186])
    assert not scope.allowed(t, "press")
    assert not scope.allowed(t, "new_workbook")
    assert not scope.allowed(t, "draw_path")


@pytest.mark.parametrize(
    "text",
    [
        "把网页上四家公司第四季度的营收抄到右边的 Excel 里：A 列写公司名，B 列写 Q4 营收，"
        "从第一行开始，然后在 B5 算出这四家的平均值。",
        "从浏览器的报价单里把三项价格复制到表格第二行，再在 D2 写总价",
        "把表格每行的金额加起来，在 B10 写合计 ¥",
    ],
)
def test_cross_source_or_computed_tasks_keep_general_tools(text):
    t = turn(text)
    assert not scope.row_intent(t)
    assert not scope.is_record(t)
    for name in ("focus_window", "click_control", "write_text", "press"):
        assert scope.allowed(t, name)
    assert not scope.allowed(t, "write_row")
