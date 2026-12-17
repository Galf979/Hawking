"""Model-visible application discovery; only the current Windows session can resolve a target."""

import asyncio
import re

from . import desktop_icons
from .launcher import Unavailable, app_aliases, canonical_name, resolve_application
from .task_memory import _safe


def _name(value):
    name = value.strip()
    if not _safe(name, 72) or len(name) > 72 or re.search(r'[\\/:"<>|?*\r\n]|^[-.]', name):
        raise ValueError("请使用应用名，不能使用命令行、路径或网址")
    return name


def _canonical(name):
    try:
        return canonical_name(name)
    except ValueError:
        return ""


def _builtin(query):
    key = query.casefold().replace(" ", "")
    if not key:
        return []
    result = []
    for alias in app_aliases():
        if key in alias.casefold().replace(" ", ""):
            app = canonical_name(alias)
            if app in result:
                continue
            try:
                resolve_application(app)
            except ValueError:
                continue
            result.append(app)
            if len(result) == 5:
                break
    return result


def _search(catalog, query, share):
    known = _builtin(query)
    direct = catalog.search(query) if query else []
    shortcuts = catalog.desktop_names(query) if share else []
    icons = desktop_icons.find(shortcuts, include_covered=True) if shortcuts else []
    return list(dict.fromkeys(known + direct))[:10], icons


async def discover(turn, query):
    r = turn.runtime
    if r.screen.allowed is not None or not r.model_led:
        raise ValueError("此窗口范围不包含桌面应用目录")
    query = _name(query) if query.strip() else ""
    turn.check()
    direct, icons = await asyncio.to_thread(_search, r.catalog, query, r.screen.desktop is not None)
    turn.check()
    turn.app_icons = {i["name"]: i for i in icons}
    turn.app_search = {
        "direct": direct,
        "desktop": [{"name": i["name"], "visible": not i.get("covered", False)} for i in icons],
    }
    return (
        "已查询本机入口，见 app_search。按应用全名和所需方式选择，不要重复已派发的启动。"
        if direct or icons
        else "这次未匹配到入口，可以尝试简称或查看当前窗口，不能由此判断未安装。"
    )


def _previous(memory, app):
    for item in reversed(memory.recent()):
        saved = item.get("launch") or {}
        if saved.get("name", "").casefold() == app.casefold():
            return saved.get("via")
    return None


async def _icon(turn, name):
    r = turn.runtime
    if r.screen.desktop is None:
        raise ValueError("当前只共享目标窗口，可使用直接入口")
    if name in getattr(turn, "app_icons", {}):
        return turn.app_icons[name]
    names = await asyncio.to_thread(r.catalog.desktop_names, name)
    exact = [n for n in names if n.casefold() == name.casefold()]
    if not exact and (canonical := _canonical(name)):
        exact = [n for n in names if _canonical(n) == canonical]
    if len(exact) != 1:
        raise ValueError("未找到唯一匹配的桌面快捷方式，请用 find_app 查看本机入口")
    found = await asyncio.to_thread(desktop_icons.find, exact, include_covered=True)
    turn.check()
    if len(found) != 1:
        raise ValueError("未找到可核对的桌面图标，请用 find_app 重新查看")
    return found[0]


async def launch(turn, raw, via, native):
    """Choose a verified mechanism. Never try a second one after an uncertain dispatch."""
    r = turn.runtime
    name = _name(raw)
    known = _canonical(name)
    if not r.model_led:
        known = canonical_name(name)
    app = known or name
    turn.check()

    def cancelled():
        return (
            not r.armed
            or r.generation != turn.generation
            or r.fence.is_set()
            or (hasattr(turn, "outdated_action") and turn.outdated_action())
        )

    prefer_icon = via == "desktop" or (
        via == "auto"
        and r.model_led
        and r.screen.desktop is not None
        and _previous(r.memory, name) == "desktop"
    )
    icon = None
    if prefer_icon:
        try:
            icon = await _icon(turn, name)
        except ValueError:
            if via == "desktop":
                raise
    if icon:
        app = icon["name"]

    clicked = False

    async def click():
        nonlocal clicked
        await r.before_action(turn)
        if not icon.get("covered"):
            delay = r.pointer(icon["x"], icon["y"], "click", icon["hwnd"])
            if isinstance(delay, (float, int)) and delay > 0:
                await asyncio.sleep(min(delay, 0.12))
        turn.check()
        await r.inject(turn, desktop_icons.invoke, icon, cancelled)
        clicked = True

    turn.check()
    if icon:
        win = await r.catalog.open(app, r.io, cancelled, click=click)
    elif known:
        try:
            win = await native(known, r.io, cancelled)
        except Unavailable:
            if not r.model_led:
                raise
            await discover(turn, name)
            if via != "auto" or not turn.app_icons:
                raise ValueError("未找到原直接入口，已查询本机其他入口，请检查 app_search") from None
            icon = await _icon(turn, name)
            app = icon["name"]
            win = await r.catalog.open(app, r.io, cancelled, click=click)
    else:
        if not any(
            n.casefold() == name.casefold() for n in await asyncio.to_thread(r.catalog.search, name)
        ):
            await discover(turn, name)
            if via != "auto":
                raise ValueError("未找到直接入口，请检查 app_search 中可用的应用和图标")
            icon = await _icon(turn, name)
            app = icon["name"]
            win = await r.catalog.open(app, r.io, cancelled, click=click)
        else:
            win = await r.catalog.open(name, r.io, cancelled)
    turn.check()
    return app, win, ("desktop" if clicked else "reuse") if icon else "direct"
