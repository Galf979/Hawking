"""Read the painted WeCom navigation rail locally. Never inspect contact names.

Only a signed WXWork main window, several corroborating menu captions, a
stable layout and a fresh hit on the labelled row can produce a click.
"""

import asyncio
import ctypes
import re
import time
from functools import lru_cache

import cv2
import numpy as np
import pywintypes
import win32con as C
import win32gui as gui
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QGuiApplication, QImage, QPainter

from . import displays, launcher
from .contract import contains_key
from .desktop_screen import protected
from .native import _physical
from .runtime import ProtocolFailure

LABELS = (
    "消息",
    "邮件",
    "文档",
    "日程",
    "待办",
    "会议",
    "智能文档",
    "智能表格",
    "智能总结",
    "工作台",
    "通讯录",
    "微盘",
    "高级功能",
    "分组",
    "打卡",
    "审批",
    "收藏",
)
_CAPTION = "|".join(sorted(LABELS, key=len, reverse=True))
_ACTION = r"(?:点击|单击|点开|点一下|点|切换到|切到|打开|进入|选择|选中|跳到|找一下|找到)"
_APP = r"(?:企业微信|企微|wecom|wxwork)"
_POSITION = r"(?:(?:的|在|里面|里|中|左侧|左边|左面|左栏|侧边栏|导航栏|栏里|菜单|导航|上|下|一下|给我|帮我|请你|请|,|，)*)"
_REQUEST = re.compile(
    rf"(?:帮我|请你|给我|请|你|麻烦|先|把|在|去|到|从|用|那|现在|切到|，|,)*"
    rf"(?:{_ACTION})?{_POSITION}(?P<app>{_APP})?{_POSITION}(?:{_ACTION})?{_POSITION}"
    rf"(?P<tab>{_CAPTION}|通信录)(?:这个|那个|按钮|入口|选项卡|标签|页面|菜单|一下|吧|啊|呀)*",
    re.I,
)


def request(text, *, current=False):
    if not isinstance(text, str) or len(text) > 96:
        return None
    s = re.sub(r"\s+", "", text).strip("。！!.，,")
    if not current and not re.search(_APP, s, re.I):
        return None
    if re.search(_APP, s, re.I):
        s = re.sub(r"左岸(?=的?通[讯信]录$)", "左边", s)
    m = _REQUEST.fullmatch(s)
    if not m or (not m["app"] and not current):
        return None
    if not re.search(_ACTION, s) and (not m["app"] or not re.search("左侧|左边|导航栏|侧边栏", s)):
        return None
    if m["tab"] == "消息" and "的消息" in s and not re.search("左侧|左边|导航栏|侧边栏", s):
        return None
    return m["tab"].replace("通信录", "通讯录")


def family(win):
    return bool(win and win.get("exe", "").casefold() == "wxwork.exe")


@_physical()
def geometry(io, win):
    h = win["hwnd"]
    current = io.window_info(h)
    if not (
        family(current)
        and current["pid"] == win["pid"]
        and h == io.target
        and gui.GetClassName(h) == "WeWorkWindow"
        and gui.IsWindowEnabled(h)
        and gui.IsWindowVisible(h)
        and not gui.IsIconic(h)
        and not gui.GetWindow(h, C.GW_OWNER)
        and not protected(current)
        and not launcher._PRIVATE.search(current["title"])
        and not contains_key(current["title"])
        and launcher._matches(launcher._spec("企业微信"), current)
    ):
        raise ValueError("没有核实到企业微信主窗口，未点击")
    x, y = gui.ClientToScreen(h, (0, 0))
    _, _, w, height = gui.GetClientRect(h)
    layout = displays.current()
    active = layout.for_rect((x, y, w, height)) if layout else None
    scale = active.scale if active else ctypes.windll.user32.GetDpiForWindow(h) / 96
    if not (0.75 <= scale <= 4 and w >= 460 * scale and height >= 310 * scale):
        raise ValueError("企业微信主窗口太小，无法确认左侧导航")
    return (x, y + round(76 * scale), round(58 * scale), height - round(108 * scale)), scale


@lru_cache(maxsize=160)
def _glyph(label, px):
    if QGuiApplication.instance() is None:
        raise ValueError("本机字体识别未就绪")
    q = QImage(px * (len(label) + 2), px * 3, QImage.Format.Format_RGB32)
    q.fill(Qt.GlobalColor.white)
    p = QPainter(q)
    try:
        p.setPen(Qt.GlobalColor.black)
        font = QFont("Microsoft YaHei UI")
        font.setPixelSize(px)
        p.setFont(font)
        p.drawText(3, px * 2, label)
    finally:
        p.end()
    ink = 255 - cv2.cvtColor(
        np.frombuffer(q.bits(), np.uint8).reshape(q.height(), q.width(), 4), cv2.COLOR_BGRA2GRAY
    )
    x, y, w, h = cv2.boundingRect((ink > 70).astype(np.uint8))
    return ink[y : y + h, x : x + w].copy()


