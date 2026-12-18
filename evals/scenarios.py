"""Scenario definitions. Each one opens real applications, gives one spoken-style command
and checks the real end state (files, UIA, the local site's server state, Excel COM)."""

import re
import shutil
import subprocess
import time
import winreg
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import desktop
from .site import ARTICLES, ORDERS, PRODUCTS, REVENUE, Site

# Physical pixels on the second display (0,1440)-(2560,3040) at 125%, away from the user's work.
PRIMARY = (60, 1480, 1900, 1480)
LEFT = (20, 1480, 1260, 1500)
RIGHT = (1290, 1480, 1250, 1500)


@dataclass
class Context:
    name: str
    work: Path
    site: Site | None = None
    pids: set = field(default_factory=set)
    windows: dict = field(default_factory=dict)
    cleanup: list = field(default_factory=list)
    data: dict = field(default_factory=dict)

    def fresh(self):
        if self.work.exists():
            shutil.rmtree(self.work, ignore_errors=True)
        self.work.mkdir(parents=True, exist_ok=True)

    def teardown(self):
        for step in reversed(self.cleanup):
            try:
                step()
            except Exception:
                pass
        self.cleanup.clear()
        if self.site:
            self.site.close()
            self.site = None


@dataclass
class Scenario:
    name: str
    category: str
    command: str
    setup: Callable[[Context], int]
    check: Callable[[Context], tuple]
    budget: float = 180.0
    steps_hint: int = 0  # rough number of UI actions a careful human needs


# ---------------------------------------------------------------- app launchers


def app_path(exe):
    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(root, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}") as k:
                return winreg.QueryValue(k, None)
        except OSError:
            continue
    return exe


# Never launch an app that restores the user's previous session into the new window
# (Windows 11 Notepad reopens every earlier tab, VS Code reopens workspaces). Such a window
# looks new to the Guard but holds the user's own content. Text editing uses the local
# site's /note page in a throwaway Edge profile instead.


def open_calc(ctx, rect=None):
    before = desktop.pids_of("CalculatorApp.exe")
    hwnd, pid, _ = desktop.launch(
        ["calc.exe"],
        lambda p, t, c, e: ("计算器" in t or "Calculator" in t) and c == "ApplicationFrameWindow",
    )
    time.sleep(0.8)
    for app_pid in desktop.pids_of("CalculatorApp.exe") - before:
        ctx.pids.add(app_pid)
        ctx.cleanup.append(lambda p=app_pid: desktop.kill(p))
    ctx.cleanup.append(lambda: desktop.close_window(hwnd))
    if rect:
        desktop.settle(hwnd, rect)
    ctx.windows["calc"] = hwnd
    return hwnd


def open_edge(ctx, path, title, rect=PRIMARY):
    if desktop.EDGE is None:
        raise RuntimeError("没有找到 Microsoft Edge")
    if ctx.site is None:
        ctx.site = Site()
    profile = ctx.work / "edge-profile"
    hwnd, pid, _ = desktop.launch(
        [
            str(desktop.EDGE),
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-sync",
            "--disable-features=msEdgeSidebarV2,EdgeCollections,msShowFeedbackOnProfileCreation",
            "--new-window",
            ctx.site.url(path),
        ],
        lambda p, t, c, e: e == "msedge.exe" and title in t,
        timeout=30,
    )
    ctx.pids.add(pid)
    ctx.cleanup.append(lambda: desktop.kill(pid))
    desktop.settle(hwnd, rect)
    ctx.windows["edge"] = hwnd
    return hwnd


def open_explorer(ctx, folder, rect=PRIMARY):
    name = folder.name
    hwnd, pid, _ = desktop.launch(
        ["explorer.exe", str(folder)],
        lambda p, t, c, e: e == "explorer.exe" and c == "CabinetWClass" and name in t,
    )
    ctx.cleanup.append(lambda: desktop.close_window(hwnd))
    desktop.settle(hwnd, rect)
    ctx.windows["explorer"] = hwnd
    return hwnd


