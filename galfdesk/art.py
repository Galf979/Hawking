"""Per-request Excel art. The model returns data, never Python, formulas or COM commands."""

import asyncio
import math
import re
import time
from pathlib import Path

from .cell_art import CellGrid, dimensions, rasterize
from .config import BASE
from .contract import contains_key
from .runtime import ProtocolFailure

_PROMPT = """为 Excel 生成一幅本次请求专属的画。只输出一个 JSON 对象，不要代码、公式、标记或说明。
以 request 的完整原话为准。subject_hint 只补充缺失的主体，冲突时忽略。不要预设主题或风格。
先从用户要求确定内容、风格、配色、构图及绘制方式，再将它们体现在几何图元中。
遵循指定数量、颜色、留白、画幅和不要出现的元素。未指定的细节自行创作，简笔要求保持简洁。
没有其他位置要求时，将主体居中并充分利用整幅画布。小网格中同色相接的图元会融为一体，需要分层时通过轮廓收窄和留白突出分界。先检查所有图元叠放后的可见轮廓。
字段 mode 只能为 vector 或 cells。required_mode 若为指定值必须照做，auto 表示自主决定。
单元格、像素画、逐格填色使用 cells，Excel 可编辑自由图形用 vector。两种方式均生成图元，
cells 将由本机按网格转成逐格纯色填充，保证网格上可辨认。不要输出像素矩阵。
字段 subject、style、composition 分别为一句简短描述。palette 是 #RRGGBB 色值数组。
canvas 为 [画布宽,画布高]，整数 64..2048，左上为原点。grid 为 [列数,行数]，仅 cells 需要，
每边 2..192，总计不超过 24576 格，优先遵循 requested_grid，否则按画幅选择。两者宽高比尽量一致。
background 为 #RRGGBB。shapes 为从后到前排列的紧凑数组。所有坐标按 canvas 计算，均在画布内。
图元格式如下，C 是 #RRGGBB，坐标与线宽必须是数字。类型要用双引号字符串。
["rect",C,x,y,宽,高] 或 ["oval",C,x,y,宽,高] 用左上角，右下角也不能出界。
["poly",C,x1,y1,x2,y2,x3,y3,...] 闭合填充。["line",C,x1,y1,x2,y2,...] 折线。
["stroke",C,线宽,x1,y1,x2,y2,...] 可调线宽，线宽 1..100。
["curve",C,线宽,起点x,起点y,控制点1x,控制点1y,控制点2x,控制点2y,终点x,终点y,...] 三次曲线，
["blob",C,起点x,起点y,控制点1x,控制点1y,控制点2x,控制点2y,终点x,终点y,...] 闭合曲线填充，
每增加一段贝塞尔曲线追加6个数。按要求选择合适图元，通常 8..32 个，最多 96 个，不要把图元写成对象。"""
_FIELDS = {
    "background",
    "shapes",
    "mode",
    "canvas",
    "grid",
    "subject",
    "style",
    "composition",
    "palette",
}
_CELL = r"单元格|像素(?:画|风|图|格)|逐格(?:填色|上色)|方格(?:画|子)?|格子(?:画|填色|上色)?|点阵(?:画|图)?|\bcell(?:s|\s+fill)?\b|\bpixel(?:s|\s+art)?\b"
_VECTOR = r"矢量(?:图|画)?|可编辑图形|自由曲线|向量图|vector\b"
_NEG = r"(?:不要|不用|不使用|别用|无需|禁止|不需要|不能|不想|without|do not use|no)\s*(?:再|采用|使用|用|通过|画成|做成|生成|的)*\s*"


def _mode(request):
    def positive(pattern):
        cleaned = re.sub(_NEG + "(?:" + pattern + ")", "", request, flags=re.I)
        return re.search(pattern, cleaned, re.I)

    if positive(_CELL):
        return "cells"
    if positive(_VECTOR) or re.search(_NEG + "(?:" + _CELL + ")", request, re.I):
        return "vector"
    return "auto"


def _grid(request):
    for pattern, reverse in [
        (r"(\d{1,4})\s*列\s*[,，、]?\s*(\d{1,4})\s*行", False),
        (r"(\d{1,4})\s*行\s*[,，、]?\s*(\d{1,4})\s*列", True),
        (r"(?<!\d)(\d{1,4})\s*[xX×*乘]\s*(\d{1,4})(?!\d)", False),
    ]:
        if match := re.search(pattern, request):
            a, b = map(int, match.groups())
            return dimensions(b, a) if reverse else dimensions(a, b)
    return None