def detect(strip, scale, origin):
    """Match system-font glyphs, never a fixed row number or a captured icon."""
    gray = cv2.cvtColor(strip, cv2.COLOR_BGR2GRAY)
    bg = float(np.median(gray))
    difference = bg - gray.astype(np.float32)
    ink = np.clip((difference if bg >= 130 else -difference) * 1.8, 0, 255).astype(np.uint8)
    candidates = []
    for label in LABELS:
        best = None
        for px in range(max(8, round(10.4 * scale) - 1), round(10.4 * scale) + 2):
            glyph = _glyph(label, px)
            gh, gw = glyph.shape
            if not gh or not gw or gh >= gray.shape[0] or gw >= gray.shape[1]:
                continue
            a = max(0, round(26 * scale - gw / 2))
            b = min(gray.shape[1], round(34 * scale + gw / 2))
            if b - a < gw:
                continue
            scores = cv2.matchTemplate(ink[:, a:b], glyph, cv2.TM_CCOEFF_NORMED)
            _, score, _, (x, y) = cv2.minMaxLoc(scores)
            if score < 0.71 or (best and best[0] >= score):
                continue
            # Reject a repeated or visually ambiguous caption.
            scores[max(0, y - gh) : y + gh + 1, :] = 0
            if scores.max() >= score - 0.045:
                continue
            x += a
            # RGB sub-pixel antialiasing on neutral labels has blue edges.
            # Average across those edges before reading the accent color.
            tile = cv2.blur(strip[y : y + gh, x : x + gw], (3, 3)).astype(np.int16)
            blue = (tile[:, :, 0] - tile[:, :, 2] > 90) & (tile[:, :, 0] - tile[:, :, 1] > 40)
            selected = int(blue.sum()) >= max(6, int(0.07 * gh * gw))
            best = (score, x + gw // 2, y + gh // 2, selected, label)
        if best:
            candidates.append(best)
    unique = []
    for item in sorted(candidates, reverse=True):
        if all(abs(item[2] - other[2]) > 32 * scale for other in unique):
            unique.append(item)
    if len(unique) < 3 or sum(i[3] for i in unique) != 1:
        return []
    return [
        {
            "role": "button",
            "name": label,
            "x": origin[0] + x,
            "y": origin[1] + y,
            "parent": "企业微信左侧导航",
            "wecom": True,
            "selected": selected,
            "runtime_id": (-72, LABELS.index(label) + 1),
        }
        for _, x, y, selected, label in sorted(unique, key=lambda row: row[2])
    ]


async def read(turn):
    r = turn.runtime
    win = turn.target
    turn.identity(win)
    try:
        region, scale = await asyncio.to_thread(geometry, r.io, win)
        strip = await r.screen.window.crop(region)
        result = await asyncio.to_thread(detect, strip, scale, region[:2])
    except (pywintypes.error, OSError) as exc:
        raise ValueError("读取企业微信导航失败，未投递点击") from exc
    turn.identity(win)
    return result, region, scale


def locate(items, label):
    matches = [i for i in items if i["name"] == label]
    return matches[0] if len(matches) == 1 else None


async def choose(turn, label):
    if label not in LABELS:
        raise ValueError("未识别到该导航标签")
    r = turn.runtime
    win = turn.target
    h = turn.identity(win)
    turn.event("progress", "正在核对企业微信左侧的「" + label + "」")
    items, region, scale = await read(turn)
    item = locate(items, label)
    if not item:
        raise ValueError("企业微信左侧没有辨认出「" + label + "」，未点击其他位置")
    if item["selected"]:
        return "企业微信已在「" + label + "」"
    key = (h, win["pid"], label)
    if key in turn.sent_tabs:
        raise ValueError("已点击此导航标签，尚未确认切换，未重复点击")
    xy = turn.hit((item["x"], item["y"]))
    await turn.confirm("切换到企业微信「" + label + "」", xy=xy)
    delay = r.pointer(*xy, "move", h)
    if isinstance(delay, (int, float)) and delay > 0:
        await asyncio.sleep(min(delay, 0.12))
    fresh, again, ratio = await read(turn)
    now = locate(fresh, label)
    if (
        not now
        or region != again
        or ratio != scale
        or any(abs(now[k] - item[k]) > 2 for k in ("x", "y"))
    ):
        raise ValueError("企业微信导航位置刚刚发生变化，未操作")
    if now["selected"]:
        return "企业微信已在「" + label + "」"
    turn.check()
    turn.first_action = turn.first_action or time.perf_counter()
    if getattr(r, "system_pointer", False) is True:
        from .screen_input import perform

        await perform(turn, "click", xy)
    else:
        await r.inject(turn, r.io.click_navigation, win, region, scale, now, focus=h)
    turn.sent_tabs.add(key)
    r.pointer(*xy, "click", h)
    for wait in (0.05, 0.12, 0.24, 0.45):
        await asyncio.sleep(wait)
        turn.check()
        try:
            current, box, _ = await read(turn)
        except (ValueError, ProtocolFailure):
            break
        after = locate(current, label)
        if box == region and after and after["selected"]:
            return "已切换到企业微信「" + label + "」"
    raise ProtocolFailure("已向企业微信发出一次点击，未核实「" + label + "」的选中状态，未重复点击")
