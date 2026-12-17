"""Edit verified presentation shapes without saving the user’s document."""

import asyncio
import math
import re
import threading
import time
from dataclasses import dataclass
from uuid import uuid4

import pywintypes

from .runtime import ProtocolFailure


@dataclass(frozen=True)
class _Ink:
    sid: int
    marker: str
    fingerprint: tuple
    stroke: tuple


# Only session-local metadata. Never keep COM objects, file names or page text.
_OWNED_BATCHES: dict[tuple, list[list[_Ink]]] = {}
_UNCERTAIN = set()
_WRITER = threading.Lock()
_CLEAR_TOKENS = {"clear", "erase", "empty", "clean", "none"}
_DENY = re.compile(
    r"不(?:要|准|得|许|用|清|删|擦|改|重|动|能|想|需要|该)|别|禁止|勿|保留|留下|除外|除了|仅限|"
    r"取消|暂停|停止|如果|能否|是否|怎么|如何|吗|[?？]|"
    r"(?:刚才|之前|刚刚|上次).{0,8}(?:说|提到|要求)|转述|(?:\b(?:not|never|keep|except|avoid)\b|don't)",
    re.I,
)
_CHANGE = re.compile(
    r"删除|清除|清空|擦|删|清掉|移除|撤|退回|复原|还原|重[新来绘画做]|改|修|换|调整|替换|"
    r"\b(?:replace|redraw|erase|clear|delete|remove|undo|revise)\b",
    re.I,
)
_NARROW = re.compile(
    r"只(?:要|需|把|清|删|擦|改)|仅|局部|部分|某一|最后一|上一|这一笔|那一笔|一处|"
    r"\b(?:just|last|only|part)\b",
    re.I,
)
_PAGE = (
    r"(?:(?:当前|这个|这张|这幅|这|这一|该|本|整个|全部|整)?(?:页(?:面|幻灯片)?|幻灯片|画板|画布|白板))"
)
_ALL = r"(?:全部|所有|全都|统统|都|全)"
_OBJECTS = r"(?:图形|对象|元素|内容|东西)"
_CLEAR = r"(?:清空|清掉|清除|删除|删掉|移除|擦除|擦掉|擦干净|清理干净)"
_SCOPE = rf"{_PAGE}(?:上|里面|里)?(?:的)?"
_WHOLE = re.compile(
    rf"(?:你|请|麻烦|帮我|给我|先|把|将)*(?:"
    rf"清空(?:一下)?{_SCOPE}(?:{_ALL}的?{_OBJECTS}|内容)?"
    rf"|{_SCOPE}(?:{_ALL}的?{_OBJECTS})?(?:{_ALL})?(?:清空|擦干净)"
    rf"|{_CLEAR}{_SCOPE}{_ALL}的?{_OBJECTS}"
    rf"|{_SCOPE}(?:{_ALL}的?{_OBJECTS}(?:{_ALL})?|{_OBJECTS}{_ALL}|{_ALL}){_CLEAR}"
    rf")(?:一下|吧|了)?"
)


def _request(turn):
    # Corrections supersede the first request. Never grant destructive scope
    # from the model's objective, prior replies or a concatenated task history.
    additions = getattr(turn, "speech_additions", ())
    return (
        additions[-1]
        if additions
        else getattr(turn, "original_request", "")
        or getattr(turn, "text", "")
        or getattr(turn, "transcript", "")
        or ""
    ).strip()