def color(s):
    if not isinstance(s, str) or not re.fullmatch("#[0-9A-Fa-f]{6}", s):
        raise ValueError("颜色格式无效")
    return s.upper()


def coordinate(n, upper):
    if type(n) not in (int, float) or not 0 <= n <= upper or not math.isfinite(n):
        raise ValueError("几何参数超出画布")
    return n


def from_recipe(data):
    """Validate a closed vocabulary before creating any external resource."""
    from .office_art import Scene

    if (
        not isinstance(data, dict)
        or set(data) - _FIELDS
        or data.get("mode", "vector") not in ("cells", "vector")
    ):
        raise ValueError("画面描述字段或模式无效")
    for k in ("subject", "style", "composition"):
        if k in data and (
            not isinstance(data[k], str)
            or len(data[k]) > 180
            or not data[k].isprintable()
            or contains_key(data[k])
        ):
            raise ValueError("画面描述无效")
    palette = data.get("palette", [])
    if not isinstance(palette, list) or len(palette) > 96:
        raise ValueError("颜色表无效")
    for c in palette:
        color(c)
    grid = data.get("grid")
    if grid is not None:
        if not isinstance(grid, list) or len(grid) != 2:
            raise ValueError("单元格网格格式无效")
        dimensions(*grid)
    canvas = data.get("canvas", [1000, 680])
    if (
        not isinstance(canvas, list)
        or len(canvas) != 2
        or any(type(v) is not int or not 64 <= v <= 2048 for v in canvas)
    ):
        raise ValueError("画布尺寸无效")
    width, height = canvas
    scene = Scene(width, height)
    scene.rect(0, 0, width, height, color(data.get("background")))
    shapes = data.get("shapes")
    if not isinstance(shapes, list) or not 1 <= len(shapes) <= 96:
        raise ValueError("图形数量无效")
    for shape in shapes:
        if not isinstance(shape, list) or not 3 <= len(shape) <= 90:
            raise ValueError("不支持的图形")
        kind = shape[0]
        ink = color(shape[1])
        coords = shape[2:]
        stroke = 3
        if kind in ("stroke", "curve"):
            stroke = coordinate(coords.pop(0), 100)
            if stroke < 1:
                raise ValueError("线宽无效")
        if len(coords) % 2:
            raise ValueError("坐标必须成对")
        coords = [coordinate(v, width if i % 2 == 0 else height) for i, v in enumerate(coords)]
        if kind in ("rect", "oval") and len(coords) == 4:
            x, y, w, h = coords
            if w < 1 or h < 1 or x + w > width or y + h > height:
                raise ValueError("图形越界")
            (scene.rect if kind == "rect" else scene.oval)(x, y, w, h, ink)
        elif kind in ("line", "stroke", "poly") and len(coords) >= (6 if kind == "poly" else 4):
            pts = list(zip(coords[::2], coords[1::2], strict=True))
            if len(set(pts)) < (3 if kind == "poly" else 2):
                raise ValueError("图形缺少不同端点")
            if kind == "poly":
                scene.poly(pts, ink)
            else:
                scene.line(pts, ink, stroke)
        elif kind in ("blob", "curve") and len(coords) >= 8 and (len(coords) - 2) % 6 == 0:
            segments = [coords[i : i + 6] for i in range(2, len(coords), 6)]
            if kind == "blob":
                scene.path(coords[:2], segments, fill=ink)
            else:
                scene.path(coords[:2], segments, stroke=ink, width=stroke, closed=False)
        else:
            raise ValueError("未知的绘制图元或参数数量不符")
    if not any((p.fill or p.stroke) != scene.items[0].fill for p in scene.items[1:]):
        raise ValueError("画面没有区别于背景的图元")
    return scene


def _plan(data, mode, requested):
    scene = from_recipe(data)
    if (mode if mode != "auto" else data.get("mode", "vector")) == "vector":
        return scene
    size = requested or data.get("grid")
    if size is None:
        scale = 96 / max(scene.width, scene.height)
        size = [max(2, round(v * scale)) for v in (scene.width, scene.height)]
    if not isinstance(size, (tuple, list)) or len(size) != 2:
        raise ValueError("单元格画布需要列数和行数")
    return rasterize(scene, *dimensions(*size))