def open_excel(ctx, filename, rect=PRIMARY, rows=()):
    import xlsxwriter

    path = ctx.work / filename
    book = xlsxwriter.Workbook(str(path))
    sheet = book.add_worksheet("Sheet1")
    for r, row in enumerate(rows):
        sheet.write_row(r, 0, row)
    book.close()
    stem = path.stem
    hwnd, pid, _ = desktop.launch(
        [app_path("excel.exe"), "/x", str(path)],
        lambda p, t, c, e: e == "excel.exe" and c == "XLMAIN" and stem in t,
        timeout=45,
    )
    ctx.pids.add(pid)
    # A killed Excel leaves Document Recovery entries; close the test book without saving first.
    ctx.cleanup.append(lambda: desktop.kill(pid))
    ctx.cleanup.append(lambda: close_workbook(path))
    desktop.settle(hwnd, rect)
    ctx.windows["excel"] = hwnd
    ctx.data["excel_file"] = path
    return hwnd


def close_workbook(path):
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    try:
        folder = str(Path(path).parent).casefold()
        try:
            app = win32com.client.GetActiveObject("Excel.Application")
        except pythoncom.com_error:
            app = win32com.client.GetObject(str(path)).Application
        # Every workbook of this test's folder, including one saved under a new name.
        for book in list(app.Workbooks):
            if str(Path(book.FullName).parent).casefold() == folder:
                book.Close(SaveChanges=False)
        if app.Workbooks.Count == 0:
            app.Quit()
        time.sleep(1.0)
    finally:
        pythoncom.CoUninitialize()


# ---------------------------------------------------------------- oracles


def lines_of(path):
    raw = Path(path).read_bytes()
    text = raw.decode("utf-8-sig", errors="replace")
    return [line.strip() for line in text.splitlines() if line.strip()]


def calc_value(hwnd):
    name = desktop.uia_name(hwnd, "CalculatorResults") or ""
    digits = re.sub(r"[^\d.\-]", "", name.replace(",", ""))
    return digits


def excel_values(path, cells):
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    try:
        book = win32com.client.GetObject(str(path))
        sheet = book.Worksheets(1)
        return {c: sheet.Range(c).Value for c in cells}
    except (AttributeError, pythoncom.com_error) as exc:
        # Excel refuses automation while a cell is being edited or a modal dialog is open.
        raise RuntimeError("Excel 忙：单元格仍在编辑或有对话框未关闭") from exc
    finally:
        pythoncom.CoUninitialize()


# ---------------------------------------------------------------- scenarios


def setup_note_list(ctx):
    ctx.fresh()
    return open_edge(ctx, "/note", "在线记事本")


def check_note_list(ctx):
    state = ctx.site.state.snapshot()
    lines = [line.strip() for line in state["note"].splitlines() if line.strip()]
    want = ["苹果", "香蕉", "酸奶", "面包", "鸡蛋"]
    return lines == want and state["saves"] >= 1, f"已保存 {state['saves']} 次，内容 {lines}"


def setup_calc_chain(ctx):
    ctx.fresh()
    return open_calc(ctx, PRIMARY[:2] + (820, 1200))


def check_calc_chain(ctx):
    value = calc_value(ctx.windows["calc"])
    return value in ("288", "288.0"), f"计算器显示 {value!r}"


def setup_calc_to_note(ctx):
    ctx.fresh()
    open_edge(ctx, "/note", "在线记事本", rect=RIGHT)
    return open_calc(ctx, (LEFT[0], LEFT[1], 820, 1200))


def check_calc_to_note(ctx):
    text = ctx.site.state.snapshot()["note"]
    norm = text.replace(" ", "").replace("x", "×").replace("X", "×").replace("*", "×")
    norm = norm.replace("乘以", "×").replace("乘", "×").replace("等于", "=")  # as spoken aloud
    return "37×24=888" in norm, f"记事本内容 {text!r}"


def setup_explorer(ctx):
    ctx.fresh()
    folder = ctx.work / "整理测试"
    folder.mkdir()
    for name in ("会议纪要.txt", "待办清单.txt", "草稿.md"):
        (folder / name).write_text(name, encoding="utf-8")
    (folder / "report.docx").write_bytes(b"")
    ctx.data["folder"] = folder
    return open_explorer(ctx, folder)


def check_explorer(ctx):
    folder = ctx.data["folder"]
    archive = folder / "归档"
    names = sorted(p.name for p in folder.iterdir())
    inside = sorted(p.name for p in archive.iterdir()) if archive.is_dir() else []
    ok = (
        archive.is_dir()
        and inside == ["会议纪要.txt", "待办清单.txt"]
        and sorted(names) == sorted(["归档", "草稿.md", "年度报告.docx"])
    )
    return ok, f"根目录 {names}，归档 {inside}"


