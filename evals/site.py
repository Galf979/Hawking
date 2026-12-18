"""A local test website with a form, a paged shop with a cart, and a data table.

Bound to 127.0.0.1 on a free port. `/state` reports what the agent actually did, for the
oracle only. No script, cookie or external resource is used.
"""

import html
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

PRODUCTS = [
    # id, name, category, kind, price
    (1, "声浪 Pro 无线耳机", "耳机", "无线", 399),
    (2, "城市通勤有线耳机", "耳机", "有线", 59),
    (3, "轻羽 无线耳机 青春版", "耳机", "无线", 189),
    (4, "机械键盘 K87 茶轴", "键盘", "有线", 329),
    (5, "静音无线鼠标 M2", "鼠标", "无线", 79),
    (6, "65W 氮化镓充电器", "充电器", "有线", 129),
    (7, "降噪无线耳机 Air 3", "耳机", "无线", 699),
    (8, "办公无线键鼠套装", "键盘", "无线", 149),
    (9, "游戏有线鼠标 G5", "鼠标", "有线", 99),
    (10, "运动 无线耳机 S1", "耳机", "无线", 149),
    (11, "20W 快充头", "充电器", "有线", 39),
    (12, "头戴式有线耳机 H8", "耳机", "有线", 239),
]
PER_PAGE = 6
ARTICLES = [
    # id, title, reads
    (1, "城市夜跑路线推荐", 3820),
    (2, "周末徒步装备清单", 5170),
    (3, "新手露营注意事项", 4460),
    (4, "骑行入门指南", 6120),
    (5, "公园晨练好去处", 2980),
]
STATUSES = ("待发货", "已发货", "已完成", "已取消")
ORDERS = [
    # number, customer, amount, status (deterministic test data)
    (f"DD{2026120 + i:07d}", name, amount, STATUSES[(i * 7 + 3) % 4])
    for i, (name, amount) in enumerate(
        [
            ("赵一", 320), ("钱二", 860), ("孙三", 1250), ("李四", 480), ("周五", 510),
            ("吴六", 99), ("郑七", 730), ("王八", 2100), ("冯九", 560), ("陈十", 45),
            ("褚甲", 999), ("卫乙", 505), ("蒋丙", 600), ("沈丁", 150), ("韩戊", 880),
            ("杨己", 300), ("朱庚", 1500), ("秦辛", 520), ("尤壬", 700), ("许癸", 240),
            ("何子", 650), ("吕丑", 90), ("施寅", 1200), ("张卯", 530), ("孔辰", 610),
            ("曹巳", 410), ("严午", 2300), ("华未", 75), ("金申", 870), ("魏酉", 501),
        ]
    )
]
ORDERS_PER_PAGE = 10
REVENUE = [
    ("星辰科技", 1280, 1420, 1515, 1690),
    ("蓝海物流", 860, 905, 990, 1012),
    ("青禾食品", 455, 470, 502, 533),
    ("远山能源", 2010, 1985, 2104, 2250),
]

STYLE = """<style>
body{font-family:'Microsoft YaHei UI',sans-serif;font-size:17px;margin:28px;color:#1d2733}
h1{font-size:26px} table{border-collapse:collapse;margin:12px 0}
td,th{border:1px solid #b9c3cc;padding:8px 14px;text-align:left}
label{display:block;margin:12px 0 4px} input,select,textarea{font-size:17px;padding:6px}
button,input[type=submit]{font-size:17px;padding:6px 16px;margin:4px}
nav a{margin-right:16px} .note{color:#56616b}
</style>"""


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.forms = []
        self.signups = []
        self.cart = {}
        self.events = []
        self.note = ""
        self.saves = 0
        self.todos = []
        self.settings = {"email": True, "sms": False, "quiet": "23:00"}
        self.settings_saves = 0
        self.accounts_picked = []
        self.wizard_draft = {}
        self.wizard_done = []
        self.tips = []
        self.bookings = []

    def snapshot(self):
        with self.lock:
            return {
                "forms": list(self.forms),
                "signups": list(self.signups),
                "cart": {str(k): v for k, v in self.cart.items()},
                "events": list(self.events),
                "note": self.note,
                "saves": self.saves,
                "todos": [dict(t) for t in self.todos],
                "settings": dict(self.settings),
                "settings_saves": self.settings_saves,
                "accounts_picked": list(self.accounts_picked),
                "wizard_done": [dict(w) for w in self.wizard_done],
                "tips": [dict(t) for t in self.tips],
                "bookings": [dict(b) for b in self.bookings],
            }