async def design(turn, subject, *, live_cells=False):
    from .planner import request_json

    r = turn.runtime
    turn.check()
    r.last_artifact = None
    if r.screen.allowed is not None and not getattr(r, "art_test", False):
        raise ProtocolFailure("当前任务范围不包含 Excel")
    if not r.enhance and not getattr(turn, "qwen_only", False):
        raise ProtocolFailure("实时生成图画需要启用方舟智能增强")
    request = (
        getattr(turn, "art_request", "")
        or getattr(turn, "text", "")
        or getattr(turn, "transcript", "")
        or subject
    )
    if (
        not isinstance(subject, str)
        or not isinstance(request, str)
        or not request.strip()
        or len(subject) > 500
        or len(request) > 2000
        or contains_key(subject)
        or contains_key(request)
    ):
        raise ValueError("请提供不含凭据的绘画要求")
    latest = request.rsplit("用户最新修改意见优先：", 1)[-1]
    mode = "cells" if live_cells else _mode(latest)
    if mode == "auto":
        mode = _mode(request)
    requested = (_grid(latest) or _grid(request)) if mode == "cells" else None
    payload = {
        "request": request,
        "subject_hint": subject,
        "required_mode": mode,
        "requested_grid": requested,
    }
    started = time.perf_counter()
    turn.event("progress", "正在按本次要求设计画面、风格和配色")
    for attempt in range(2):
        data = await request_json(
            _PROMPT
            + (
                "\n本次是已有表内的实时填色。按用户原意创作，必须输出 cells 与 grid。"
                "只输出 mode、canvas、grid、background、shapes 五个字段。mode 固定为 cells。"
                "grid 才是表格列行数，canvas 是较大的绘图坐标空间，两边都不得小于 64。"
                "按 canvas 坐标绘制，图元坐标必须平铺成数值，禁止嵌套坐标数组。"
                "未指定尺寸时长边用 32 至 44 格，比例与 canvas 一致，图形留少量边距。"
                "让主要轮廓清晰、配色有层次，小细节至少覆盖一格。只输出紧凑图元。"
                "用户在等着观看。省略 subject、style、composition 和 palette 等说明字段。"
                "用简短整数坐标，简单主题优先用少量有表现力的多边形和色块，避免重复细节。"
                if live_cells
                else ""
            ),
            payload,
            None,
            limit=2600 if not attempt else 2000,
            seconds=23 if not attempt else 14,
        )
        turn.check()
        try:
            scene = await asyncio.to_thread(_plan, data, mode, requested)
            break
        except ValueError as exc:
            if attempt:
                raise ProtocolFailure("图形描述仍未通过校验，本轮没有创建工作簿") from exc
            turn.event("progress", "正在修正画板参数")
            payload = {**payload, "retry": str(exc)[:80]}
    turn.check()
    return scene, started


async def draw(turn, subject):
    from .office_art import render_scene

    r = turn.runtime
    scene, started = await design(turn, subject)
    generated = time.perf_counter()
    cell_mode = isinstance(scene, CellGrid)
    title = "单元格画" if cell_mode else "矢量画"
    output = await asyncio.to_thread(Path(getattr(r, "art_dir", BASE / "作品")).resolve)
    loop = asyncio.get_running_loop()

    def cancelled():
        return (
            not r.armed
            or r.generation != turn.generation
            or r.fence.is_set()
            or (hasattr(turn, "outdated_action") and turn.outdated_action())
        )

    def show(text):
        if not cancelled():
            r.notify("progress", str(text))

    def progress(text):
        if not loop.is_closed():
            loop.call_soon_threadsafe(show, text)

    visible = getattr(r, "art_visible", True)
    turn.check()
    turn.first_action = time.perf_counter()
    result = await render_scene(
        scene,
        title,
        output,
        cancelled=cancelled,
        progress=progress,
        visible=visible,
        preview=getattr(r, "art_preview", False),
    )
    turn.check()
    path = Path(result["path"])
    count = result["cell_count" if cell_mode else "shape_count"]
    if not result.get("verified") or not count or not await asyncio.to_thread(path.is_file):
        raise ProtocolFailure("Excel 未返回可核验的成品")
    turn.check()
    result.update(
        generation_ms=round(1000 * (generated - started)),
        total_ms=round(1000 * (time.perf_counter() - started)),
    )
    r.last_artifact = result
    if (hwnd := result.get("hwnd")) and visible and r.screen.allowed is None:
        try:
            win = r.io.window_info(hwnd)
            await r.focus(turn, win)
            x, y, w, h = r.screen.rect
            r.pointer(x + w // 2, y + h // 2, "click", hwnd)
        except (OSError, ValueError, ProtocolFailure):
            pass
    details = (
        f"{result['columns']} 列 × {result['rows']} 行，共 {count} 个可编辑单元格"
        if cell_mode
        else f"共 {count} 个可编辑图形"
    )
    return f"已按本次要求绘制 Excel {title}，{details}。文件已保存到「{path.name}」。"