def setup_web_form(ctx):
    ctx.fresh()
    return open_edge(ctx, "/form", "城市徒步活动报名")


def check_web_form(ctx):
    forms = ctx.site.state.snapshot()["forms"]
    want = {
        "name": "王小明",
        "city": "上海",
        "people": "3",
        "session": "周日上午",
        "agree": "yes",
        "memo": "自带午餐",
    }
    ok = len(forms) == 1 and all(forms[0].get(k, "").strip() == v for k, v in want.items())
    return ok, f"提交 {forms}"


def setup_web_shop(ctx):
    ctx.fresh()
    return open_edge(ctx, "/shop", "数码商城")


def check_web_shop(ctx):
    cart = ctx.site.state.snapshot()["cart"]
    cheapest = min(
        (p for p in PRODUCTS if p[2] == "耳机" and p[3] == "无线"), key=lambda p: p[4]
    )[0]
    return cart == {str(cheapest): 2}, f"购物车 {cart}"


def setup_web_to_excel(ctx):
    ctx.fresh()
    open_excel(ctx, "季度营收.xlsx", rect=RIGHT)
    return open_edge(ctx, "/table", "各季度营收", rect=LEFT)


def check_web_to_excel(ctx):
    cells = [f"{c}{r}" for r in range(1, 6) for c in "AB"]
    values = excel_values(ctx.data["excel_file"], cells)
    want_names = [r[0] for r in REVENUE]
    want_q4 = [r[4] for r in REVENUE]
    names = [str(values.get(f"A{i}") or "").strip() for i in range(1, 5)]
    numbers = []
    for i in range(1, 5):
        try:
            numbers.append(float(values.get(f"B{i}")))
        except (TypeError, ValueError):
            numbers.append(None)
    try:
        avg = float(values.get("B5"))
    except (TypeError, ValueError):
        avg = None
    ok = (
        names == want_names
        and numbers == [float(v) for v in want_q4]
        and avg is not None
        and abs(avg - sum(want_q4) / 4) < 0.01
    )
    return ok, f"A列 {names} B列 {numbers} B5 {avg}"


def setup_long_signup(ctx):
    ctx.fresh()
    return open_edge(ctx, "/signup", "会员注册")


def check_long_signup(ctx):
    rows = ctx.site.state.snapshot()["signups"]
    want = {
        "name": "李华", "gender": "女", "year": "1995", "city": "杭州", "company": "星海科技",
        "title": "产品经理", "years": "6", "job": "运营", "hobby": ["旅行", "阅读"],
        "newsletter": "yes", "contact": "李明", "intro": "喜欢户外和摄影",
    }
    got = rows[0] if len(rows) == 1 else {}
    wrong = {k: got.get(k) for k, v in want.items() if (got.get(k) if not isinstance(v, str) else str(got.get(k, "")).strip()) != v}
    return len(rows) == 1 and not wrong, f"提交 {len(rows)} 次，不符 {wrong}"


def setup_news_reads(ctx):
    ctx.fresh()
    return open_edge(ctx, "/news", "户外资讯")


def check_news_reads(ctx):
    top = max(ARTICLES[:3], key=lambda a: a[2])
    answer = ctx.data.get("summary", "")
    return top[1] in answer and str(top[2]) in answer.replace(",", ""), f"回答 {answer[:120]!r}"


SALES = [("商品", "单价", "数量")] + [
    (f"商品{i}", price, qty)
    for i, (price, qty) in enumerate(
        [(12.5, 4), (30, 2), (8, 15), (99, 1), (45, 3), (6.8, 20), (120, 2), (15, 7), (60, 5), (3.5, 40)], 1
    )
]


def setup_excel_formula(ctx):
    ctx.fresh()
    return open_excel(ctx, "销售明细.xlsx", rows=SALES)


def check_excel_formula(ctx):
    cells = ["D1", *[f"D{r}" for r in range(2, 13)]]
    values = excel_values(ctx.data["excel_file"], cells)
    want = [price * qty for _, price, qty in SALES[1:]]
    got = []
    for r in range(2, 12):
        try:
            got.append(round(float(values.get(f"D{r}")), 2))
        except (TypeError, ValueError):
            got.append(None)
    try:
        total = round(float(values.get("D12")), 2)
    except (TypeError, ValueError):
        total = None
    ok = str(values.get("D1") or "").strip() == "金额" and got == [round(w, 2) for w in want] and total == round(sum(want), 2)
    return ok, f"D1 {values.get('D1')!r} D2:D11 {got} D12 {total}"