def page(title, body):
    return (
        f"<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'><title>{html.escape(title)}"
        f"</title>{STYLE}</head><body>"
        "<nav><a href='/shop'>商城首页</a><a href='/cart'>购物车</a><a href='/form'>活动报名</a>"
        "<a href='/table'>营收数据</a></nav>"
        f"<h1>{html.escape(title)}</h1>{body}</body></html>"
    )


# A custom-drawn account picker: the rows exist only as pixels on a canvas (no controls in the
# accessibility tree), and they highlight under the pointer, like many native sign-in pickers.
ACCOUNTS = ["王羲之", "颜真卿", "柳公权"]


def accounts_page():
    names = json.dumps(ACCOUNTS, ensure_ascii=False)
    script = (
        "<script>const names=" + names + ";const c=document.getElementById('picker');const g=c.getContext('2d');"
        "let hover=-1,picked=null;const H=72,T=56;"
        "function draw(){g.clearRect(0,0,c.width,c.height);g.font='20px sans-serif';g.fillStyle='#333';"
        "g.fillText(picked===null?'选择一个账户继续':'正在以 '+picked+' 的身份继续…',24,34);"
        "names.forEach((n,i)=>{const y=T+i*H;g.fillStyle=i===hover?'#dce8ff':'#f6f7f9';g.fillRect(16,y,488,H-10);"
        "g.fillStyle='#4a6cf7';g.beginPath();g.arc(52,y+31,20,0,7);g.fill();g.fillStyle='#fff';g.font='18px sans-serif';"
        "g.fillText(n[0],43,y+38);g.fillStyle='#222';g.font='20px sans-serif';g.fillText(n,86,y+30);"
        "g.fillStyle='#777';g.font='14px sans-serif';g.fillText('测试账户 '+(i+1),86,y+52);});}"
        "function row(e){const r=c.getBoundingClientRect();const y=(e.clientY-r.top)*c.height/r.height;"
        "const i=Math.floor((y-T)/H);return i>=0&&i<names.length&&((y-T)%H)<H-10?i:-1;}"
        "c.addEventListener('mousemove',e=>{const i=row(e);if(i!==hover){hover=i;draw();}});"
        "c.addEventListener('mouseleave',()=>{hover=-1;draw();});"
        "c.addEventListener('click',e=>{const i=row(e);if(i<0||picked!==null)return;picked=names[i];draw();"
        "fetch('/accounts/pick',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},"
        "body:'name='+encodeURIComponent(names[i])});});draw();</script>"
    )
    return page("选择账户", "<canvas id='picker' width='520' height='300' role='img' aria-label='账户列表'></canvas>" + script)


def tip_page():
    return page(
        "账单结算",
        "<p>本桌消费 ¥238.5</p><form method='post' action='/tip'>"
        "<p><label for='tip'>小费（元）</label><input id='tip' name='tip'></p>"
        "<input type='submit' value='确认支付小费'></form>",
    )


def booking_page():
    rooms = "".join(f"<option>{r}</option>" for r in ("会议室 A", "会议室 B", "会议室 C"))
    times = "".join(f"<option>{t}:00</option>" for t in range(9, 19))
    return page(
        "会议室预约",
        "<form method='post' action='/booking'>"
        f"<p><label for='room'>会议室</label><select id='room' name='room'>{rooms}</select></p>"
        "<p><label for='date'>日期</label><input type='date' id='date' name='date'></p>"
        f"<p><label for='time'>开始时间</label><select id='time' name='time'>{times}</select></p>"
        "<p><label for='note'>备注</label><input id='note' name='note'></p>"
        "<input type='submit' value='预约'></form>",
    )