def _authorize(turn, mode, strokes):
    if mode == "none":
        if not strokes:
            raise ValueError("未指定可核实的擦除范围，没有清理图形。")
        return
    request = _request(turn)
    utterances = (
        getattr(turn, "original_request", ""),
        getattr(turn, "text", ""),
        getattr(turn, "transcript", ""),
        *getattr(turn, "speech_additions", ()),
    )
    if (
        mode not in ("last", "all", "page")
        or not request
        or any(_DENY.search(text) for text in utterances if text)
        or not _CHANGE.search(request)
    ):
        raise ValueError("本轮没有明确授权擦除或替换，已保留现有图形。")
    if mode == "all" and (
        _NARROW.search(request)
        or not re.search(
            r"全|所有|都|整幅|整张|整体|从头|重画|重绘|重新画|重来|\b(?:all|entire|redraw)\b",
            request,
            re.I,
        )
    ):
        raise ValueError("请求只涉及局部，未扩大到全部笔迹。")
    if mode == "page":
        if any("不" in text or _NARROW.search(text) for text in utterances if text):
            raise ValueError("请求包含否定或范围限制，未清空整页。")
        clauses = re.split(r"[,，。！!；;\n]", request)
        if not any(
            _WHOLE.fullmatch("".join(part.split()))
            or re.fullmatch(
                r"(?:please\s+)?(?:clear (?:the )?(?:entire |whole |current )?(?:page|canvas|slide|whiteboard)|"
                r"(?:delete|remove|erase) all (?:objects|shapes|content) (?:on|from) (?:the |this |current )?(?:page|canvas|slide))",
                part.strip(),
                re.I,
            )
            for part in clauses
        ):
            raise ValueError("未明确要求清空整页，已保留现有图形。")


def _owned_key(identity):
    # Count and blank change after every edit. A document transition must
    # never transfer ownership, even if the window and numeric IDs are reused.
    return (
        identity.root,
        identity.pid,
        getattr(identity, "created", None),
        getattr(identity, "document", id(identity)),
        identity.slide_id,
    )


def _fingerprint(shape):
    # Read metadata, never read the contents of a shape or user text.
    if getattr(shape, "HasTextFrame", False) and shape.TextFrame.HasText:
        raise ValueError("图形已有文字，已拒绝替换。")
    geometry = tuple(
        getattr(shape, attr, None) for attr in ("Type", "Left", "Top", "Width", "Height", "Rotation")
    )
    line = shape.Line
    return geometry + (shape.Fill.Visible, line.Visible, line.Weight, line.ForeColor.RGB)


def _verify_owned(shape, ink):
    if (
        int(shape.Id) != ink.sid
        or getattr(shape, "Name", None) != ink.marker
        or _fingerprint(shape) != ink.fingerprint
    ):
        raise ValueError("原笔迹归属或外观已变化，未继续擦除或叠画。")


def _inventory(shapes):
    ids = [int(shapes.Item(i).Id) for i in range(1, int(shapes.Count) + 1)]
    if len(ids) != len(set(ids)) or len(ids) != int(shapes.Count):
        raise ValueError("无法确认当前页面图形标识。")
    return ids


