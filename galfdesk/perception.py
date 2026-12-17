"""Local observations in the current window; none of these functions can send input."""

import asyncio
import re
import time
import unicodedata

import cv2

from . import accessibility, turn_view
from .contract import contains_key, function, prop
from .desktop_screen import normal, point

_QUERY = prop("定位或核对的可见文字，不得含密码、密钥或验证码")
_CONDITION = prop("visible 确认文字可见，selected 确认控件处于选中状态", ["visible", "selected"])
TOOLS = [
    function(
        "inspect_region",
        "本地高清识别当前窗口矩形内的文字，返回全窗归一化坐标。只在需要读小字时使用。",
        {
            k: prop(label + "，窗口范围 0..1000", kind="integer")
            for k, label in (("x", "左"), ("y", "上"), ("end_x", "右"), ("end_y", "下"))
        },
    ),
    function(
        "find_element",
        "在当前窗口找控件。先查可访问性信息，缺少时用本地 OCR；只返回线索不点击。",
        {"query": _QUERY},
    ),
    function(
        "wait_for",
        "等待指定文字出现或控件选中。只读，不需要循环请求模型。",
        {
            "query": _QUERY,
            "condition": _CONDITION,
            "timeout_ms": prop("等待毫秒 100..3000，默认 1300", kind="integer"),
        },
        optional=["condition", "timeout_ms"],
    ),
    function(
        "verify",
        "核对当前窗口的文字或选中状态，不能以核验请求代替任务完成。",
        {"query": _QUERY, "condition": _CONDITION},
        optional=["condition"],
    ),
]
NAMES = frozenset(t["name"] for t in TOOLS)
_SENSITIVE = re.compile(
    r"密码|口令|验证码|私钥|密钥|支付|身份证|授权码|password|pin\b|passcode|secret|token|cookie|api[_ -]?key|https?://|\S+@\S+|\d{10,}",
    re.I,
)
_EXCLUDED = {"edit", "textbox", "combobox", "password", "spinner", "document"}


def _plain(s):
    return "".join(unicodedata.normalize("NFKC", s).casefold().split())


def same_probe(info, name, args):
    """Only identical immediate lookups. Waiting and region captures always run fresh."""
    return (
        name in ("verify", "find_element")
        and info.get("tool") == name
        and info.get("condition") == args.get("condition", "visible")
        and _plain(info["query"]) == _plain(args["query"])
    )


def read_scope(turn, jpeg, scope):
    """Keep evidence local to one authorized window frame and user revision."""
    target = turn.target
    window = getattr(turn.runtime.screen, "window", None)
    if not target or not jpeg or scope != "window" or not getattr(turn, "rectangle", None):
        return None
    if (
        getattr(turn.runtime.io, "target", None) != target["hwnd"]
        or window is None
        or window.hwnd != target["hwnd"]
        or window.pid != target["pid"]
        or turn.allowed(target["hwnd"]) != target
    ):
        return None
    return (
        dict(target),
        tuple(turn.rectangle),
        turn.speech_revision,
        getattr(turn, "dispatched_at", 0),
        getattr(window, "_epoch", None),
        window.serial,
        hash(jpeg),
    )


# Windows OCR separates every CJK character with a space ("加 入 购 物 车").
_CJK_GAP = re.compile(r"(?<=[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef])\s+(?=[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef])")


def _safe(value):
    if (
        not isinstance(value, str)
        or not value.strip()
        or _SENSITIVE.search(value)
        or contains_key(value)
    ):
        return ""
    return _CJK_GAP.sub("", " ".join(value.split()))[:96]


def validate(name, args):
    if name == "inspect_region":
        if args["x"] >= args["end_x"] or args["y"] >= args["end_y"]:
            raise ValueError("局部观察区域需要左上角和右下角")
    else:
        if len(args["query"]) > 96 or not _safe(args["query"]):
            raise ValueError("请给出简短且不含敏感信息的目标")
        if not 100 <= args.get("timeout_ms", 1300) <= 3000:
            raise ValueError("单次等待范围为 100 到 3000 毫秒")


def _box(rect, args):
    if "x" not in args:
        return rect
    x, y = point(rect, args["x"], args["y"])
    right, bottom = point(rect, args["end_x"], args["end_y"])
    if right - x < 4 or bottom - y < 4:
        raise ValueError("选定区域太小，请扩大观察范围。")
    return x, y, right - x + 1, bottom - y + 1


