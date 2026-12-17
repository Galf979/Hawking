"""Generated browser documents and fake UIA objects, with no external I/O."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from galfdesk import browser_links as browser
from galfdesk import web_task as web
from galfdesk.fast import match_command
from galfdesk.runtime import ProtocolFailure

SITE = web.SITES["bilibili"]
VIDEO = "https://www.bilibili.com/video/"
SPACE = "https://space.bilibili.com/"
WINDOW = {"hwnd": 9001, "pid": 9002, "title": "模拟检索", "exe": "chrome.exe"}


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    def denied(*a, **kw):
        pytest.fail("unexpected browser, network, credentials or live UIA")

    for module, name in [
        (web.planner, "request_json"),
        (web.planner, "_post"),
        (web.planner, "load_ark"),
        (web.system_browser, "open_browser"),
        (web.window_ops, "select_window"),
        (web.planner.Planner, "continue_task"),
        (browser.a, "_query"),
        (browser.a, "_snapshot"),
        (browser.a, "_pattern"),
        (browser, "is_browser"),
        (web.system_browser, "is_browser"),
    ]:
        monkeypatch.setattr(module, name, denied)
    monkeypatch.setattr(web.window_ops, "is_minimized", lambda win: False)
    # Preserve awaits and cancellation checks while skipping real-world loading delays.
    sleep = asyncio.sleep

    async def tick(*_args, **_kw):
        await sleep(0)

    monkeypatch.setattr(web.asyncio, "sleep", tick)


def link(name, url, *, x=40, y=10, parent="", key=None):
    return browser.Link(url, name, (x, y, 122, 22), key if key is not None else (24, y, x), parent)


def video(n, **kw):
    return link(f"测试视频{n}", VIDEO + f"BVoffline{n}", **kw)


def eligible(doc, criteria, *, query="清川", owner=None):
    choices, links = web.candidates(doc, SITE, query)
    return [entry for _, entry in web._eligible(doc, choices, links, criteria, owner)]


@pytest.mark.parametrize(
    ("site", "command"),
    [
        ("bilibili", "请在 B 站 搜索晴川"),
        ("bilibili", "到币站查找清川"),
        ("bilibili", "在哔哩哔哩找一下作者"),
        ("github", "帮我去 GitHub 搜索异步工具"),
        ("youtube", "油管查询示例频道"),
        ("zhihu", "知乎查找橙子"),
        ("douban", "豆瓣上搜索月亮"),
        ("baidu", "百度查询公交"),
        ("bing", "用必应搜天气"),
    ],
)
def test_spoken_site_and_search_command(site, command):
    assert web.site_in(command) == site and web.accepts(command)
    assert match_command(command, True).operation == "web_task"
    spec = web.SITES[site]
    url = spec.url("字 &x=1 / 空格+#")
    assert spec.results(url, "字 &x=1 / 空格+#")
    assert not spec.results(url, "其他")
    assert parse_qs(urlsplit(url).query)[spec.param] == ["字 &x=1 / 空格+#"]


@pytest.mark.parametrize(
    "command",
    [
        "我该怎么在B站搜视频？",
        "不要在B站搜索猫",
        "先别搜B站",
        "打开B站",
        "B站搜索猫并打赏",
        "在B站搜索课程并付费购买",
        "在B站搜索猫并登录",
        "请在B站和知乎搜索猫",
        "去淘宝查找视频",
        "B站搜猫并上传文件",
    ],
)
def test_no_ambiguous_unsafe_or_non_search_dispatch(command):
    assert not web.accepts(command)


@pytest.mark.parametrize(
    "raw", ["编造词", "https://example.org/", "@作者", "验证码", "甲\\乙", "a" * 91, True, None]
)
def test_query_must_be_safe_and_grounded_in_user_words(raw):
    assert not web._safe_query(raw, "在B站搜索晴川。")


def test_homophone_emphasis_and_exact_match_wins():
    homophone = link("晴川", SPACE + "9000111", parent="user-name")
    exact = link("清 川", SPACE + "9000222", y=33, parent="user-name")
    near = link("清船长", SPACE + "9000333", y=55, parent="user-name")
    doc = browser.Document(SITE.url("清川"), (homophone, exact, near, video(31, y=90)))
    rows, _ = web.candidates(doc, SITE, "清川")
    assert [row[4] for row in rows] == ["同音", "同名", "", ""]
    criteria = ("creator", "video", 1)
    assert eligible(doc, criteria) == [exact]
    assert eligible(browser.Document(doc.url, (homophone, near)), criteria) == [homophone]


@pytest.mark.parametrize(
    ("href", "name", "parent"),
    [
        ("https://www.bilibili.com/cheese/play/ss999", "站内课程", ""),
        ("https://www.bilibili.com/history", "上次观看", ""),
        (SPACE + "123/favlist", "列表", ""),
        (VIDEO + "BVoffline5", "教学", "history-entry"),
        (VIDEO + "BVoffline5", "品牌片", "promoted"),
        (VIDEO + "BVoffline5", "付费内容", ""),
        (VIDEO + "BVoffline5", "购买专栏", ""),
        (VIDEO + "BVoffline5", "关注作者", ""),
        (VIDEO + "BVoffline5", "登录", ""),
        ("http://www.bilibili.com/video/BVabc", "非加密", ""),
        ("https://www.bilibili.com.example.org/video/BVabc", "外站", ""),
        ("https://www.bilibili.com@external.example.org/video/BVabc", "混淆站点", ""),
        ("file:///test", "文件", ""),
        ("javascript:alert(1)", "脚本", ""),
    ],
)
def test_dropped_links_never_get_a_number(href, name, parent):
    invalid = link(name, href, parent=parent)
    no_identity = link("没有控件标识", VIDEO + "BVunknown", key=())
    good = video(5, y=105)
    rows, links = web.candidates(
        browser.Document(SITE.url("测试"), (invalid, no_identity, good)), SITE, "测试"
    )
    assert links == [good] and rows[0][0] == 1


def test_same_resource_thumbnail_title_merge_preserves_order_and_episode_ids():
    base = VIDEO + "BVoffline4"
    cover = link("封面", base + "?p=1&from=cover", x=10, y=15)
    title = link("正片", base + "/?p=1&from=caption", y=45, parent="card__title")
    other = video(8, y=22)
    episode2 = link("下集", base + "?p=2", y=50)
    doc = browser.Document(SITE.url("正片"), (title, other, episode2, cover))
    rows, links = web.candidates(doc, SITE, "正片")
    assert links == [title, other, episode2]
    assert [c[0] for c in rows] == [1, 2, 3]
    assert all("from=" not in row[2] for row in rows)


@pytest.mark.parametrize(
    ("command", "spec_source", "wanted"),
    [
        ("播放他的第二条视频", "search", ("creator", "video", 2)),
        ("打开作者的第三个投稿视频", "search", ("creator", "video", 3)),
        ("选择搜索结果的第 12 个视频", "creator", ("search", "video", 12)),
        ("打开她的代表作第一条视频", "creator", ("featured", "video", 1)),
        ("打开第一部精选作品影片", "search", ("featured", "video", 1)),
        ("从搜索结果进入作者主页，播放他的第二条视频", "search", ("creator", "video", 2)),
    ],
)
def test_explicit_scope_overrides_model(command, spec_source, wanted):
    assert web._constraints({"source": spec_source, "kind": "other", "rank": 99}, command) == wanted


def test_rank_uses_origin_listing_not_featured_or_global_search():
    owner = "182900572"
    feature = video(1, y=5, parent="masterpiece")
    one = video(2, x=10, y=25, parent="upload-video")
    two = video(3, x=240, y=25, parent="upload-video")
    three = video(4, y=75, parent="upload-video")
    doc = browser.Document(SPACE + owner, (three, feature, two, one))
    assert eligible(doc, ("creator", "video", 2), owner=owner) == [two]
    assert eligible(doc, ("featured", "video", 1), owner=owner) == [feature]
    assert eligible(doc, ("creator", "video", 6), owner=owner) == []
    assert eligible(doc, ("featured", "video", 2), owner=owner) == []
    user = link("清川", SPACE + owner, parent="user-name")
    search = browser.Document(SITE.url("清川"), (user, two, one))
    assert eligible(search, ("search", "video", 2)) == [two]
    assert eligible(search, ("search", "video", 0)) == [one, two]


def test_profile_identity_and_intermediate_upload_navigation():
    owner = "75899123"
    listing = link("投稿", SPACE + owner + "/upload", parent="nav-tab")
    other = link("投稿", SPACE + "47921300/upload", parent="nav-tab")
    feature = video(1, y=35, parent="masterpiece")
    doc = browser.Document(SPACE + owner, (feature, other, listing))
    assert eligible(doc, ("creator", "video", 1), owner=owner) == [listing]
    loading = browser.Document(SPACE + owner + "/upload/video", (other, listing, feature))
    assert eligible(loading, ("creator", "video", 1), owner=owner) == []
    swapped = browser.Document(SPACE + owner + "1/upload/video", (video(3),))
    with pytest.raises(ProtocolFailure, match="账号"):
        eligible(swapped, ("creator", "video", 1), owner=owner)


@pytest.mark.parametrize(
    ("source", "dest", "valid"),
    [
        (SPACE + "123/upload", SPACE + "123/upload/video", True),
        (SPACE + "123/upload", SPACE + "1234/upload/video", False),
        (VIDEO + "BV123/", VIDEO + "BV123?from=ordinary", True),
        (VIDEO + "BV123", VIDEO + "BV124", False),
        (VIDEO + "BV123", VIDEO.replace("https", "http") + "BV123", False),
        (VIDEO + "BV123", VIDEO.replace("www", "space") + "BV123", False),
        (VIDEO + "BV123?p=1", VIDEO + "BV123?p=2", False),
        (VIDEO + "BV123?id=4", VIDEO + "BV123", False),
        ("https://www.youtube.com/watch?v=abc", "https://www.youtube.com/watch?v=xyz", False),
        (SITE.url("晴川"), SITE.url("另一位"), False),
        ("https://github.com/search?q=read", "https://github.com/search?q=write", False),
        ("https://www.baidu.com/s?wd=a", "https://www.baidu.com/s?wd=b", False),
    ],
)
def test_destination_identity(source, dest, valid):
    assert web._destination_matches(source, dest) is valid


def test_browser_link_reader_scoped_to_document_and_intersection(monkeypatch):
    def node(name, url="", x=22, y=20, w=150, h=20):
        return NS(
            CurrentName=name,
            href=url,
            CachedClassName="user-name",
            CachedBoundingRectangle=NS(left=x, top=y, right=x + w, bottom=y + h),
        )

    root = NS(CachedProcessId=4)
    document = node("页面", SITE.url("测试"), 0, 0, 800, 600)
    label = node("投稿")
    anchor = node("测试", SPACE + "4001", x=-20, w=101)
    outside = node("工具栏", VIDEO + "BVoutside")
    foreign = node("站外", "https://external.example.org/demo")
    field = node("输入框")
    d = (document, "Document")
    a = (anchor, "Hyperlink")
    paths = [
        ((outside, "Hyperlink"),),
        (d,),
        (d, (label, "Text")),
        (d, a),
        (d, a, (label, "Text")),
        (d, (field, "Edit"), (outside, "Hyperlink")),
        (d, (foreign, "Hyperlink")),
        (d, (field, "Document"), a),
        (d, (node("边界", SPACE + "1", x=799), "Hyperlink")),
    ]
    monkeypatch.setattr(browser.a, "_snapshot", lambda *_: (root, {}))
    monkeypatch.setattr(browser.a, "_walk", lambda *_: iter(paths))
    monkeypatch.setattr(browser.a, "_pattern", lambda el, *a: NS(CurrentValue=el.href))
    monkeypatch.setattr(browser.a, "_runtime_id", lambda *_: (2, 9))
    doc = browser._read(None, None, 35, 4, (0, 0, 800, 600), SITE.hosts)
    assert doc.url == document.href and doc.headings == ("投稿",)
    assert len(doc.links) == 1 and doc.links[0].xy == (40, 30)
    assert doc.links[0].hint(doc.url) == dict(
        x=40,
        y=30,
        role="hyperlink",
        name="测试",
        in_document=True,
        runtime_id=(2, 9),
        expected_href=anchor.href,
        expected_document=doc.url,
    )
    with pytest.raises(ValueError):
        browser._read(None, None, 35, 5, (0, 0, 800, 600), SITE.hosts)


@pytest.mark.parametrize("change", ["pid", "geometry", "not_browser", "during_read"])
def test_reader_rejects_changed_window_before_or_after_snapshot(monkeypatch, change):
    bad = {**WINDOW, "pid": WINDOW["pid"] + 1}
    box = (0, 0, 1000, 800)
    io = NS(
        window_info=Mock(
            side_effect=[bad if change == "pid" else WINDOW, bad if change == "during_read" else WINDOW]
        ),
        window_rect=Mock(side_effect=[box, (0, 0, 500, 800) if change == "geometry" else box]),
    )
    monkeypatch.setattr(browser, "is_browser", lambda _: change != "not_browser")
    snapshot = Mock(return_value=browser.Document(SITE.url("测试"), ()))
    monkeypatch.setattr(browser.a, "_query", snapshot)
    with pytest.raises(ValueError):
        browser.read(io, WINDOW, SITE.hosts)
    if change in ("pid", "not_browser"):
        snapshot.assert_not_called()


class Replay:
    """Serve only the fake doc currently displayed. Clicks drive a document graph."""

    def __init__(self, monkeypatch, first, pages, spec, decisions=()):
        self.first_action = None
        self.trail = []
        self.target = None
        self.check = Mock()
        self.transcript = "测试"
        self.resolve_target = AsyncMock(return_value=None)
        self.identity = Mock(return_value=WINDOW["hwnd"])
        self.hit = lambda p: p
        self.confirm = AsyncMock()
        self.doc = first
        self.pages = pages
        self.clicked = []
        self.reads = 0
        self.runtime = NS(
            screen=NS(allowed=None, rect=(0, 0, 1000, 800)),
            io=NS(web_action=Mock(), window_info=Mock(return_value=WINDOW)),
            inject=self.inject,
            ui_query=self.read,
            focus=AsyncMock(),
        )
        self.model = AsyncMock(side_effect=[spec, *decisions])
        monkeypatch.setattr(web.planner, "request_json", self.model)
        monkeypatch.setattr(web.system_browser, "is_browser", lambda win: win == WINDOW)

    async def browser(self, op, args):
        assert op == "web_open" and args["url"] == self.doc.url
        self.target = WINDOW

    async def read(self, fn, io, window, hosts):
        assert fn is browser.read and io is self.runtime.io and window == WINDOW and hosts == SITE.hosts
        self.reads += 1
        return self.doc

    async def inject(self, turn, fn, x, y, hint, text, *, focus):
        assert turn is self and fn is self.runtime.io.web_action and text is None
        assert focus == WINDOW["hwnd"] and hint["expected_document"] == self.doc.url
        target = hint["expected_href"]
        found = [
            item for item in self.doc.links if item.key == hint["runtime_id"] and item.href == target
        ]
        assert len(found) == 1 and found[0].xy == (x, y)
        self.clicked.append(target)
        if target in self.pages:
            self.doc = self.pages[target]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("author", "spoken", "uid", "rank"), [("晴川", "清川", 8221549, 2), ("小鹿", "晓路", 39144027, 3)]
)
async def test_full_author_path_readback_and_rank(monkeypatch, author, spoken, uid, rank):
    owner = SPACE + str(uid)
    nav = link("投稿", owner + "/upload", parent="nav-tab")
    profile = link(author, owner, parent="user-name")
    results = browser.Document(SITE.url(spoken), (video(882, y=5), profile))
    home = browser.Document(owner, (video(991, parent="masterpiece"), nav))
    uploads = [video(n + 100, y=50 + n * 30, parent="upload-video") for n in range(4)]
    chosen = uploads[rank - 1]
    listing = browser.Document(owner + "/upload/video", tuple(reversed(uploads)))
    pages = {owner: home, nav.href: listing, chosen.href: browser.Document(chosen.href, ())}
    spec = dict(site="github", spoken=spoken, source="search", kind="other", rank=1, search_only=True)
    # Deliberately wrong 'final' must not stop at the profile navigation tab.
    turn = Replay(monkeypatch, results, pages, spec, [{"open": 1, "final": True}])
    message = await web.run(turn, f"去 B 站搜索{spoken}，进入他的主页，然后播放他的第{rank}条视频")
    assert turn.clicked == [owner, nav.href, chosen.href]
    assert turn.verified_url == chosen.href and chosen.name in message
    assert turn.reads >= 4 and len(turn.web_receipts) == 4 and turn.confirm.await_count == 3
    assert turn.model.await_args_list[0].args[1]["specified"] == "bilibili"


@pytest.mark.asyncio
async def test_search_only_reuses_verified_page(monkeypatch):
    query = "测试甲"
    spec = dict(site="bilibili", spoken=query, search_only=True, source="search")
    turn = Replay(monkeypatch, browser.Document(SITE.url(query), ()), {}, spec)
    existing = dict(WINDOW, title=query + " - 测试")
    turn.resolve_target.return_value = existing
    turn.browser = AsyncMock(side_effect=AssertionError("existing page must be reused"))
    turn.runtime.ui_query = AsyncMock(return_value=turn.doc)
    message = await web.run(turn, "在B站搜索测试甲")
    assert query in message and turn.web_receipts == ["站内检索"]
    turn.browser.assert_not_awaited()
    turn.confirm.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["wrong_page", "pid_before", "pid_after", "stale", "unlisted", "cancel"]
)
async def test_never_claim_or_repeat_when_navigation_is_unverified(monkeypatch, failure):
    result = video(331)
    initial = browser.Document(SITE.url("蓝莓"), (result,))
    dest = video(332).href if failure == "wrong_page" else result.href
    pages = {} if failure == "stale" else {result.href: browser.Document(dest, ())}
    spec = dict(spoken="蓝莓", kind="video", rank=1, source="search")
    turn = Replay(monkeypatch, initial, pages, spec)
    bad = dict(WINDOW, pid=WINDOW["pid"] + 1)
    if failure == "pid_before":
        turn.runtime.io.window_info.return_value = bad
    if failure == "pid_after":
        turn.runtime.io.window_info.side_effect = [WINDOW, bad]
    if failure == "unlisted":
        turn.runtime.screen.allowed = {}
    if failure == "cancel":
        turn.check.side_effect = asyncio.CancelledError
    with pytest.raises((ProtocolFailure, asyncio.CancelledError)):
        await web.run(turn, "在B站搜索蓝莓，打开第一条搜索结果视频")
    assert len(turn.clicked) == (1 if failure in ("wrong_page", "pid_after", "stale") else 0)
    assert not getattr(turn, "verified_url", None)


@pytest.mark.asyncio
async def test_missing_creator_is_not_replaced_with_unrelated_search_results(monkeypatch):
    initial = browser.Document(SITE.url("小山"), (video(71), link("无关作者", SPACE + "7890")))
    spec = dict(spoken="小山", kind="video", rank=1, source="creator")
    turn = Replay(monkeypatch, initial, {}, spec)
    with pytest.raises(ProtocolFailure):
        await web.run(turn, "在B站搜索小山，找到他的第一条视频")
    assert not turn.clicked and not getattr(turn, "verified_url", None)