def paths(raw):
    if isinstance(raw, str) and raw.strip().lower() in _CLEAR_TOKENS:
        return ()
    parts = [s.strip() for s in raw.split("|")]
    if len(raw) > 1800 or len(parts) > 20:
        raise ValueError("一次最多 20 笔，后面的笔迹可在复核画面后继续")
    result = []
    for part in parts:
        kind = ""
        if part[:1] in {"E", "C", "Q", "L"}:
            kind, part = part[0], part[1:].strip()
        if re.fullmatch(r"\d{1,4}(?:\s+\d{1,4}){3,121}", part):
            numbers = part.split()
            if len(numbers) % 2 == 0:
                part = " ".join(f"{x},{y}" for x, y in zip(numbers[::2], numbers[1::2], strict=True))
        if not re.fullmatch(r"\d{1,4},\d{1,4}(?:\s+\d{1,4},\d{1,4}){1,60}", part):
            raise ValueError("笔迹应由空格分隔的 x,y 点组成，各笔用 | 分隔")
        row = tuple(tuple(map(int, point.split(","))) for point in part.split())
        if any(v > 1000 for pair in row for v in pair):
            raise ValueError("笔迹超出画布范围。")
        if kind == "E":
            if len(row) != 2:
                raise ValueError("椭圆需要中心和两个半径")
            (cx, cy), (rx, ry) = row
            if not rx or not ry or not (rx <= cx <= 1000 - rx and ry <= cy <= 1000 - ry):
                raise ValueError("椭圆超出画布范围")
            row = tuple(
                (
                    round(cx + rx * math.cos(i * math.tau / 28)),
                    round(cy + ry * math.sin(i * math.tau / 28)),
                )
                for i in range(29)
            )
        elif kind in ("C", "Q"):
            degree = 3 if kind == "C" else 2
            if len(row) != degree + 1:
                raise ValueError("曲线需要起点、控制点、终点")

            def curve(u, axis, points=row, n=degree):
                return round(
                    sum(
                        math.comb(n, j) * u**j * (1 - u) ** (n - j) * p[axis]
                        for j, p in enumerate(points)
                    )
                )

            row = tuple((curve(i / 16, 0), curve(i / 16, 1)) for i in range(17))
        row = tuple(p for i, p in enumerate(row) if not i or row[i - 1] != p)
        if len(set(row)) < 2 or any(v > 1000 for pair in row for v in pair):
            raise ValueError("每笔需要不同的点，横纵坐标范围 0 至 1000")
        if row in result or row[::-1] in result:
            raise ValueError("相同笔迹存在重复，未派发")
        result.append(row)
    return tuple(result)


def _draw(shapes, points, width, height, commit):
    """Return the newly created shape. The caller records it before styling."""
    xy = [(float(x * width / 1000), float(y * height / 1000)) for x, y in points]
    if len(xy) == 2:
        commit()
        return shapes.AddLine(*xy[0], *xy[1])
    builder = shapes.BuildFreeform(1, *xy[0])
    for x, y in xy[1:]:
        builder.AddNodes(0, 0, x, y)
    commit()
    return builder.ConvertToShape()


def _seal(shape, shapes, index, identity, row, check):
    marker = "GalfInk_" + uuid4().hex
    weight = max(1.2, min(5.0, min(identity.width, identity.height) / 200))
    check()
    shape.Name = marker
    shape.Fill.Visible = 0
    shape.Line.Visible = -1
    shape.Line.Weight = weight
    shape.Line.ForeColor.RGB = 0x38281E
    check()
    actual = shapes.Item(index)
    fingerprint = _fingerprint(actual)
    ink = _Ink(int(shape.Id), marker, fingerprint, min(row, row[::-1]))
    _verify_owned(actual, ink)
    bounds = fingerprint[1:5]
    if any(n is not None for n in bounds):
        xs = [x * identity.width / 1000 for x, _ in row]
        ys = [y * identity.height / 1000 for _, y in row]
        wanted = (min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))
        if not all(
            math.isclose(float(v), expected, abs_tol=1.0)
            for v, expected in zip(bounds, wanted, strict=True)
        ):
            raise ValueError("新增笔迹几何位置未能核实")
    if (
        actual.Fill.Visible != 0
        or not actual.Line.Visible
        or not math.isclose(float(actual.Line.Weight), weight, abs_tol=0.05)
        or int(actual.Line.ForeColor.RGB) & 0xFFFFFF != 0x38281E
    ):
        raise ValueError("新增笔迹样式未能核实")
    return ink


def ensure_blank_presentation(win):
    """If PowerPoint launched onto its Start screen with 0 open presentations, add one blank slide."""
    import pythoncom
    from win32com.client import dynamic

    from . import page_binding

    if not page_binding.supported(win) or str(win.get("exe", "")).casefold() != "powerpnt.exe":
        return False
    pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
    try:
        raw = pythoncom.GetActiveObject("PowerPoint.Application").QueryInterface(
            pythoncom.IID_IDispatch
        )
        app = dynamic.Dispatch(raw)
        if int(app.Presentations.Count) != 0:
            return False
        pres = app.Presentations.Add()
        if int(pres.Slides.Count) == 0:
            pres.Slides.Add(1, 12)  # ppLayoutBlank
        else:
            pres.Slides.Item(1).Layout = 12
        return True
    except Exception:
        return False
    finally:
        pythoncom.CoUninitialize()