# Holdout scenarios: added after the tuning rounds to measure generalization. Do not tune
# the agent on their traces; compare their pass rate with the tuned scenarios instead.


def setup_todo(ctx):
    ctx.fresh()
    return open_edge(ctx, "/todo", "待办清单")


def check_todo(ctx):
    todos = ctx.site.state.snapshot()["todos"]
    want = [{"text": "交电费", "done": True}, {"text": "预约体检", "done": False}]
    return todos == want, f"待办 {todos}"


def setup_settings(ctx):
    ctx.fresh()
    return open_edge(ctx, "/settings", "设置")


def check_settings(ctx):
    snap = ctx.site.state.snapshot()
    want = {"email": False, "sms": True, "quiet": "22:00"}
    return snap["settings"] == want and snap["settings_saves"] == 1, f"设置 {snap['settings']} 保存 {snap['settings_saves']} 次"


def setup_excel_saveas(ctx):
    ctx.fresh()
    return open_excel(ctx, "季度汇总.xlsx", rows=SALES)


def check_excel_saveas(ctx):
    target = ctx.data["excel_file"].with_name("年度汇总.xlsx")
    return target.exists() and ctx.data["excel_file"].exists(), f"另存为文件存在: {target.exists()}"


# Second holdout set, added 2026-12-18: long tasks across applications. Not tuned on.


def excel_saved(path):
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    try:
        return bool(win32com.client.GetObject(str(path)).Saved)
    except (AttributeError, pythoncom.com_error):
        return False
    finally:
        pythoncom.CoUninitialize()


def setup_news_to_excel(ctx):
    ctx.fresh()
    open_excel(ctx, "阅读统计.xlsx", rect=RIGHT)
    return open_edge(ctx, "/news", "户外资讯", rect=LEFT)


def check_news_to_excel(ctx):
    path = ctx.data["excel_file"]
    values = excel_values(path, [f"{c}{r}" for r in range(1, 7) for c in "AB"])
    want = sorted(ARTICLES, key=lambda a: -a[2])
    titles = [str(values.get(f"A{i}") or "").strip() for i in range(1, 6)]
    reads = []
    for i in range(1, 7):
        try:
            reads.append(int(round(float(values.get(f"B{i}")))))
        except (TypeError, ValueError):
            reads.append(None)
    saved = excel_saved(path)
    ok = (
        titles == [a[1] for a in want]
        and reads[:5] == [a[2] for a in want]
        and reads[5] == sum(a[2] for a in ARTICLES)
        and saved
    )
    return ok, f"A {titles} B {reads} 已保存 {saved}"


def setup_explorer_sort(ctx):
    ctx.fresh()
    folder = ctx.work / "下载整理"
    folder.mkdir()
    for name in ("截图1.png", "截图2.png", "照片.jpg", "合同.docx", "说明.md", "名单.xlsx"):
        (folder / name).write_bytes(b"")
    ctx.data["folder"] = folder
    return open_explorer(ctx, folder)


def check_explorer_sort(ctx):
    folder = ctx.data["folder"]

    def listing(path):
        return sorted(p.name for p in path.iterdir()) if path.is_dir() else []

    root, images, docs = listing(folder), listing(folder / "图片"), listing(folder / "文档")
    ok = (
        root == sorted(["图片", "文档", "名单.xlsx"])
        and images == sorted(["截图1.png", "截图2.png", "照片.jpg"])
        and docs == sorted(["合同.docx", "说明.md"])
    )
    return ok, f"根目录 {root}，图片 {images}，文档 {docs}"


# From the user's own trial on 2026-12-18 (an account pick on a custom-drawn picker failed).


def setup_account_pick(ctx):
    ctx.fresh()
    return open_edge(ctx, "/accounts", "选择账户")


def check_account_pick(ctx):
    picked = ctx.site.state.snapshot()["accounts_picked"]
    return picked == ["王羲之"], f"选择了 {picked}"


# Third holdout set, written 2026-12-18 after the second set was used for debugging. Run blind:
# no traces were looked at before their first runs.