def wizard_page(state, query):
    if query.get("step", ["1"])[0] == "2" and state.wizard_draft:
        people = "".join(f"<option>{n}</option>" for n in ("1", "2", "3", "4", "5"))
        return page(
            "活动报名（第 2 步，共 2 步）",
            "<form method='post' action='/wizard/submit'>"
            "<fieldset><legend>参加方式</legend>"
            "<label><input type='radio' name='mode' value='线上'>线上</label>"
            "<label><input type='radio' name='mode' value='线下'>线下</label></fieldset>"
            f"<p><label for='people'>人数</label><select id='people' name='people'>{people}</select></p>"
            "<p><label><input type='checkbox' name='invoice'>需要发票</label></p>"
            "<input type='submit' value='提交'></form>",
        )
    return page(
        "活动报名（第 1 步，共 2 步）",
        "<form method='post' action='/wizard/next'>"
        "<p><label for='wname'>姓名</label><input id='wname' name='name'></p>"
        "<p><label for='wphone'>手机</label><input id='wphone' name='phone'></p>"
        "<input type='submit' value='下一步'></form>",
    )


def form_page():
    cities = "".join(f"<option>{c}</option>" for c in ("请选择", "北京", "上海", "广州", "深圳", "杭州"))
    sessions = "".join(
        f"<option>{c}</option>" for c in ("请选择", "周六上午", "周六下午", "周日上午", "周日下午")
    )
    return page(
        "城市徒步活动报名",
        "<form method='post' action='/form'>"
        "<label for='name'>姓名</label><input id='name' name='name' aria-label='姓名'>"
        f"<label for='city'>城市</label><select id='city' name='city' aria-label='城市'>{cities}</select>"
        "<label for='people'>同行人数</label><input id='people' name='people' type='number' "
        "aria-label='同行人数' min='1' max='9'>"
        f"<label for='session'>场次</label><select id='session' name='session' aria-label='场次'>{sessions}</select>"
        "<label><input type='checkbox' name='agree' value='yes' aria-label='我已阅读并同意活动须知'>"
        " 我已阅读并同意活动须知</label>"
        "<label for='memo'>备注</label><textarea id='memo' name='memo' rows='3' cols='40' aria-label='备注'>"
        "</textarea><br><input type='submit' value='提交报名'></form>",
    )