def _describe(win):
    from . import page_binding

    if not page_binding.supported(win):
        return None
    with page_binding.active_page(win) as (_, __, ___, identity):
        return identity


async def observe(turn):
    from . import page_binding

    turn.page_identity = None
    win = turn.target
    if not win or turn.runtime.screen.allowed is not None or not page_binding.supported(win):
        return None
    try:
        identity = await asyncio.wait_for(asyncio.to_thread(_describe, dict(win)), 0.6)
    except (ValueError, OSError, TimeoutError, pywintypes.com_error, AttributeError):
        return None
    turn.check()
    if not identity or turn.target != win:
        return None
    turn.page_identity = identity
    batches = _OWNED_BATCHES.get(_owned_key(identity), ())
    return {
        "space": "page",
        "width": identity.width,
        "height": identity.height,
        "blank": bool(identity.blank),
        "shape_count": identity.count,
        "assistant_batches": len(batches),
        "unverified_change": _owned_key(identity) in _UNCERTAIN,
        "coordinate_range": [0, 1000],
        "units": "relative_to_white_slide_page_only",
    }


def _run(turn, win, expected, strokes, abort, replace_mode="none"):
    from . import page_binding

    def stop():
        if turn.runtime.worker_stopped(turn, abort):
            raise InterruptedError("已打断后续笔迹")

    stop()
    with _WRITER, page_binding.active_page(win) as (app, doc, slide, identity):
        if identity != expected:
            raise ValueError("绘图页已变化，未落笔，重新观察后再选择")

        def check():
            stop()
            page_binding.check_page(win, app, doc, slide, identity)
            stop()

        check()
        if replace_mode == "page" or _request(turn):
            _authorize(turn, replace_mode, strokes)
        key = _owned_key(identity)
        if key in _UNCERTAIN and (replace_mode != "page" or strokes):
            raise ValueError("原页面有未核实的图形变化，无法安全重放或叠画。")
        shapes = slide.Shapes
        ids = _inventory(shapes)
        history = _OWNED_BATCHES.setdefault(key, [])
        remove = {}
        if replace_mode == "page":
            remove = dict.fromkeys(ids)
        elif replace_mode in ("all", "last"):
            selected = history[-1:] if replace_mode == "last" else history
            remove = {ink.sid: ink for batch in selected for ink in batch}
            if not remove or not remove.keys() <= set(ids):
                raise ValueError("找不到可核对归属的原笔迹，未擦除或叠画。")
            if (
                replace_mode == "last"
                and len(remove) > 1
                and re.search(r"一笔|一条线|一处|单笔", _request(turn))
            ):
                raise ValueError("上一批包含多笔，未扩大单笔擦除范围。")
            for index, sid in enumerate(ids, 1):
                if sid in remove:
                    _verify_owned(shapes.Item(index), remove[sid])
        elif replace_mode != "none":
            raise ValueError("无效的绘制范围")
        if not strokes and not remove:
            raise ValueError("没有需要清理的图形，页面未变化。")
        retained = {ink.stroke for batch in history for ink in batch if ink.sid not in remove}
        if any(min(row, row[::-1]) in retained for row in strokes):
            raise ValueError("存在已核实的相同笔迹，未重复绘制。")

        batch = []
        added = erased = 0
        pending = False

        def commit():
            nonlocal pending
            check()
            pending = True

        def record(*, put):
            nonlocal added, erased
            if not added and not erased:
                turn.ink_batches = getattr(turn, "ink_batches", 0) + 1
            if put:
                added += 1
                turn.ink_added = getattr(turn, "ink_added", 0) + 1
            else:
                erased += 1
                turn.ink_erased = getattr(turn, "ink_erased", 0) + 1
            if put or (not strokes and erased == 1):
                turn.ink_count = getattr(turn, "ink_count", 0) + 1

        try:
            # Build and verify the complete replacement before removing an old object.
            for i, row in enumerate(strokes):
                if i:
                    time.sleep(0.055)
                check()
                if int(shapes.Count) != len(ids):
                    raise ValueError("页面对象已变化，停止后续笔迹")
                shape = _draw(shapes, row, identity.width, identity.height, commit)
                sid = int(shape.Id)
                if (
                    sid in ids
                    or int(shapes.Count) != len(ids) + 1
                    or int(shapes.Item(len(ids) + 1).Id) != sid
                ):
                    raise ValueError("新增笔迹数量或标识不一致")
                ids.append(sid)
                record(put=True)
                ink = _seal(shape, shapes, len(ids), identity, row, check)
                if not batch:
                    history.append(batch)
                batch.append(ink)
                pending = False

            check()
            if _inventory(shapes) != ids:
                raise ValueError("页面图形已变化，已停止清理。")
            if remove:
                for index, ink in enumerate(batch, len(ids) - len(batch) + 1):
                    _verify_owned(shapes.Item(index), ink)
            for index in reversed(range(1, len(ids) + 1)):
                sid = ids[index - 1]
                if sid not in remove:
                    continue
                check()
                shape = shapes.Item(index)
                if int(shapes.Count) != len(ids) or int(shape.Id) != sid:
                    raise ValueError("待清理的图形已变化")
                if remove[sid] is not None:
                    _verify_owned(shape, remove[sid])
                stop()
                pending = True
                shape.Delete()
                ids.pop(index - 1)
                if int(shapes.Count) != len(ids) or (
                    index <= len(ids) and int(shapes.Item(index).Id) != ids[index - 1]
                ):
                    raise ValueError("图形删除结果未能核实")
                record(put=False)
                for owned in history:
                    owned[:] = [ink for ink in owned if ink.sid != sid]
                history[:] = [owned for owned in history if owned]
                pending = False
            check()
            if _inventory(shapes) != ids:
                pending = True
                raise ValueError("页面回读结果已变化")
            if replace_mode == "page":
                history[:] = [batch] if batch else []
                _UNCERTAIN.discard(key)
            return added, erased
        except Exception as exc:
            if pending or (added and remove):
                _UNCERTAIN.add(key)
            if pending or added or erased:
                raise InterruptedError("操作已中断或部分生效，已停止后续修改，未自动重放。") from exc
            raise