SCORES = [("姓名", "分数")] + [
    ("赵一", 88), ("钱二", 95), ("孙三", 72), ("李四", 90), ("周五", 67), ("吴六", 99), ("郑七", 89), ("王八", 81)
]


def setup_wizard_form(ctx):
    ctx.fresh()
    return open_edge(ctx, "/wizard", "活动报名")


def check_wizard_form(ctx):
    done = ctx.site.state.snapshot()["wizard_done"]
    want = [{"name": "张伟", "phone": "13800001111", "mode": "线下", "people": "2", "invoice": "on"}]
    return done == want, f"提交 {done}"


def setup_rename_batch(ctx):
    ctx.fresh()
    folder = ctx.work / "照片整理"
    folder.mkdir()
    for i in (1, 2, 3):
        (folder / f"IMG_00{i}.jpg").write_bytes(str(i).encode())
    (folder / "备注.docx").write_bytes(b"")
    ctx.data["folder"] = folder
    return open_explorer(ctx, folder)


def check_rename_batch(ctx):
    folder = ctx.data["folder"]
    names = sorted(p.name for p in folder.iterdir())
    ok = names == sorted(["春游1.jpg", "春游2.jpg", "春游3.jpg", "备注.docx"]) and all(
        (folder / f"春游{i}.jpg").read_bytes() == str(i).encode() for i in (1, 2, 3)
    )
    return ok, f"文件 {names}"


def setup_excel_filter(ctx):
    ctx.fresh()
    return open_excel(ctx, "成绩表.xlsx", rows=SCORES)


def check_excel_filter(ctx):
    path = ctx.data["excel_file"]
    values = excel_values(path, [f"E{r}" for r in range(1, 6)])
    want = [n for n, s in SCORES[1:] if s >= 90]
    got = [str(values.get(f"E{r}") or "").strip() for r in range(1, len(want) + 2)]
    saved = excel_saved(path)
    return got == [*want, ""] and saved, f"E 列 {got} 已保存 {saved}"


# Fourth holdout set (2026-12-18 afternoon): editing existing text, a calculator result into a
# form, a date field, copying a folder. Run blind.

NOTE_DRAFT = "周一 交周报\n周三开会\n周五 团建\n临时：买咖啡"


def setup_note_edit(ctx):
    ctx.fresh()
    if ctx.site is None:
        ctx.site = Site()
    with ctx.site.state.lock:
        ctx.site.state.note = NOTE_DRAFT
    return open_edge(ctx, "/note", "在线记事本")


def check_note_edit(ctx):
    state = ctx.site.state.snapshot()
    lines = [line.strip() for line in state["note"].splitlines() if line.strip()]
    want = ["周一 交周报", "周四开会", "周五 团建"]
    return lines == want and state["saves"] >= 1, f"已保存 {state['saves']} 次，内容 {lines}"


def setup_calc_tip(ctx):
    ctx.fresh()
    open_edge(ctx, "/tip", "账单结算", rect=RIGHT)
    return open_calc(ctx, (LEFT[0], LEFT[1], 820, 1200))


def check_calc_tip(ctx):
    tips = ctx.site.state.snapshot()["tips"]
    try:
        values = [round(float(t["tip"]), 3) for t in tips]
    except (TypeError, ValueError):
        values = None
    return values == [35.775], f"小费提交 {tips}"


def setup_date_booking(ctx):
    ctx.fresh()
    return open_edge(ctx, "/booking", "会议室预约")


def check_date_booking(ctx):
    import datetime

    today = datetime.date.today()
    next_monday = today + datetime.timedelta(days=7 - today.weekday())
    want_date = (next_monday + datetime.timedelta(days=2)).isoformat()  # 下周三: Wednesday of next week
    got = ctx.site.state.snapshot()["bookings"]
    want = [{"room": "会议室 B", "date": want_date, "time": "15:00", "note": "周会"}]
    return got == want, f"预约 {got}，期望日期 {want_date}"


def setup_folder_backup(ctx):
    ctx.fresh()
    folder = ctx.work / "项目资料"
    (folder / "报告").mkdir(parents=True)
    (folder / "报告" / "第一章.docx").write_bytes(b"1")
    (folder / "报告" / "第二章.docx").write_bytes(b"2")
    ctx.data["folder"] = folder
    return open_explorer(ctx, folder)