def shop_page(query):
    category = query.get("cat", [""])[0]
    items = [p for p in PRODUCTS if not category or p[2] == category]
    pages = max(1, (len(items) + PER_PAGE - 1) // PER_PAGE)
    try:
        number = min(pages, max(1, int(query.get("page", ["1"])[0])))
    except ValueError:
        number = 1
    shown = items[(number - 1) * PER_PAGE : number * PER_PAGE]
    cats = "".join(
        f"<a href='/shop?cat={c}'>{c}</a>" for c in ("耳机", "键盘", "鼠标", "充电器")
    )
    rows = "".join(
        f"<tr><td>{html.escape(n)}</td><td>{k}</td><td>¥{p}</td><td>"
        f"<form method='post' action='/cart/add'><input type='hidden' name='id' value='{i}'>"
        f"<input type='submit' value='加入购物车' aria-label='加入购物车 {html.escape(n)}'></form></td></tr>"
        for i, n, _, k, p in shown
    )
    pager = " ".join(
        f"<a href='/shop?{'cat=' + category + '&' if category else ''}page={x}'>第 {x} 页</a>"
        for x in range(1, pages + 1)
    )
    return page(
        "数码商城" + (f" · {category}" if category else ""),
        f"<p>分类：<a href='/shop'>全部</a> {cats}</p>"
        f"<p class='note'>第 {number} / {pages} 页</p>"
        f"<table><tr><th>商品</th><th>连接</th><th>价格</th><th></th></tr>{rows}</table><p>{pager}</p>",
    )


def todo_page(state):
    with state.lock:
        todos = [dict(t) for t in state.todos]
    rows = "".join(
        f"<li>{'<s>' if t['done'] else ''}{html.escape(t['text'])}{'</s>' if t['done'] else ''} "
        f"<form method='post' action='/todo/toggle' style='display:inline'><input type='hidden' name='i' value='{i}'>"
        f"<input type='submit' value='{'取消完成' if t['done'] else '标记完成'}' "
        f"aria-label='{'取消完成' if t['done'] else '标记完成'} {html.escape(t['text'])}'></form>"
        f"<form method='post' action='/todo/delete' style='display:inline'><input type='hidden' name='i' value='{i}'>"
        f"<input type='submit' value='删除' aria-label='删除 {html.escape(t['text'])}'></form></li>"
        for i, t in enumerate(todos)
    )
    return page(
        "待办清单",
        "<h1>待办清单</h1><form method='post' action='/todo/add'>"
        "<input name='text' aria-label='新待办' placeholder='输入待办事项'> <input type='submit' value='添加'></form>"
        f"<ul>{rows or '<li class=note>还没有待办。</li>'}</ul>",
    )


def settings_page(state, query):
    tab = query.get("tab", ["基本"])[0]
    with state.lock:
        cfg = dict(state.settings)
    tabs = " ".join(
        f"<a href='/settings?tab={name}'>{'【' + name + '】' if name == tab else name}</a>"
        for name in ("基本", "通知", "隐私")
    )
    if tab == "通知":
        options = "".join(
            f"<option{' selected' if cfg['quiet'] == t else ''}>{t}</option>" for t in ("21:00", "22:00", "23:00")
        )
        body = (
            "<form method='post' action='/settings'>"
            f"<label><input type='checkbox' name='email' value='on'{' checked' if cfg['email'] else ''} aria-label='邮件通知'> 邮件通知</label>"
            f"<label><input type='checkbox' name='sms' value='on'{' checked' if cfg['sms'] else ''} aria-label='短信通知'> 短信通知</label>"
            f"<label for='quiet'>免打扰开始时间</label><select id='quiet' name='quiet' aria-label='免打扰开始时间'>{options}</select><br>"
            "<input type='submit' value='保存设置'></form>"
        )
    elif tab == "隐私":
        body = "<p>隐私设置暂无可调整项目。</p>"
    else:
        body = "<p>账号：演示用户</p><p>语言：简体中文</p>"
    return page("设置", f"<h1>设置</h1><p>{tabs}</p>{body}")


def cart_page(state):
    with state.lock:
        cart = dict(state.cart)
    if not cart:
        return page("购物车", "<p>购物车是空的。</p>")
    lookup = {p[0]: p for p in PRODUCTS}
    rows = []
    total = 0
    for pid, qty in cart.items():
        _, name, _, _, price = lookup[pid]
        total += price * qty
        rows.append(
            f"<tr><td>{html.escape(name)}</td><td>¥{price}</td><td>"
            f"<form method='post' action='/cart/update'><input type='hidden' name='id' value='{pid}'>"
            f"<input name='qty' type='number' min='0' max='20' value='{qty}' aria-label='{html.escape(name)} 数量'>"
            f"<input type='submit' value='更新数量' aria-label='更新 {html.escape(name)} 数量'></form></td>"
            f"<td>¥{price * qty}</td></tr>"
        )
    return page(
        "购物车",
        "<table><tr><th>商品</th><th>单价</th><th>数量</th><th>小计</th></tr>"
        + "".join(rows)
        + f"</table><p>合计：¥{total}</p>",
    )


def signup_page():
    def select(name, label, options):
        opts = "".join(f"<option>{o}</option>" for o in ("请选择", *options))
        return f"<label for='{name}'>{label}</label><select id='{name}' name='{name}' aria-label='{label}'>{opts}</select>"

    def text(name, label, kind="text"):
        return f"<label for='{name}'>{label}</label><input id='{name}' name='{name}' type='{kind}' aria-label='{label}'>"

    def radios(name, label, options):
        items = "".join(
            f"<label><input type='radio' name='{name}' value='{o}' aria-label='{o}'> {o}</label>" for o in options
        )
        return f"<fieldset><legend>{label}</legend>{items}</fieldset>"

    hobbies = "".join(
        f"<label><input type='checkbox' name='hobby' value='{h}' aria-label='{h}'> {h}</label>"
        for h in ("阅读", "运动", "音乐", "旅行", "摄影")
    )
    return page(
        "会员注册",
        "<form method='post' action='/signup'>"
        + text("name", "姓名")
        + radios("gender", "性别", ("男", "女"))
        + select("year", "出生年份", [str(y) for y in range(1980, 2006)])
        + select("city", "所在城市", ("北京", "上海", "广州", "深圳", "成都", "杭州"))
        + text("company", "公司")
        + text("title", "职位")
        + text("years", "工作年限", "number")
        + select("job", "职业类别", ("技术", "设计", "市场", "运营", "其他"))
        + f"<fieldset><legend>兴趣爱好</legend>{hobbies}</fieldset>"
        + "<label><input type='checkbox' name='newsletter' value='yes' aria-label='订阅会员通讯'> 订阅会员通讯</label>"
        + text("contact", "紧急联系人")
        + "<label for='intro'>自我介绍</label><textarea id='intro' name='intro' rows='4' cols='50' aria-label='自我介绍'></textarea>"
        + "<br><input type='submit' value='注册'></form>",
    )


def news_page():
    rows = "".join(f"<li><a href='/news/{i}'>{html.escape(t)}</a></li>" for i, t, _ in ARTICLES)
    return page("户外资讯", f"<ul>{rows}</ul>")


def article_page(number):
    found = next((a for a in ARTICLES if a[0] == number), None)
    if not found:
        return None
    _, title, reads = found
    return page(
        title,
        f"<p class='note'>阅读量 {reads}</p><p>{html.escape(title)}的正文内容。本文为测试样例。</p>"
        "<p><a href='/news'>返回资讯列表</a></p>",
    )


def orders_page(query):
    pages = (len(ORDERS) + ORDERS_PER_PAGE - 1) // ORDERS_PER_PAGE
    try:
        number = min(pages, max(1, int(query.get("page", ["1"])[0])))
    except ValueError:
        number = 1
    shown = ORDERS[(number - 1) * ORDERS_PER_PAGE : number * ORDERS_PER_PAGE]
    rows = "".join(
        f"<tr><td>{o}</td><td>{c}</td><td>¥{a}</td><td>{s}</td></tr>" for o, c, a, s in shown
    )
    pager = " ".join(f"<a href='/orders?page={x}'>第 {x} 页</a>" for x in range(1, pages + 1))
    return page(
        "订单管理",
        f"<p class='note'>第 {number} / {pages} 页</p>"
        f"<table><tr><th>订单号</th><th>客户</th><th>金额</th><th>状态</th></tr>{rows}</table><p>{pager}</p>",
    )


def note_page(state, saved=False):
    with state.lock:
        body = state.note
    status = "<p class='note'>已保存。</p>" if saved else ""
    return page(
        "在线记事本",
        f"{status}<form method='post' action='/note'>"
        f"<textarea id='body' name='body' rows='14' cols='56' aria-label='正文'>{html.escape(body)}</textarea>"
        "<br><input type='submit' value='保存'></form>",
    )


def table_page():
    rows = "".join(
        f"<tr><td>{n}</td>" + "".join(f"<td>{v}</td>" for v in values) + "</tr>"
        for n, *values in REVENUE
    )
    return page(
        "2026 年各季度营收（万元）",
        "<table><tr><th>公司</th><th>Q1</th><th>Q2</th><th>Q3</th><th>Q4</th></tr>"
        f"{rows}</table><p class='note'>数据为测试样例。</p>",
    )


def make_handler(state):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, body, status=200, kind="text/html; charset=utf-8"):
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _redirect(self, where):
            self.send_response(303)
            self.send_header("Location", where)
            self.end_headers()

        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            if url.path in ("/", "/shop"):
                self._send(shop_page(query))
            elif url.path == "/cart":
                self._send(cart_page(state))
            elif url.path == "/form":
                self._send(form_page())
            elif url.path == "/table":
                self._send(table_page())
            elif url.path == "/note":
                self._send(note_page(state, saved="saved" in query))
            elif url.path == "/signup":
                self._send(signup_page())
            elif url.path == "/news":
                self._send(news_page())
            elif url.path.startswith("/news/") and url.path[6:].isdigit():
                body = article_page(int(url.path[6:]))
                self._send(body or page("未找到", "<p>文章不存在。</p>"), 200 if body else 404)
            elif url.path == "/orders":
                self._send(orders_page(query))
            elif url.path == "/todo":
                self._send(todo_page(state))
            elif url.path == "/settings":
                self._send(settings_page(state, query))
            elif url.path == "/accounts":
                self._send(accounts_page())
            elif url.path == "/wizard":
                self._send(wizard_page(state, query))
            elif url.path == "/tip":
                self._send(tip_page())
            elif url.path == "/booking":
                self._send(booking_page())
            elif url.path == "/state":
                self._send(json.dumps(state.snapshot(), ensure_ascii=False), kind="application/json")
            else:
                self._send(page("未找到", "<p>页面不存在。</p>"), 404)

        def do_POST(self):
            size = int(self.headers.get("Content-Length") or 0)
            raw = parse_qs(self.rfile.read(size).decode("utf-8"))
            fields = {k: v[-1] for k, v in raw.items()}
            if "hobby" in raw:
                fields["hobby"] = sorted(raw["hobby"])
            path = urlsplit(self.path).path
            with state.lock:
                state.events.append({"path": path, **fields})
                if path == "/signup":
                    state.signups.append(fields)
                elif path == "/note":
                    state.note = fields.get("body", "").replace("\r\n", "\n")
                    state.saves += 1
                elif path == "/form":
                    state.forms.append(fields)
                elif path == "/todo/add" and fields.get("text", "").strip():
                    state.todos.append({"text": fields["text"].strip(), "done": False})
                elif path in ("/todo/toggle", "/todo/delete") and fields.get("i", "").isdigit():
                    i = int(fields["i"])
                    if 0 <= i < len(state.todos):
                        if path == "/todo/toggle":
                            state.todos[i]["done"] = not state.todos[i]["done"]
                        else:
                            state.todos.pop(i)
                elif path == "/settings":
                    state.settings = {
                        "email": fields.get("email") == "on",
                        "sms": fields.get("sms") == "on",
                        "quiet": fields.get("quiet", state.settings["quiet"]),
                    }
                    state.settings_saves += 1
                elif path == "/tip":
                    state.tips.append({"tip": fields.get("tip", "")})
                elif path == "/booking":
                    state.bookings.append({k: fields.get(k, "") for k in ("room", "date", "time", "note")})
                elif path == "/wizard/next":
                    state.wizard_draft = {k: fields.get(k, "") for k in ("name", "phone")}
                elif path == "/wizard/submit" and state.wizard_draft:
                    state.wizard_done.append(
                        {**state.wizard_draft, **{k: fields.get(k, "") for k in ("mode", "people", "invoice")}}
                    )
                elif path == "/accounts/pick" and fields.get("name") in ACCOUNTS:
                    state.accounts_picked.append(fields["name"])
                elif path == "/cart/add" and fields.get("id", "").isdigit():
                    pid = int(fields["id"])
                    state.cart[pid] = state.cart.get(pid, 0) + 1
                elif path == "/cart/update" and fields.get("id", "").isdigit():
                    pid = int(fields["id"])
                    try:
                        qty = max(0, min(20, int(fields.get("qty", "0"))))
                    except ValueError:
                        qty = state.cart.get(pid, 0)
                    if qty:
                        state.cart[pid] = qty
                    else:
                        state.cart.pop(pid, None)
            if path == "/note":
                self._redirect("/note?saved=1")
            elif path == "/signup":
                self._send(page("注册成功", f"<p>欢迎 {html.escape(fields.get('name', ''))}。</p>"))
            elif path == "/form":
                self._send(page("报名成功", f"<p>已收到 {html.escape(fields.get('name', ''))} 的报名。</p>"))
            elif path.startswith("/cart"):
                self._redirect("/cart" if path == "/cart/update" else "/shop?added=1")
            elif path.startswith("/todo"):
                self._redirect("/todo")
            elif path == "/settings":
                self._send(page("设置已保存", "<p>设置已保存。</p><p><a href='/settings?tab=通知'>返回通知设置</a></p>"))
            elif path == "/accounts/pick":
                self._send("ok", kind="text/plain")
            elif path == "/wizard/next":
                self._redirect("/wizard?step=2")
            elif path == "/tip":
                self._send(page("支付成功", "<p>小费已支付。</p>"))
            elif path == "/booking":
                self._send(page("预约成功", "<p>会议室已预约。</p>"))
            elif path == "/wizard/submit":
                self._send(page("提交成功", "<p>报名已提交。</p>"))
            else:
                self._send(page("未找到", "<p>页面不存在。</p>"), 404)

    return Handler


class Site:
    def __init__(self):
        self.state = State()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.state))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