async def add(turn, strokes, *, replace_mode="none"):
    turn.check()
    for name in ("ink_count", "ink_added", "ink_erased", "ink_batches"):
        if not hasattr(turn, name):
            setattr(turn, name, 0)
    win = turn.target
    original = getattr(turn, "page_identity", None)
    if turn.runtime.screen.allowed is not None or not original or not win:
        raise ValueError("没有已核实的可编辑页面，请先选择目标、调到眼前并重新观察")
    _authorize(turn, replace_mode, strokes)
    turn.identity(win)
    await turn.confirm(
        "在当前页清理或绘制可编辑笔迹" if replace_mode != "none" else "在当前页绘制可编辑笔迹"
    )
    abort = threading.Event()
    try:
        count, erased = await asyncio.to_thread(
            _run, turn, dict(win), original, strokes, abort, replace_mode
        )
    except InterruptedError as exc:
        raise ProtocolFailure(str(exc)) from exc
    finally:
        abort.set()
    turn.check()
    if not strokes:
        if not erased:
            raise ValueError("没有核实到图形变化。")
        return f"已在原页回读并核实：已擦除/清空本页 {erased} 处图形，请核对当前最新画面。"
    suffix = f"，并核实已擦除旧图形 {erased} 处" if erased else ""
    return f"已在原页回读新增的 {count} 笔{suffix}。请核对实际轮廓及剩余要求。"