async def recognize(pixels, box, rect):
    """Recognition stays on the machine. Scale small regions before recognition."""
    from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage.streams import DataWriter

    ocr = OcrEngine.try_create_from_user_profile_languages()
    if ocr is None:
        raise ValueError("Windows 没有可用的本机文字识别语言")
    h, w = pixels.shape[:2]
    limit = min(2850, OcrEngine.max_image_dimension)
    factor = min(2.0, limit / max(w, h), max(1, 1150 / max(w, h)))
    if factor != 1:
        pixels = cv2.resize(
            pixels,
            None,
            fx=factor,
            fy=factor,
            interpolation=cv2.INTER_CUBIC if factor > 1 else cv2.INTER_AREA,
        )
    image = cv2.cvtColor(pixels, cv2.COLOR_BGR2BGRA)
    writer = DataWriter()
    try:
        writer.write_bytes(image.tobytes())
        bmp = SoftwareBitmap.create_copy_from_buffer(
            writer.detach_buffer(),
            BitmapPixelFormat.BGRA8,
            image.shape[1],
            image.shape[0],
            BitmapAlphaMode.IGNORE,
        )
        try:
            result = await ocr.recognize_async(bmp)
            lines = []
            for line in result.lines:
                label = _safe(line.text)
                if not label:
                    continue
                words = [(it.text, it.bounding_rect) for it in line.words]
                if not words:
                    continue
                bounds = [b for _, b in words]
                left = min(b.x for b in bounds)
                top = min(b.y for b in bounds)
                right = max(b.x + b.width for b in bounds)
                bottom = max(b.y + b.height for b in bounds)
                xy = normal(
                    rect,
                    box[0] + min(w - 1, round((left + right) / 2 / factor)),
                    box[1] + min(h - 1, round((top + bottom) / 2 / factor)),
                )
                lines.append({"text": label, "xy": list(xy), "source": "ocr"})
                if len(lines) >= 100:
                    break
            return lines
        finally:
            bmp.close()
    finally:
        writer.close()


def _ocr(pixels, box, rect):
    try:
        return asyncio.run(recognize(pixels, box, rect))
    except (ImportError, OSError, AttributeError, RuntimeError, cv2.error) as exc:
        raise ValueError("本机文字识别不可用，可改用最新画面的可见控件。") from exc


def _matches(nodes, query, selected):
    target = _plain(query)
    exact = []
    partial = []
    for item in nodes:
        if item.get("role") in _EXCLUDED or (selected and item.get("selected") is not True):
            continue
        label = _safe(item.get("name") or item.get("text"))
        if not label:
            continue
        normalized = _plain(label)
        if target not in normalized:
            continue
        found = {k: item[k] for k in ("role", "xy", "selected", "source") if k in item}
        found["text"] = label
        if normalized == target:
            exact.append(found)
        elif not selected:
            partial.append(found)
    return (exact or partial)[:8]


async def inspect(turn, name, args):
    turn.readback = None
    validate(name, args)
    target = dict(turn.target or {})
    if not target or not turn.rectangle:
        raise ValueError("请先选择目标窗口。")
    h = target["hwnd"]
    r = turn.runtime
    rect = tuple(turn.rectangle)
    revision = turn.speech_revision
    box = _box(rect, args)
    query = args.get("query", "")
    selected = args.get("condition") == "selected"
    until = time.perf_counter() + args.get("timeout_ms", 1300) / 1000

    def guard():
        turn.check()
        if (
            revision != turn.speech_revision
            or r.io.target != h
            or turn.allowed(h) != target
            or r.screen.window.hwnd != h
            or r.screen.window.pid != target["pid"]
            or tuple(r.io.window_rect(h)) != rect
        ):
            raise ValueError("观察时窗口或指令已变化，原结果已作废。")

    last_serial = None
    while True:
        guard()
        found = []
        if query:
            controls = await asyncio.wait_for(r.ui_query(accessibility.controls, h, rect, 128), 1.2)
            guard()
            clean = [
                {**x, "source": "control", "xy": list(normal(rect, x["x"], x["y"]))}
                for x in controls
                if "x" in x and "y" in x
            ]
            found = _matches(clean, query, selected)
        if not found and not selected:
            # Screen privacy and authorization checks also apply to local crops.
            jpeg, scope = await turn_view.evidence_frame(
                turn, after=getattr(turn, "dispatched_at", 0) or 0
            )
            guard()
            window = r.screen.window
            if scope == "window" and jpeg and window.serial != last_serial:
                last_serial = window.serial
                pixels = await window.crop(box)
                guard()
                if not await asyncio.to_thread(accessibility.private_scene, h):
                    labels = await asyncio.to_thread(_ocr, pixels, box, rect)
                    guard()
                    if window.serial == last_serial and not await asyncio.to_thread(
                        accessibility.private_scene, h
                    ):
                        guard()
                        found = _matches(labels, query, False) if query else labels[:16]
        if found or name != "wait_for" or time.perf_counter() >= until:
            break
        await asyncio.sleep(min(0.13, max(0.0, until - time.perf_counter())))
    guard()
    info = {"tool": name, "matches": found, "matched": bool(found), "coordinates": "window_0_1000"}
    if query:
        info.update(query=_safe(query), condition="selected" if selected else "visible")
    turn.readback = (target, rect, revision, info)
    if not found:
        return "没有取得对应证据，不能断言目标不存在。"
    return f"当前窗口匹配 {len(found)} 处，按新画面的控件和坐标核对。"


def take(turn):
    data = getattr(turn, "readback", None)
    turn.readback = None
    if data and data[:3] == (turn.target, tuple(turn.rectangle or ()), turn.speech_revision):
        return data[3]
    return None
