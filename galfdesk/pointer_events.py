"""One bounded pointer gesture, validated in model and dispatch space."""

import re

import win32api

from . import native, screen_input
from .contract import function, prop
from .desktop_screen import point

_ACTIONS = (
    "move",
    "relative",
    "hover",
    "click",
    "double",
    "hold",
    "drag",
    "select",
    "scroll",
    "hscroll",
)
_XY = {"x", "y"}
_END = {"end_x", "end_y"}
_BUTTONS = ("left", "right", "middle")
_MODIFIERS = ("ctrl", "shift", "alt", "ctrl+shift")
_FORMAT = re.compile(r"[0-9]{1,4},[0-9]{1,4}")

TOOL = function(
    "pointer_gesture",
    "系统鼠标单次手势。x,y 和 end_x,end_y 按当前窗口 0..1000。relative 仅用 dx,dy 物理像素偏移；"
    "hover 悬停，hold 长按后松开；click、double 可选 button 和 modifiers。"
    "drag 拖动或 select 左键框选，给起终点，或 path 完整轨迹。scroll 正下负上，hscroll 正右负左。"
    "修饰键和按键均在本次手势内释放。禁止跨窗口拖放。",
    {
        "action": prop("手势类型", list(_ACTIONS)),
        "x": prop("起点横坐标", kind="integer"),
        "y": prop("起点纵坐标", kind="integer"),
        "end_x": prop("拖动终点横坐标", kind="integer"),
        "end_y": prop("拖动终点纵坐标", kind="integer"),
        "dx": prop("向右为正，物理像素", kind="integer"),
        "dy": prop("向下为正，物理像素", kind="integer"),
        "path": prop("拖动路径，用空格分隔 x,y 点。已提供起止点时只填中间点。"),
        "button": prop("默认左键", list(_BUTTONS)),
        "modifiers": prop("按住修饰键再点击或拖动，结束时自动释放", list(_MODIFIERS)),
        "duration_ms": prop("悬停、长按或拖动时长 20..1800 毫秒", kind="integer"),
        "steps": prop("滚动格数，绝对值 1..20", kind="integer"),
    },
    optional=[
        "x",
        "y",
        "end_x",
        "end_y",
        "dx",
        "dy",
        "path",
        "button",
        "modifiers",
        "duration_ms",
        "steps",
    ],
)


def _path(value):
    if not isinstance(value, str) or not value.isprintable() or len(value) > 512:
        raise ValueError("请用空格分隔轨迹点")
    parts = value.split()
    if not 1 <= len(parts) <= 48 or not all(_FORMAT.fullmatch(part) for part in parts):
        raise ValueError("轨迹需要 1 至 48 个 x,y 点")
    path = tuple(tuple(map(int, part.split(","))) for part in parts)
    if any(n > 1000 for pair in path for n in pair):
        raise ValueError("轨迹坐标超出画面")
    return path


def validate(args):
    if not isinstance(args, dict) or args.get("action") not in _ACTIONS:
        raise ValueError("未知的系统鼠标手势")
    action = args["action"]
    fields = set(args) - {"action"}
    allowed = set()
    if action == "relative":
        allowed = {"dx", "dy"}
        if fields != allowed or any(type(args[k]) is not int or abs(args[k]) > 32767 for k in fields):
            raise ValueError("请提供整数像素偏移 dx 和 dy")
        if not (args["dx"] or args["dy"]):
            raise ValueError("相对移动不能为零")
    else:
        allowed.update(_XY)
        if action in ("drag", "select"):
            allowed.update(_END | {"duration_ms", "modifiers"})
            if action == "drag":
                allowed.update({"button", "path"})
            if fields & (_XY | _END) and not (_XY | _END) <= fields:
                raise ValueError("拖动必须同时给出起点与终点")
            if "path" in fields:
                path = _path(args["path"])
                if not _XY <= fields and len(set(path)) < 2:
                    raise ValueError("完整路径至少需要两个不同的点")
            elif not (_XY | _END) <= fields:
                raise ValueError("拖动缺少起点或终点")
            if (
                _XY <= fields
                and args["x"] == args["end_x"]
                and args["y"] == args["end_y"]
                and "path" not in fields
            ):
                raise ValueError("拖动起点和终点不能相同")
        elif action in ("scroll", "hscroll"):
            allowed.add("steps")
            if type(args.get("steps")) is not int or not 1 <= abs(args["steps"]) <= 20:
                raise ValueError("滚动范围为 1 至 20 格")
        else:
            if not _XY <= fields:
                raise ValueError("手势缺少起点")
            if action in ("click", "double", "hold"):
                allowed.update({"button", "modifiers"})
            if action in ("hold", "hover"):
                allowed.add("duration_ms")
        if bool(fields & _XY) and not _XY <= fields:
            raise ValueError("请同时给出 x 和 y")
        for key in fields & (_XY | _END):
            if type(args[key]) is not int or not 0 <= args[key] <= 1000:
                raise ValueError("鼠标手势坐标必须是 0 至 1000 的整数")
    if fields - allowed:
        raise ValueError("当前手势不使用这些字段")
    if "duration_ms" in fields:
        ms = args["duration_ms"]
        if type(ms) is not int or not 20 <= ms <= 1800:
            raise ValueError("手势时长为 20 至 1800 毫秒")
    if "button" in fields and args["button"] not in _BUTTONS:
        raise ValueError("无效的鼠标按键")
    if "modifiers" in fields and args["modifiers"] not in _MODIFIERS:
        raise ValueError("请使用 ctrl、shift、alt 或 ctrl+shift")
    return dict(args)


async def execute(turn, args):
    args = validate(args)
    turn.dispatch_check()
    r = turn.runtime
    if not r.system_pointer or not r.armed or not turn.target or not turn.rectangle:
        raise ValueError("请使用系统鼠标并先绑定可见目标窗口")
    turn.identity(turn.target)
    action = args["action"]
    rect = turn.rectangle
    opts = {k: args[k] for k in ("duration_ms", "button", "modifiers") if k in args}
    path = tuple(point(rect, *pos) for pos in _path(args["path"])) if "path" in args else ()
    if action == "relative":
        with native._physical():
            start = win32api.GetCursorPos()
        if r.io.foreground() != turn.target["hwnd"] or r.io.window_at(*start) != turn.target["hwnd"]:
            raise ValueError("需要先将指针移至当前窗口")
        screen_input._point_on_display(rect, start)
        opts["origin"] = start
        xy = start[0] + args["dx"], start[1] + args["dy"]
        action = "move"
    elif "x" in args:
        xy = point(rect, args["x"], args["y"])
    elif path:
        xy = path[0]
    else:
        xy = point(rect, 500, 500)
    if path:
        if "end_x" in args:
            path = (xy, *path, point(rect, args["end_x"], args["end_y"]))
        if len(set(path)) < 2:
            raise ValueError("实际轨迹至少需要两个不同落点")
        action = "stroke"
        opts["points"] = path
    elif action in ("drag", "select"):
        action = "drag"
        opts["end"] = point(rect, args["end_x"], args["end_y"])
    elif action == "double":
        action = "click"
        opts["count"] = 2
    elif action in ("scroll", "hscroll"):
        opts["steps"] = args["steps"]
    for pos in (xy, opts.get("end"), *path):
        if pos is not None:
            screen_input._point_on_display(rect, pos)
            turn.hit(pos)
    await turn.confirm("在当前窗口执行系统鼠标手势", xy=xy)
    turn.dispatch_check()
    await screen_input.perform(turn, action, xy, **opts)
    turn.check()
    return "系统鼠标手势已派发，请核对目标状态。"