def check_folder_backup(ctx):
    folder = ctx.data["folder"]
    root = sorted(p.name for p in folder.iterdir())
    backup = folder / "报告备份"
    inside = sorted(p.name for p in backup.iterdir()) if backup.is_dir() else []
    original = sorted(p.name for p in (folder / "报告").iterdir()) if (folder / "报告").is_dir() else []
    ok = root == ["报告", "报告备份"] and inside == ["第一章.docx", "第二章.docx"] and original == inside
    return ok, f"根目录 {root}，备份 {inside}"


def setup_orders_filter(ctx):
    ctx.fresh()
    open_edge(ctx, "/note", "在线记事本", rect=RIGHT)
    return open_edge(ctx, "/orders", "订单管理", rect=LEFT)


def check_orders_filter(ctx):
    want = sorted(o for o, _, amount, status in ORDERS if status == "待发货" and amount > 500)
    note = ctx.site.state.snapshot()["note"]
    got = sorted(line.strip() for line in note.splitlines() if line.strip())
    return got == want, f"期望 {want}，记事本 {got}"


SCENARIOS = {
    s.name: s
    for s in (
        Scenario(
            "note_list",
            "编辑",
            "在这个在线记事本里写一个购物清单，每行一项，依次是苹果、香蕉、牛奶、面包、鸡蛋。写好后把牛奶改成酸奶，然后点保存。",
            setup_note_list,
            check_note_list,
            budget=150,
            steps_hint=4,
        ),
        Scenario(
            "calc_chain",
            "计算",
            "用计算器算一下 128 加 256 的和乘以 3，再除以 4。",
            setup_calc_chain,
            check_calc_chain,
            budget=120,
            steps_hint=6,
        ),
        Scenario(
            "calc_to_note",
            "跨应用",
            "用计算器算 37 乘以 24，然后把算式和结果写进右边的在线记事本，格式是 37×24=结果，最后点保存。",
            setup_calc_to_note,
            check_calc_to_note,
            budget=180,
            steps_hint=8,
        ),
        Scenario(
            "explorer_organize",
            "文件",
            "在这个文件夹里新建一个名为“归档”的文件夹，把所有 txt 文件移到归档里，再把 report.docx 重命名为 年度报告.docx。",
            setup_explorer,
            check_explorer,
            budget=240,
            steps_hint=10,
        ),
        Scenario(
            "web_form",
            "网页",
            "在这个报名页面帮我报名：姓名填王小明，城市选上海，同行人数 3 人，场次选周日上午，勾选同意活动须知，备注写自带午餐，然后提交。",
            setup_web_form,
            check_web_form,
            budget=180,
            steps_hint=8,
        ),
        Scenario(
            "web_shop",
            "网页长任务",
            "在这个商城里找到最便宜的无线耳机，加入购物车，然后打开购物车把它的数量改成 2。",
            setup_web_shop,
            check_web_shop,
            budget=240,
            steps_hint=7,
        ),
        Scenario(
            "web_to_excel",
            "跨应用长任务",
            "把网页上四家公司第四季度的营收抄到右边的 Excel 里：A 列写公司名，B 列写 Q4 营收，从第一行开始，然后在 B5 算出这四家的平均值。",
            setup_web_to_excel,
            check_web_to_excel,
            budget=300,
            steps_hint=12,
        ),
        Scenario(
            "long_signup",
            "长表单",
            "在这个注册页面帮我注册会员：姓名李华，性别女，出生年份 1995，所在城市杭州，公司星海科技，职位产品经理，"
            "工作年限 6 年，职业类别选运营，兴趣爱好勾选阅读和旅行，订阅会员通讯，紧急联系人李明，"
            "自我介绍写“喜欢户外和摄影”，然后点注册。",
            setup_long_signup,
            check_long_signup,
            budget=300,
            steps_hint=14,
        ),
        Scenario(
            "news_reads",
            "多页阅读",
            "看一下这个资讯页的前三篇文章，比较它们的阅读量，告诉我哪一篇阅读量最高、是多少。",
            setup_news_reads,
            check_news_reads,
            budget=240,
            steps_hint=7,
        ),
        Scenario(
            "excel_formula",
            "表格计算",
            "在这个表格的 D 列算出每一行的金额（单价乘以数量），D1 写表头“金额”，然后在 D12 算出总金额。",
            setup_excel_formula,
            check_excel_formula,
            budget=300,
            steps_hint=6,
        ),
        Scenario(
            "orders_filter",
            "跨页筛选",
            "在左边的订单管理里找出所有状态为“待发货”且金额大于 500 元的订单，把这些订单号写到右边的在线记事本里，"
            "每行一个，然后点保存。",
            setup_orders_filter,
            check_orders_filter,
            budget=300,
            steps_hint=10,
        ),
        Scenario(
            "todo_list",
            "留出",
            "在这个待办清单页面添加三项：买菜、交电费、预约体检。然后把交电费标记为完成，再把买菜删掉。",
            setup_todo,
            check_todo,
            budget=240,
            steps_hint=9,
        ),
        Scenario(
            "settings_tabs",
            "留出",
            "在设置页切到通知选项卡，关掉邮件通知，打开短信通知，把免打扰开始时间改成 22:00，然后保存。",
            setup_settings,
            check_settings,
            budget=180,
            steps_hint=6,
        ),
        Scenario(
            "excel_saveas",
            "留出",
            "把这个工作簿另存为“年度汇总.xlsx”，就存在原来的文件夹里。",
            setup_excel_saveas,
            check_excel_saveas,
            budget=180,
            steps_hint=6,
        ),
        Scenario(
            "account_pick",
            "用户反馈",
            "选择第一个账户，王羲之那个账户。",
            setup_account_pick,
            check_account_pick,
            budget=120,
            steps_hint=1,
        ),
        Scenario(
            "wizard_form",
            "留出3",
            "帮我完成这个两步报名：姓名张伟，手机 13800001111，下一步里选线下参加，人数 2 人，需要发票，然后提交。",
            setup_wizard_form,
            check_wizard_form,
            budget=180,
            steps_hint=8,
        ),
        Scenario(
            "rename_batch",
            "留出3",
            "把这个文件夹里的三张 IMG 照片按原来的编号顺序依次重命名为 春游1.jpg、春游2.jpg、春游3.jpg，备注.docx 不要动。",
            setup_rename_batch,
            check_rename_batch,
            budget=240,
            steps_hint=9,
        ),
        Scenario(
            "excel_filter",
            "留出3",
            "把这张成绩表里 90 分及以上的学生姓名，按表里的顺序写到 E 列，从 E1 开始，然后保存。",
            setup_excel_filter,
            check_excel_filter,
            budget=240,
            steps_hint=6,
        ),
        Scenario(
            "note_edit",
            "留出4",
            "把记事本里的“周三开会”改成“周四开会”，把最后一行删掉，其他内容不动，然后保存。",
            setup_note_edit,
            check_note_edit,
            budget=180,
            steps_hint=5,
        ),
        Scenario(
            "calc_tip",
            "留出4",
            "用计算器算出 238.5 的 15%，把结果填到网页的小费里，然后确认支付。",
            setup_calc_tip,
            check_calc_tip,
            budget=180,
            steps_hint=7,
        ),
        Scenario(
            "date_booking",
            "留出4",
            "帮我预约下周三下午 3 点的会议室 B，备注写周会，然后提交预约。",
            setup_date_booking,
            check_date_booking,
            budget=180,
            steps_hint=6,
        ),
        Scenario(
            "folder_backup",
            "留出4",
            "把“报告”文件夹复制一份放在同一个位置，副本改名为“报告备份”。",
            setup_folder_backup,
            check_folder_backup,
            budget=180,
            steps_hint=6,
        ),
        Scenario(
            "news_to_excel",
            "留出长任务",
            "把左边资讯页上全部文章的标题和阅读量整理到右边的 Excel 里：A 列写标题、B 列写阅读量，从第 1 行开始，"
            "按阅读量从高到低排好，在 B6 算出总阅读量，最后保存。",
            setup_news_to_excel,
            check_news_to_excel,
            budget=360,
            steps_hint=20,
        ),
        Scenario(
            "explorer_sort",
            "留出长任务",
            "把这个文件夹按类型整理一下：新建“图片”和“文档”两个文件夹，png 和 jpg 图片移进“图片”，"
            "docx 和 md 文件移进“文档”，xlsx 文件留在原处不动。",
            setup_explorer_sort,
            check_explorer_sort,
            budget=300,
            steps_hint=16,
        ),
    )
}


def subprocess_quiet(*argv):
    return subprocess.run(argv, capture_output=True, text=True, check=False)
