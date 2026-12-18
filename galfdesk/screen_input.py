"""Bind a physical action to a visible window and the evidence that selected it."""

import asyncio
import ctypes
import math
import os
import re
import threading
import time
from contextlib import contextmanager, nullcontext
from ctypes import wintypes

import cv2
import mss
import numpy as np
import pywintypes
import win32con as C
import win32gui as gui
import win32process

from . import accessibility, displays, keyboard_events, session_reasoning, turn_view
from .desktop_screen import normal, point
from .native import NativeDesktop, UserActive, _at, _physical


@contextmanager
def _passthrough_own_overlays(runtime, points=None):
    """Share short click-through leases across overlapping visibility and input checks."""
    excluded = getattr(getattr(runtime, "screen", None), "excluded", None) or ()
    if not excluded:
        yield
        return
    leases = getattr(runtime, "_overlay_leases", None)
    if leases is None:
        runtime._overlay_leases = leases = {}
    restored = []
    # A live runtime has an I/O provider. Synthetic style-only hosts do not
    # require a process lookup.
    verify_owner = getattr(runtime, "io", None) is not None
    try:
        for h in list(excluded):
            try:
                if type(h) is not int or h <= 0 or not gui.IsWindow(h) or not gui.IsWindowVisible(h):
                    continue
                if verify_owner and win32process.GetWindowThreadProcessId(h)[1] != os.getpid():
                    continue
                if h in leases:
                    leases[h][1] += 1
                    restored.append(h)
                    continue
                ex = gui.GetWindowLong(h, C.GWL_EXSTYLE)
                if not (ex & C.WS_EX_TRANSPARENT):
                    added = (C.WS_EX_LAYERED | C.WS_EX_TRANSPARENT) & ~ex
                    gui.SetWindowLong(h, C.GWL_EXSTYLE, ex | added)
                    leases[h] = [added, 1]
                    restored.append(h)
            except (OSError, pywintypes.error):
                continue
        yield
    finally:
        for h in restored:
            leases[h][1] -= 1
            if leases[h][1]:
                continue
            added, _ = leases.pop(h)
            try:
                if gui.IsWindow(h) and (
                    not verify_owner or win32process.GetWindowThreadProcessId(h)[1] == os.getpid()
                ):
                    current = gui.GetWindowLong(h, C.GWL_EXSTYLE)
                    gui.SetWindowLong(h, C.GWL_EXSTYLE, current & ~added)
            except (OSError, pywintypes.error):
                pass


POINTER = {"click_control", "click_point", "move", "drag", "scroll"}
SYSTEM_KEYS = keyboard_events.SYSTEM_KEYS
_CHANGED = "落点或前台已变化，未点击，请重新观察"
_LOST_CONTROL = "原控件已移动或消失，未操作"


def _point_on_display(rect, xy):
    """Check a point against physical display coverage, including gaps at mixed DPI."""
    left, top, width, height = rect
    x, y = xy
    if (
        type(x) is not int
        or type(y) is not int
        or not left <= x < left + width
        or not top <= y < top + height
    ):
        raise ValueError(_CHANGED)
    layout = displays.current()
    if layout is None:
        return None
    display = layout.at(x, y)
    if not display:
        raise ValueError(_CHANGED)
    return display


def _same_control(api, lib, win, xy, hint, embedded_pid=None):
    """Read the UIA hit chain only when the action explicitly references an observed ID."""
    root = api.ElementFromHandle(win["hwnd"])
    if not root or root.CurrentProcessId != win["pid"]:
        return False
    cursor = api.ElementFromPoint(wintypes.POINT(*xy))
    if embedded_pid and (
        not cursor or cursor.CurrentProcessId != embedded_pid or not _within_window(api, cursor, win)
    ):
        return False
    matched = False
    document = hint.get("expected_document")
    for _ in range(accessibility._MAX_DEPTH):
        if (
            not cursor
            or not cursor.CurrentProcessId
            or cursor.CurrentProcessId not in (win["pid"], embedded_pid)
            or cursor.CurrentIsPassword
            or cursor.CurrentIsOffscreen
            or accessibility._SENSITIVE.search(cursor.CurrentClassName or "")
        ):
            return False
        if api.CompareElements(cursor, root):
            return matched and not document
        if matched and document and cursor.CurrentControlType == lib.UIA_DocumentControlTypeId:
            value = accessibility._pattern(cursor, lib, "Value")
            if not value or not value.CurrentIsReadOnly or value.CurrentValue != document:
                return False
            document = None
        if not matched and tuple(cursor.GetRuntimeId() or ()) == tuple(hint["runtime_id"]):
            if not cursor.CurrentIsEnabled or not accessibility._contains(
                cursor.CurrentBoundingRectangle, *xy
            ):
                return False
            if hint.get("role") not in {"edit", "combobox", "document", "textbox", "spinner", "slider"}:
                if cursor.CurrentControlType in {
                    lib.UIA_EditControlTypeId,
                    lib.UIA_ComboBoxControlTypeId,
                    lib.UIA_DocumentControlTypeId,
                }:
                    return False
                if accessibility._label(cursor) != hint.get("name"):
                    return False
            if hint.get("expected_href"):
                if cursor.CurrentControlType != lib.UIA_HyperlinkControlTypeId:
                    return False
                href = accessibility._pattern(cursor, lib, "Value")
                if not href or href.CurrentValue != hint["expected_href"]:
                    return False
            matched = True
        cursor = api.RawViewWalker.GetParentElement(cursor)
    return False


def _embedded_control(api, lib, win, xy, pid):
    """The native child and its accessible provider must agree on the hit."""
    node = api.ElementFromPoint(wintypes.POINT(*xy))
    return bool(
        node
        and node.CurrentProcessId == pid
        and not node.CurrentIsOffscreen
        and node.CurrentIsEnabled
        and accessibility._contains(node.CurrentBoundingRectangle, *xy)
        and _within_window(api, node, win)
    )


class _EmbeddedHits:
    """Authenticated anchor hits for a single gesture, never shared across turns."""

    def __init__(self, win, positions):
        self.win = win
        self.anchors = frozenset(positions)
        self.pinned = {}
        self.children = {}
        for position in positions:
            leaf = _at(wintypes.POINT(*position))
            if not leaf:
                raise ValueError(_CHANGED)
            pid = win32process.GetWindowThreadProcessId(leaf)[1]
            if pid != win["pid"]:
                token = self._child(leaf, pid)
                self.children[leaf] = token
                self.pinned[position] = token

    def _child(self, leaf, pid):
        from .background import _birth

        root = self.win["hwnd"]
        if (
            not pid
            or pid in (self.win["pid"], os.getpid())
            or leaf == root
            or not gui.IsChild(root, leaf)
            or gui.GetAncestor(leaf, C.GA_ROOT) != root
            or not gui.IsWindowVisible(leaf)
            or not gui.IsWindowEnabled(leaf)
            or not gui.GetWindowLong(leaf, C.GWL_STYLE) & C.WS_CHILD
            or gui.GetWindowLong(leaf, C.GWL_EXSTYLE) & C.WS_EX_TRANSPARENT
        ):
            raise ValueError(_CHANGED)
        kind = gui.GetClassName(leaf)
        if accessibility._SENSITIVE.search(kind) or (
            accessibility._INPUT_CLASS.match(kind)
            and gui.GetWindowLong(leaf, C.GWL_STYLE) & C.ES_PASSWORD
        ):
            raise ValueError("受保护的输入区域")
        thread, owner = win32process.GetWindowThreadProcessId(leaf)
        if owner != pid:
            raise ValueError(_CHANGED)
        return leaf, pid, thread, kind, _birth(pid)

    def host_hit(self, xy):
        return xy not in self.pinned

    def permits(self, xy, pid):
        leaf = _at(wintypes.POINT(*xy))
        token = self.children.get(leaf)
        return bool(
            token
            and (xy not in self.anchors or self.pinned.get(xy) == token)
            and token == self._child(leaf, pid)
        )

    def validate(self):
        for xy, token in self.pinned.items():
            pid = token[1]
            try:
                if (
                    not self.permits(xy, pid)
                    or not accessibility._query(_embedded_control, self.win, xy, pid)
                    or not self.permits(xy, pid)
                ):
                    raise ValueError(_CHANGED)
            except (*accessibility._UI_ERROR, AttributeError, TypeError) as exc:
                raise ValueError(_CHANGED) from exc


def _patch_bounds(rect, xy):
    display = _point_on_display(rect, xy)
    left, top, w, h = rect
    x, y = xy
    right, bottom = left + w, top + h
    if display:
        x1, y1, x2, y2 = display.bounds
        left, top = max(left, x1), max(top, y1)
        right, bottom = min(right, x2), min(bottom, y2)
    scale = display.scale if display else 1.0
    dx, dy = round(38 * scale), round(23 * scale)
    a, b = max(left, x - dx), max(top, y - dy)
    width = min(right, x + dx + 1) - a
    height = min(bottom, y + dy + 1) - b
    if min(width, height) < 10:
        raise ValueError(_CHANGED)
    return a, b, width, height, scale


def _patch(reader, rect, xy):
    a, b, width, height, scale = _patch_bounds(rect, xy)
    pixels = reader.grab(dict(left=a, top=b, width=width, height=height))
    gray = cv2.cvtColor(np.asarray(pixels), cv2.COLOR_BGRA2GRAY)
    if scale > 1:
        return cv2.resize(
            gray, (round(width / scale), round(height / scale)), interpolation=cv2.INTER_AREA
        )
    return gray


def _aligned(reference, rect, xy, visible):
    """Compare like areas of a scaled window frame and the actual physical display."""
    left, top, width, height = rect
    x, y, w, h, _ = _patch_bounds(rect, xy)
    fh, fw = reference.shape[:2]
    xs = round((x - left) * fw / width)
    ys = round((y - top) * fh / height)
    xe = round((x + w - left) * fw / width)
    ye = round((y + h - top) * fh / height)
    crop = reference[ys:ye, xs:xe]
    if not crop.size or not visible.size:
        return False
    size = (min(32, crop.shape[1]), min(20, crop.shape[0]))
    delta = cv2.absdiff(
        cv2.resize(crop, size, interpolation=cv2.INTER_AREA),
        cv2.resize(visible, size, interpolation=cv2.INTER_AREA),
    )
    # Reject a covered/replaced surface, not subpixel font hinting, JPEG
    # artefacts, or a small focus/hover decoration.
    return np.mean(delta > 52) < 0.38 and np.mean(delta > 105) < 0.20


def _different(old, new):
    if old.shape != new.shape:
        return True
    # Ignore hover shading or a blinking caret on the same control, retain moved text/overlays.
    delta = cv2.absdiff(old, new)
    if np.mean(delta > 28) < 0.14:
        return False

    def edges(a):
        return cv2.Canny(a, 48, 112)

    return np.mean(delta > 62) > 0.4 or np.mean(cv2.absdiff(edges(old), edges(new)) > 0) > 0.16


@_physical()
def _send(turn, win, rect, action, xy, options, revision, abort):
    from .physical_pointer import perform

    r = turn.runtime
    options = dict(options)
    hint = options.pop("hint", None)
    reference = options.pop("reference", None)
    positions = tuple(
        dict.fromkeys(
            pt for pt in (xy, options.get("end"), *(options.get("points") or ())) if pt is not None
        )
    )

    def cancelled():
        return (
            not r.armed
            or abort.is_set()
            or getattr(r, "hold_until", 0) > time.monotonic()
            or r.worker_stopped(turn, abort)
            or r.fence.is_set()
            or turn.generation != r.generation
            or turn.speech_revision != revision
            or turn.outdated_action()
            or not displays.usable(turn.display_revision)
            or r.io.target != win["hwnd"]
            or not r.screen.permitted(win["hwnd"])
        )

    if cancelled():
        raise InterruptedError
    embedded = None
    if isinstance(r.io, NativeDesktop):
        try:
            hits = _EmbeddedHits(win, positions)
        except pywintypes.error as exc:
            raise ValueError(_CHANGED) from exc
        if hits.pinned:
            embedded = options["embedded"] = hits
    gray = None
    wheel = action in ("scroll", "hscroll")
    if reference and not wheel:
        gray = cv2.imdecode(np.frombuffer(reference, np.uint8), cv2.IMREAD_GRAYSCALE)
        if gray is None:
            raise ValueError(_CHANGED)
    # A wheel event does not need to create a second capture engine.
    with nullcontext() if wheel else mss.MSS() as reader:
        samples = {}

        def validate():
            if cancelled():
                raise InterruptedError
            if r.io.foreground() != win["hwnd"] or r.io.window_info(win["hwnd"]) != win:
                raise ValueError(_CHANGED)
            for pos in positions:
                if r.io.window_at(*pos) != win["hwnd"]:
                    raise ValueError(_CHANGED)
            if embedded:
                embedded.validate()
            # A hover preview may change pixels during pointer travel. Wheel
            # events still require the same live window, geometry and hit test.
            if wheel:
                return
            if samples and hint and hint.get("runtime_id"):
                try:
                    child = embedded.pinned.get(xy) if embedded else None
                    if not accessibility._query(
                        _same_control, win, xy, hint, child[1] if child else None
                    ):
                        raise ValueError(_LOST_CONTROL)
                except (*accessibility._UI_ERROR, AttributeError, TypeError) as exc:
                    raise ValueError(_LOST_CONTROL) from exc
            last = options.get("end") or (options["points"][-1] if options.get("points") else None)
            for pos in (xy, last):
                if pos is None:
                    continue
                patch = _patch(reader, rect, pos)
                if pos not in samples and gray is not None and not _aligned(gray, rect, pos, patch):
                    raise ValueError(_CHANGED)
                if pos in samples and _different(samples[pos], patch):
                    raise ValueError(_CHANGED)
                samples.setdefault(pos, patch)

        perform(r.io, win, rect, action, xy, cancelled=cancelled, check=validate, **options)


async def _autobind_from_desktop(turn, args):
    """When viewing the un-bound full desktop, bind the window under (x, y) automatically."""
    r = turn.runtime
    desktop = getattr(r.screen, "desktop", None)
    if (
        turn.target
        or "x" not in args
        or "y" not in args
        or desktop is None
        or r.screen.allowed is not None
        or getattr(turn, "decision_frame", None) is not None
    ):
        return None
    revision = turn.speech_revision
    desk_rect = tuple(getattr(desktop, "rect", None) or r.io.virtual_rect())
    if desk_rect != tuple(r.io.virtual_rect()) or not displays.usable(turn.display_revision):
        raise ValueError(_CHANGED)
    xy = point(desk_rect, args["x"], args["y"])
    _point_on_display(desk_rect, xy)
    hwnd = r.io.window_at(*xy)
    win = turn.allowed(hwnd) if hwnd else None
    if not win:
        return None
    original = r.io.window_rect(hwnd)
    _point_on_display(original, xy)
    turn.dispatch_check()
    await r.focus(turn, win)
    turn.dispatch_check()
    if (
        turn.speech_revision != revision
        or not displays.usable(turn.display_revision)
        or r.screen.desktop is not desktop
        or tuple(r.io.virtual_rect()) != desk_rect
        or r.io.target != hwnd
        or r.io.window_at(*xy) != hwnd
        or r.io.window_info(hwnd) != win
        or r.io.window_rect(hwnd) != original
    ):
        raise ValueError(_CHANGED)
    turn.target = win
    turn.rectangle = original
    turn._desktop_bound_hit = True
    return xy


async def perform(turn, action, xy, **options):
    r = turn.runtime
    if not r.system_pointer or not r.armed or not turn.target:
        raise ValueError("没有绑定可操作的窗口")
    win = dict(turn.target)
    h = turn.identity(win)
    revision = turn.speech_revision
    original = turn.rectangle
    desktop_hit = bool(getattr(turn, "_desktop_bound_hit", False))
    turn._desktop_bound_hit = False
    _point_on_display(original, xy)
    if r.io.foreground() != h:
        await turn.present_selected(win)
        turn.dispatch_check()
        if turn.rectangle != original or r.io.foreground() != h:
            raise ValueError(_CHANGED)
    turn.identity(win)
    if not r.screen.permitted(h) or r.io.window_info(h) != win:
        raise ValueError(_CHANGED)
    with _passthrough_own_overlays(r, (xy, options.get("end"), *(options.get("points") or ()))):
        turn.hit(xy)
        if options.get("end") is not None:
            turn.hit(options["end"])
        for pt in options.get("points") or ():
            turn.hit(pt)
        # Refuse coordinates from the combined/other view. A live voice tool has
        # no Planner image, so use the latest independently screened bound frame.
        reference = getattr(turn, "decision_frame", None)
        if not reference:
            after_ts = 0 if desktop_hit else getattr(turn, "effect_at", 0)
            reference, scope = await turn_view.evidence_frame(turn, after=after_ts)
            if not reference or scope != "window":
                raise ValueError("尚无可核实的新画面，未点击，请重新观察")
        turn.dispatch_check()
        await r.before_action(turn)
        turn.dispatch_check()
        check_args = dict(zip(("x", "y"), normal(original, *xy), strict=True))
        last = options.get("end") or (options["points"][-1] if options.get("points") else None)
        if last:
            check_args.update(zip(("end_x", "end_y"), normal(original, *last), strict=True))
        if action not in ("scroll", "hscroll") and await session_reasoning.outdated(
            turn, "drag" if last else "click_point", check_args, reference
        ):
            raise ValueError(_CHANGED)
        turn.identity(win)
        if turn.speech_revision != revision:
            raise ValueError("原语音决定已失效，未点击")
        if action in ("scroll", "hscroll"):
            from .scroll_evidence import sample

            axis = action == "hscroll"
            pos = await sample(turn, xy, axis)
            turn._wheel_origin = (xy, axis, original, pos) if pos else None
            turn.dispatch_check()
            turn.identity(win)
        turn.first_action = turn.first_action or time.perf_counter()
        if action not in ("scroll", "hscroll"):
            options["reference"] = reference
        abort = threading.Event()
        show = getattr(r, "pointer", None)
        if callable(show) and action != "stroke":
            # The visible AI cursor travels to the same point as the real one (display only).
            try:
                show(xy[0], xy[1], "click" if action == "click" else action, win["hwnd"])
            except Exception:  # noqa: BLE001 - the cursor animation never blocks an action
                pass
        try:
            await asyncio.get_running_loop().run_in_executor(
                r.operator, _send, turn, win, original, action, xy, options, revision, abort
            )
        finally:
            abort.set()
    turn.check()
    turn.system_inputs = getattr(turn, "system_inputs", 0) + 1
    turn.dispatched_at = time.perf_counter()
    if hasattr(r.screen, "window"):
        r.screen.window.previous = None
    if _typing_point(action, options):
        turn._clicked_focus = (h, turn.dispatched_at, xy, win["pid"], original)
        turn._clicked_revision = revision
    else:
        turn._clicked_focus = None


_NOT_TYPING_TARGETS = frozenset(
    ("button", "splitbutton", "menuitem", "hyperlink", "listitem", "treeitem", "tabitem", "checkbox",
     "radiobutton", "headeritem")
)
def _typing_point(action, options):
    """Does this click show where typing lands next? A plain left click on a field or on an
    unknown point does; a button, menu item, link or list row never does (a Rename button
    opens its editor elsewhere)."""
    hint = options.get("hint") or {}
    return (
        action == "click"
        and options.get("button", "left") == "left"
        and options.get("count", 1) == 1
        and not options.get("modifiers")
        and hint.get("role") not in _NOT_TYPING_TARGETS
    )


_VIEW_MARGIN = 12


def _fits(box, rect, margin=_VIEW_MARGIN):
    left, top, width, height = rect
    return (
        box[0] >= left + margin
        and box[2] <= left + width - margin
        and box[1] >= top + margin
        and box[3] <= top + height - margin
    )


async def _into_view(turn, elem, rect):
    """Bring a partly hidden control fully into view before a physical click or typing.

    Long pages leave fields half below the window edge, where a click lands on the frame
    and is refused. Try the provider's ScrollIntoView, then the wheel. The click that
    follows still re-checks the control's identity at the new point.
    """
    if not elem or not elem.get("runtime_id") or not rect or not turn.target:
        return elem
    hwnd = turn.target["hwnd"]
    query = turn.runtime.ui_query
    try:
        box = await query(accessibility.control_box, hwnd, elem)
        if not box or _fits(box, rect):
            return elem
        moved = await query(accessibility.scroll_into_view, hwnd, elem)
        if moved and moved != box:
            box = moved
        if not _fits(box, rect):
            left, top, width, height = rect
            below = box[3] - (top + height - _VIEW_MARGIN)
            above = (top + _VIEW_MARGIN) - box[1]
            overflow = below if below > 0 else -above
            steps = max(1, min(10, math.ceil(abs(overflow) / 100)))
            anchor = (min(max(elem["x"], left + 40), left + width - 40), top + int(height * 0.6))
            await perform(turn, "scroll", anchor, steps=steps if overflow > 0 else -steps)
            await asyncio.sleep(0.15)
            box = await query(accessibility.control_box, hwnd, elem)
            if not box:
                return elem
    except (ValueError, InterruptedError, OSError, *accessibility._UI_ERROR):
        return elem
    center = ((box[0] + box[2]) // 2, (box[1] + box[3]) // 2)
    return {**elem, "x": center[0], "y": center[1]} if _fits(box, rect, 0) else elem


async def pointer_action(turn, name, args, elem):
    direct_xy = None
    if not turn.target and name in ("click_point", "move", "scroll"):
        direct_xy = await _autobind_from_desktop(turn, args)
    rect = turn.rectangle
    if not rect or not turn.target:
        raise ValueError("先绑定目标窗口并观察最新画面")
    if "id" in args:
        if not elem:
            raise ValueError("原控件已移动或消失，未操作")
        elem = await _into_view(turn, elem, rect)
        xy = (elem["x"], elem["y"])
    elif direct_xy is not None:
        xy = direct_xy
    elif "x" in args:
        xy = point(rect, args["x"], args["y"])
    elif name == "scroll":
        xy = point(rect, 500, 500)
    else:
        raise ValueError("缺少落点")
    with _passthrough_own_overlays(turn.runtime, (xy,)):
        turn.hit(xy)
    await turn.confirm("操作当前可见窗口", xy=xy)
    if name in ("click_point", "click_control"):
        button = args.get("button", "left")
        modifiers = args.get("modifiers")
        if modifiers is not None and (modifiers not in ("ctrl", "shift") or button != "left"):
            raise ValueError("修饰键只用于左键单击加选，可选 ctrl 或 shift")
        clip_button = bool(
            button == "left" and not modifiers and elem and _CLIP_BUTTON.match(elem.get("name") or "")
        )
        paste = (
            keyboard_events.paste_authorized(turn)
            if button == "left" and elem and keyboard_events.PASTE_COMMAND.match(elem.get("name") or "")
            else None
        )
        before = keyboard_events.clipboard_sequence() if clip_button else None
        await perform(
            turn,
            "click",
            xy,
            button=button if button in ("right", "middle") else "left",
            count=2 if button == "double" else 1,
            **({"modifiers": modifiers} if modifiers else {}),
            **({"hint": elem} if elem and elem.get("runtime_id") else {}),
        )
        if paste:
            keyboard_events.paste_done(turn, *paste)
        if modifiers:
            return f"已按住 {modifiers} 点击，请从画面核对选中项。"
        if clip_button and await _own_clipboard(turn, before):
            return "已点击剪切或复制，剪贴板已更新，未读取或记录其内容。"
        return "系统鼠标已点击，请核对实际界面变化。"
    if name == "scroll":
        await perform(turn, "scroll", xy, steps=args["steps"])
        return "系统鼠标已滚动，请核对内容变化。"
    if name == "drag":
        await perform(turn, "drag", xy, end=point(rect, args["end_x"], args["end_y"]))
        return "系统鼠标已拖动，请核对结果。"
    if name == "move":
        await perform(turn, "move", xy)
        return "系统鼠标已移动到指定位置。"
    raise ValueError("未知鼠标动作")


# A toolbar or menu Cut/Copy command ("剪切", "复制(C)", "Copy"), not "复制路径".
_CLIP_BUTTON = re.compile(r"^(?:剪切|复制|cut|copy)\s*(?:$|[(（])", re.I)


async def _own_clipboard(turn, before):
    """A Cut/Copy button this turn clicked changed the clipboard: its content is the turn's own."""
    for delay in (0.0, 0.03, 0.06, 0.12):
        if delay:
            await asyncio.sleep(delay)
        current = keyboard_events.clipboard_sequence()
        if current and current != before:
            turn._copy_attempted = True
            turn._copied_stamp = current
            return True
    return False


async def stroke_action(turn, points):
    if not points or len(points) < 2:
        raise ValueError("连续笔迹至少需要两个点")
    await turn.confirm("在当前画布绘制连续笔迹", xy=points[0])
    await perform(turn, "stroke", points[0], points=tuple(points))
    return "系统鼠标已绘制连续笔迹"


def _non_editable_control(lib, ctrl_type, aria):
    if aria in ("button", "link", "checkbox", "radio", "menuitem", "tab", "switch"):
        return True
    blocked = {
        getattr(lib, f"UIA_{name}ControlTypeId", None)
        for name in (
            "Button",
            "Hyperlink",
            "CheckBox",
            "RadioButton",
            "MenuItem",
            "TabItem",
            "TitleBar",
            "MenuBar",
            "ToolBar",
            "ScrollBar",
            "SplitButton",
        )
    }
    blocked.discard(None)
    return ctrl_type in blocked


def _within_window(api, node, win):
    base = api.ElementFromHandle(win["hwnd"])
    if not base or base.CurrentProcessId != win["pid"] or base.CurrentIsPassword:
        return False
    same_pid = node.CurrentProcessId == win["pid"]
    if same_pid and api.CompareElements(node, base):
        return True
    walker = getattr(api, "RawViewWalker", None)
    if walker is None:
        return False
    cursor = node
    reached_host_pid = same_pid
    for _ in range(accessibility._MAX_DEPTH):
        if (
            not cursor
            or cursor.CurrentIsPassword
            or accessibility._SENSITIVE.search(getattr(cursor, "CurrentClassName", "") or "")
        ):
            return False
        if cursor.CurrentProcessId == win["pid"]:
            reached_host_pid = True
        elif reached_host_pid or cursor.CurrentProcessId != node.CurrentProcessId:
            return False
        if api.CompareElements(cursor, base):
            return reached_host_pid
        cursor = walker.GetParentElement(cursor)
    return False


class _NoAutomation(Exception):
    """No usable provider. Only a separate, verifiable native focus can substitute."""


def _clicked_point(clicked):
    return isinstance(clicked, tuple) and len(clicked) == 2


def _native_focus(win, *, clicked=False, editing=False):
    """Recheck the foreground input queue when an app exposes no UIA provider."""
    state = accessibility._ThreadInfo()
    state.size = ctypes.sizeof(state)
    root = win["hwnd"]
    if (
        not ctypes.windll.user32.GetGUIThreadInfo(0, ctypes.byref(state))
        or not state.focus
        or state.menu
        or state.move
        or gui.GetForegroundWindow() != root
    ):
        raise ValueError("无法核实当前键盘焦点")
    focus = state.focus
    tid, pid = win32process.GetWindowThreadProcessId(focus)
    if (
        pid != win["pid"]
        or gui.GetAncestor(focus, C.GA_ROOT) != root
        or not gui.IsWindowEnabled(focus)
        or not gui.IsWindowVisible(focus)
    ):
        raise ValueError("焦点不属于当前窗口")
    cls = gui.GetClassName(focus)
    if accessibility._SENSITIVE.search(cls) or accessibility._native_password():
        raise ValueError("受保护的输入区域")
    if editing:
        edit = bool(accessibility._INPUT_CLASS.match(cls))
        if edit and gui.GetWindowLong(focus, C.GWL_STYLE) & (C.ES_PASSWORD | C.ES_READONLY):
            raise ValueError("输入区只读或受保护")
        caret = bool(
            state.caret
            and (state.caret == focus or gui.IsChild(focus, state.caret))
            and win32process.GetWindowThreadProcessId(state.caret)[1] == pid
        )
        hit = _at(wintypes.POINT(*clicked)) if _clicked_point(clicked) else None
        if _clicked_point(clicked) and (
            not hit
            or (hit != focus and not gui.IsChild(focus, hit))
            or win32process.GetWindowThreadProcessId(hit)[1] != pid
        ):
            raise ValueError("焦点控件不再包含原落点")
        if cls.casefold() in {"button", "static", "syslink", "scrollbar", "toolbarwindow32"}:
            raise ValueError("当前焦点不是编辑控件")
        if not (edit or caret or hit == focus):
            raise ValueError("没有可核实的编辑焦点")
    return ("native", focus, tid, pid, cls)


def _editor(api, lib, win, expected, verify, clicked_focus=False, submitting=False):
    """Return only field identity and an optional equality bit, never the contents."""
    node = api.GetFocusedElement()
    if not node:
        raise _NoAutomation
    if (
        node.CurrentIsPassword
        or not node.CurrentIsEnabled
        or node.CurrentIsOffscreen
        or accessibility._SENSITIVE.search(node.CurrentClassName or "")
    ):
        raise ValueError("无法确认普通编辑区，未输入")
    if not _within_window(api, node, win):
        raise ValueError("无法确认输入框归属，未输入")
    rid = tuple(node.GetRuntimeId() or ())
    if not rid:
        raise _NoAutomation
    inside_target = bool(
        expected and rid != tuple(expected) and _descends_from(api, node, tuple(expected))
    )
    if inside_target:
        # The focus is a part of the target: a date or time field's year, month or day
        # segment. Keep the target's identity so typing that hops from segment to segment
        # stays inside it; the read-back below still compares only what it can see.
        rid = tuple(expected)
    rerouted = expected and rid != tuple(expected)
    if rerouted and not _clicked_point(clicked_focus):
        raise ValueError("输入框焦点与目标不一致")
    pattern = accessibility._pattern(node, lib, "Value")
    if pattern and pattern.CurrentIsReadOnly:
        raise ValueError("当前输入区域为只读")
    ctrl_type = getattr(node, "CurrentControlType", None)
    aria = (getattr(node, "CurrentAriaRole", "") or "").lower()
    klass = getattr(node, "CurrentClassName", "") or ""
    if _non_editable_control(lib, ctrl_type, aria):
        raise ValueError("焦点是非编辑控件，未输入")
    native_edit = ctrl_type in (
        getattr(lib, "UIA_EditControlTypeId", None),
        getattr(lib, "UIA_ComboBoxControlTypeId", None),
    )
    writable_value = bool(pattern and not getattr(pattern, "CurrentIsReadOnly", True))
    text_edit = bool(
        hasattr(lib, "UIA_TextEditPatternId") and accessibility._pattern(node, lib, "TextEdit")
    )
    semantic_edit = (
        aria in ("textbox", "searchbox", "combobox", "spinbutton")
        or bool(accessibility._INPUT_CLASS.match(klass))
        or writable_value
        or text_edit
    )
    # A click on an editor shell can mount a fresh inner text box. It has to
    # cover the exact click and have its own editable semantics. Never use
    # this exception for the subsequent read-back or submit.
    if _clicked_point(clicked_focus) and not inside_target:
        if not accessibility._contains(node.CurrentBoundingRectangle, *clicked_focus):
            raise ValueError("输入焦点已离开点击位置")
        if rerouted and not (native_edit or semantic_edit):
            raise ValueError("未找到与原落点相符的输入框")
    custom_focused = bool(clicked_focus)
    editable = native_edit or semantic_edit or custom_focused
    if not editable:
        info = accessibility._ThreadInfo()
        info.size = ctypes.sizeof(info)
        if (
            not ctypes.windll.user32.GetGUIThreadInfo(0, ctypes.byref(info))
            or not info.caret
            or gui.GetAncestor(info.caret, C.GA_ROOT) != win["hwnd"]
            or win32process.GetWindowThreadProcessId(info.caret)[1] != win["pid"]
        ):
            raise ValueError("当前窗口没有已核实的编辑焦点，请先点击输入框")
    matched = bool(
        verify is not None
        and pattern
        and (pattern.CurrentValue or "").replace("\r\n", "\n").replace("\r", "\n") == verify
    )
    if submitting and pattern and not matched:
        raise ValueError("输入内容与提交目标不符")
    return rid, matched


_DATE_TEXT = re.compile(r"^\s*(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?\s*$")
_SEGMENT = {"年": "year", "月": "month", "日": "day", "year": "year", "month": "month", "day": "day"}


def _date_parts(text):
    m = _DATE_TEXT.match(str(text or ""))
    if not m:
        return None
    year, month, day = (int(g) for g in m.groups())
    return {"year": f"{year:04d}", "month": f"{month:02d}", "day": f"{day:02d}"} if 1 <= month <= 12 and 1 <= day <= 31 else None


def _segment_kind(node):
    name = (node.CurrentName or "").strip().lower()
    head = name.split()[0] if name.split() else ""
    return _SEGMENT.get(head)


def _date_order(api, lib, win):
    """The segment order of the date field that has the focus (year, month, day in a zh-CN
    browser; month, day, year elsewhere), or None when the focus is not a date segment."""
    node = api.GetFocusedElement()
    if not node or _segment_kind(node) is None or not _within_window(api, node, win):
        return None
    walker = api.RawViewWalker
    parent = walker.GetParentElement(node)
    for _ in range(3):  # the segments sit a level or two below the field
        if not parent:
            return None
        kinds, child = [], walker.GetFirstChildElement(parent)
        while child:
            kind = _segment_kind(child)
            if kind:
                kinds.append(kind)
            child = walker.GetNextSiblingElement(child)
        if sorted(kinds) == ["day", "month", "year"]:
            return kinds
        parent = walker.GetParentElement(parent)
    return None


def _type_date(win, rid, date, order, device, check, proof):
    """Type a date segment by segment (digits, then Right), so a six-digit year field never
    swallows the month. The read-back compares each segment's own value."""
    for i, kind in enumerate(order):
        check()
        _field(win, rid, clicked_focus=proof)
        device.type_text(date[kind])
        if i < len(order) - 1:
            check()
            device.press("right")
    time.sleep(0.05)
    try:
        values = accessibility._query(_date_values, win)
    except (accessibility.comtypes.COMError, OSError, ValueError):
        values = None
    return values == {k: int(v) for k, v in date.items()}


def _date_values(api, lib, win):
    node = api.GetFocusedElement()
    walker = api.RawViewWalker
    parent = walker.GetParentElement(node) if node else None
    values = {}
    child = walker.GetFirstChildElement(parent) if parent else None
    while child:
        kind = _segment_kind(child)
        if kind:
            pattern = accessibility._pattern(child, lib, "RangeValue")
            try:
                values[kind] = int(round(pattern.CurrentValue)) if pattern else None
            except (TypeError, ValueError):
                values[kind] = None
        child = walker.GetNextSiblingElement(child)
    return values


def _descends_from(api, node, rid, depth=6):
    """`node` lies inside the element with runtime id `rid` (a few levels at most)."""
    walker = getattr(api, "RawViewWalker", None)
    if walker is None:
        return False
    cursor = node
    for _ in range(depth):
        try:
            cursor = walker.GetParentElement(cursor)
        except Exception:  # noqa: BLE001 - a vanished element is not an ancestor
            return False
        if not cursor:
            return False
        try:
            if tuple(cursor.GetRuntimeId() or ()) == rid:
                return True
        except Exception:  # noqa: BLE001
            return False
    return False


def _safe_key_focus(api, lib, win):
    """Ensure keyboard shortcuts never land in a password or sensitive field."""
    node = api.GetFocusedElement()
    if not node:
        raise _NoAutomation
    if (
        node.CurrentIsPassword
        or not node.CurrentIsEnabled
        or node.CurrentIsOffscreen
        or accessibility._SENSITIVE.search(node.CurrentClassName or "")
    ):
        raise ValueError("受保护的输入区域")
    if not _within_window(api, node, win):
        raise ValueError("快捷键焦点不属于已核实窗口")
    rid = tuple(node.GetRuntimeId() or ())
    if not rid:
        raise _NoAutomation
    return rid


def _field(win, expected=None, verify=None, *, clicked_focus=False, submitting=False):
    try:
        if accessibility._native_password():
            raise ValueError("受保护的输入区域")
        native = bool(expected and expected[0] == "native")
        if not native:
            try:
                return accessibility._query(_editor, win, expected, verify, clicked_focus, submitting)
            except (_NoAutomation, accessibility.comtypes.COMError, OSError, AttributeError):
                if expected:
                    raise ValueError("原输入框暂时无法核验") from None
        token = _native_focus(win, clicked=clicked_focus, editing=True)
        if native and token != expected:
            raise ValueError("原生输入焦点已变化")
        return token, False
    except Exception as exc:
        raise ValueError("未确认普通可编辑输入框，未向其他区域发送按键") from exc


# Keys that only close or move inside a menu; Enter (which activates an item) is not one.
_MENU_KEYS = frozenset({"esc", "escape", "up", "down", "left", "right", "home", "end"})


def _target_popup(win):
    """A visible menu or flyout the target window itself opened: owned by it in the same
    process, or a classic #32768 menu on its thread."""
    try:
        hwnd = win["hwnd"]
        thread, pid = win32process.GetWindowThreadProcessId(hwnd)
        found = []

        def visit(h, _):
            if h != hwnd and gui.IsWindowVisible(h):
                h_thread, h_pid = win32process.GetWindowThreadProcessId(h)
                menu = gui.GetClassName(h) == "#32768" and h_thread == thread
                if h_pid == pid and (menu or gui.GetWindow(h, C.GW_OWNER) == hwnd):
                    found.append(h)
            return True

        gui.EnumWindows(visit, None)
        return found[0] if found else None
    except pywintypes.error:
        return None


def _menu_key_focus(win):
    """Escape and arrow keys for a menu the target opened. Its focused item reports itself
    offscreen and sits outside the window's tree, so the field check refused even Escape and
    the menu could not be closed."""
    try:
        return _check_key_focus(win)
    except ValueError:
        if accessibility._native_password():
            raise
        popup = _target_popup(win)
        if popup:
            return ("menu", popup)
        raise


def _check_key_focus(win):
    if accessibility._native_password():
        raise ValueError("受保护的输入区域")
    try:
        return accessibility._query(_safe_key_focus, win)
    except (_NoAutomation, accessibility.comtypes.COMError, OSError, AttributeError):
        return _native_focus(win)


def _sheet_move(chord):
    """Arrow, Home/End, Page, Tab and Enter keys, alone or with Ctrl/Shift."""
    *mods, key = chord.split("+")
    return set(mods) <= {"ctrl", "shift"} and key in (*keyboard_events._MOVEMENT, "tab", "enter", "return")


def _sheet_key_focus(win):
    """Focus token for moving keys. In a spreadsheet every arrow key focuses another cell, so
    the sheet, not the cell, must keep the focus: "ctrl+home down down" stopped after the
    first key as a lost focus. A key that leaves the sheet (a dialog, the ribbon) still
    changes the token. Elsewhere this is the focused control itself."""
    token = _check_key_focus(win)
    try:
        if accessibility._query(_grid_cell, win):
            return ("sheet", win["hwnd"])
    except (accessibility.comtypes.COMError, OSError, ValueError):
        pass
    return token


# Spreadsheet grid cells. Excel accepts ValuePattern.SetValue on a cell and reads the new text
# back through UIA, but the cell itself stays empty: a false success. Type into them instead.
_GRID_CELLS = frozenset({"XLSpreadsheetCell"})


def _grid_cell(api, lib, win):
    """The focused element is a spreadsheet cell of the verified window (not a password)."""
    node = api.GetFocusedElement()
    return bool(
        node
        and (node.CurrentClassName or "") in _GRID_CELLS
        and not node.CurrentIsPassword
        and node.CurrentIsEnabled
        and _within_window(api, node, win)
    )


def _grid_focus(win):
    """True: a spreadsheet cell of this window has the focus. False: something else does.
    None: the application stayed too busy to say (about a second)."""
    if not ctypes.windll.user32.IsWindow(wintypes.HWND(win["hwnd"])):
        return False
    deadline = time.monotonic() + 1.0
    while True:
        try:
            if _responsive(win["hwnd"]):
                return bool(accessibility._query(_grid_cell, win))
        except ValueError:
            return False  # the focus is outside this window or protected: not a cell
        except (accessibility.comtypes.COMError, OSError):
            pass
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.08)


def _responsive(hwnd):
    """The window's thread answers a no-op message within 250 ms (it is not hung or busy)."""
    result = ctypes.c_size_t()
    return bool(
        ctypes.windll.user32.SendMessageTimeoutW(
            wintypes.HWND(hwnd), 0, 0, 0, 0x0002 | 0x0020, 250, ctypes.byref(result)
        )
    )  # WM_NULL, SMTO_ABORTIFHUNG | SMTO_ERRORONEXIT


# Formulas that reach outside the workbook: web requests, external files, DDE, macros.
_RISKY_FORMULA = re.compile(
    r"WEBSERVICE|FILTERXML|HYPERLINK|IMPORT\w*|\bCALL\b|REGISTER|EXEC|RTD|\||\[|https?:|\\\\",
    re.I,
)


def _grid_start(api, lib, win):
    """The focused cell's address and whether it already holds something (never its value)."""
    node = api.GetFocusedElement()
    if not node or (node.CurrentClassName or "") not in _GRID_CELLS or not _within_window(api, node, win):
        return "", False
    pattern = accessibility._pattern(node, lib, "Value")
    value = (pattern.CurrentValue or "") if pattern else ""
    return (node.CurrentName or "").strip()[:12], bool(value.strip())


def _column_typed_as_row(values):
    """Three or more formulas side by side whose row references climb by one each
    (=B2*C2, =B3*C3, =B4*C4) were meant to go down a column."""
    if len(values) < 3:
        return False
    rows = []
    for value in values:
        if not value.startswith("="):
            return False
        numbers = {int(n) for n in re.findall(r"(?<![A-Za-z0-9_])\$?[A-Za-z]{1,3}\$?([1-9][0-9]{0,6})(?![0-9(])", value)}
        if len(numbers) != 1:
            return False
        rows.append(numbers.pop())
    return all(b - a == 1 for a, b in zip(rows, rows[1:], strict=False))


_NAME_BOX = re.compile(r"^\s*(?:名称框|Name Box)\s*$", re.I)
_OVERWRITE = re.compile(r"覆盖|替换|改成|改为|更新|重写|清空|\b(?:overwrite|replace)\b", re.I)


def _request_text(turn):
    return " ".join(
        str(getattr(turn, k, "") or "") for k in ("original_request", "text", "transcript", "user_request")
    )


def _column_number(letters):
    number = 0
    for ch in letters:
        number = number * 26 + ord(ch) - 64
    return number


def _column_letters(number):
    letters = ""
    while number:
        number, rest = divmod(number - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


def _filled_targets(sheet, block):
    """Addresses a block typed at the active cell would overwrite, among the visible cells."""
    match = re.match(r"^([A-Z]{1,3})([1-9][0-9]*)$", str((sheet or {}).get("active") or ""))
    if not match:
        return []
    rows = sheet.get("rows") or {}
    col0, row0 = _column_number(match.group(1)), int(match.group(2))
    filled = []
    for r, values in enumerate(block):
        for c, value in enumerate(values):
            letters = _column_letters(col0 + c)
            current = (rows.get(str(row0 + r)) or {}).get(letters)
            if current and str(current).strip() and str(current).strip() != str(value).strip():
                filled.append(f"{letters}{row0 + r}")
    return filled


_FORMULA_STRING = re.compile(r'"[^"]*"')
_FORMULA_RANGE = re.compile(
    r"(?<![A-Za-z0-9_!.$])\$?([A-Za-z]{1,3})\$?([1-9][0-9]{0,6})\s*:\s*\$?([A-Za-z]{1,3})\$?([1-9][0-9]{0,6})"
    r"(?![0-9A-Za-z_(])"
)
_FORMULA_COLUMNS = re.compile(r"(?<![A-Za-z0-9_!.$])\$?([A-Za-z]{1,3})\s*:\s*\$?([A-Za-z]{1,3})(?![0-9A-Za-z_(])")
_FORMULA_CELL = re.compile(r"(?<![A-Za-z0-9_!.$])\$?([A-Za-z]{1,3})(\$?)([1-9][0-9]{0,6})(?![0-9A-Za-z_(!])")


def _formula_landing(start, block):
    """Why formulas typed from the active cell `start` would land wrong, or "".

    A formula whose own cell is in what it refers to is a circular reference (=SUM(D2:D11)
    typed into D11). Row formulas that all refer to the row next to where they land
    (=B2*C2 in D1, =B3*C3 in D2) mean the block starts one cell off: a header was
    forgotten, or the start cell is wrong. Both were seen to wreck a whole column."""
    match = re.match(r"^([A-Z]{1,3})([1-9][0-9]*)$", str(start or ""))
    if not match:
        return ""
    col0, row0 = _column_number(match.group(1)), int(match.group(2))
    shifted = []
    circular = ""
    for r, values in enumerate(block):
        for c, value in enumerate(values):
            value = str(value).strip()
            if not value.startswith("="):
                continue
            col, row = col0 + c, row0 + r
            here = f"{_column_letters(col)}{row}"
            body = _FORMULA_STRING.sub('""', value[1:])
            own = any(
                min(_column_number(a.upper()), _column_number(b.upper()))
                <= col
                <= max(_column_number(a.upper()), _column_number(b.upper()))
                and min(int(r1), int(r2)) <= row <= max(int(r1), int(r2))
                for a, r1, b, r2 in _FORMULA_RANGE.findall(body)
            )
            rest = _FORMULA_RANGE.sub(" ", body)
            own = own or any(
                min(_column_number(a.upper()), _column_number(b.upper()))
                <= col
                <= max(_column_number(a.upper()), _column_number(b.upper()))
                for a, b in _FORMULA_COLUMNS.findall(rest)
            )
            cells = _FORMULA_CELL.findall(_FORMULA_COLUMNS.sub(" ", rest))
            own = own or any(_column_number(a.upper()) == col and int(n) == row for a, _, n in cells)
            if own and not circular:
                circular = f"{value} 会落在 {here}，引用到了 {here} 自己（循环引用）"
            relative = {int(n) for _, dollar, n in cells if not dollar}
            if rest == body and len(relative) == 1:
                ref = relative.pop()
                shifted.append((ref - row, value, here, ref))
    offsets = {k for k, *_ in shifted}
    if len(shifted) >= 2 and len(offsets) == 1 and abs(next(iter(offsets))) == 1:
        k, value, here, ref = shifted[0]
        first = f"{_column_letters(col0)}{row0 + k}"
        hint = (
            f"如果 {start} 该放表头，先单独写表头；这组公式应从 {first} 开始。"
            if k > 0
            else f"这组公式应从 {first} 开始。"
        )
        return (
            f"未写入：这组公式整体错开了 1 行。从 {start} 开始写，{value} 会落在 {here}，"
            f"引用的却是第 {ref} 行。{hint}" + (f"另外 {circular}。" if circular else "")
        )
    if circular:
        return f"未写入：{circular}。这次从 {start} 开始写；核对起始单元格和引用范围再写。"
    return ""


def _landing(start, block):
    """The range a block typed from `start` fills, e.g. "D1:D11"."""
    match = re.match(r"^([A-Z]{1,3})([1-9][0-9]*)$", str(start or ""))
    if not match:
        return None
    col0, row0 = _column_number(match.group(1)), int(match.group(2))
    width = max((len(r) for r in block), default=1)
    end = f"{_column_letters(col0 + width - 1)}{row0 + len(block) - 1}"
    return start if end == start else f"{start}:{end}"


def _grid_text(win, text, device, check):
    """Enter a block into a spreadsheet: values typed, Tab between columns, Enter after a row.

    Each row starts only after re-checking that the focus is a cell of the same window.
    Inside a row Excel is in cell-edit mode and refuses UI Automation calls, so the row
    relies on the foreground/identity checks of `check`. Tab and Enter only move between
    cells here; this path is never used for forms.
    """
    rows = text.split("\n")
    if rows and rows[-1] == "":
        rows.pop()
    for value in (v for row in rows for v in row.split("\t")):
        if value[:1] in "=+-@" and _RISKY_FORMULA.search(value):
            raise ValueError("公式含网络、外部链接或 DDE 调用，未写入；只用单元格运算和常用函数。")
    for row in rows:
        if _column_typed_as_row(row.split("\t")):
            raise ValueError(
                "未写入：这一行里的公式引用的行号逐个加 1（如 =B2*C2、=B3*C3），是要竖着填一列。"
                "同一列上下相邻的值之间用 \\n，同一行左右相邻的值之间才用 \\t。"
            )
    for done, row in enumerate(rows):
        # Queued keystrokes may still be committing the previous row; wait for a cell focus.
        # A busy spreadsheet refuses UI Automation for a moment: that is "not yet", not an error.
        # The wait is bounded in time; a hung application is never queried at all. Excel with
        # add-ins was seen busy for a few seconds after a row, so the bound is generous.
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            check()
            try:
                if _responsive(win["hwnd"]) and accessibility._query(_grid_cell, win):
                    break
            except (accessibility.comtypes.COMError, OSError):
                pass
            time.sleep(0.06)
        else:
            if not done:
                raise ValueError("焦点不在表格单元格，未输入")
            raise PartialInput(
                f"已写入前 {done} 行，之后焦点不在表格单元格，剩余 {len(rows) - done} 行未输入，也未重发。"
                f"请按画面核对，再从第 {done + 1} 行继续。"
            )
        for column, value in enumerate(row.split("\t")):
            if column:
                check()
                device.press("tab")
            for index in range(0, len(value), 32):
                check()
                device.type_text(value[index : index + 32])
        check()
        device.press("enter")
        time.sleep(0.12)  # let the row commit before the next row's focus check
    return False  # cells were committed; the observation shows the result


def _literal_value(api, lib, win, rid, text, replace, check):
    """Use a focused writable ValuePattern. No Enter, Tab, clipboard or submission."""
    node = api.GetFocusedElement()
    if node and (node.CurrentClassName or "") in _GRID_CELLS:
        return None  # never trust a spreadsheet cell's ValuePattern
    if (
        not node
        or tuple(node.GetRuntimeId() or ()) != rid
        or node.CurrentIsPassword
        or not node.CurrentIsEnabled
        or node.CurrentIsOffscreen
        or accessibility._SENSITIVE.search(node.CurrentClassName or "")
        or not _within_window(api, node, win)
    ):
        raise ValueError("输入焦点发生改变，未写入多行文字")
    one_line = {
        getattr(lib, "UIA_EditControlTypeId", None),
        getattr(lib, "UIA_ComboBoxControlTypeId", None),  # an editable combo: Excel's name box
    } - {None}
    if (
        one_line
        and getattr(node, "CurrentControlType", None) in one_line
        and not accessibility._multiline(node, node.CurrentBoundingRectangle)
    ):
        # A table typed into a one-line box (once Excel's title-bar search) was "verified"
        # because the box echoed it back; newlines and tabs never belong there.
        raise ValueError(
            "当前焦点是单行输入框，多行或分列的内容不能写进去，未输入。"
            "要填表格先选中起始单元格（或用名称框定位）再写；要填多个字段就逐个字段写。"
        )
    pattern = accessibility._pattern(node, lib, "Value")
    if not pattern:
        return None
    if pattern.CurrentIsReadOnly:
        raise ValueError("目标已变为只读，未输入")
    if not replace and pattern.CurrentValue:
        # A value setter cannot append safely without re-sending the existing content.
        return None
    check()
    if _safe_key_focus(api, lib, win) != rid:
        raise ValueError("输入焦点发生改变，未写入多行文字")
    check()
    if pattern.CurrentIsReadOnly or (not replace and pattern.CurrentValue):
        raise ValueError("编辑状态已变化，未覆盖已有内容")
    try:
        pattern.SetValue(text)
        check()
        if _safe_key_focus(api, lib, win) != rid:
            raise InterruptedError("写入后焦点改变，未继续操作")
        return (pattern.CurrentValue or "").replace("\r\n", "\n").replace("\r", "\n") == text
    except Exception as exc:
        raise InterruptedError("已尝试输入，目标未返回明确结果，未重发文字") from exc


def _literal_text(win, rid, text, replace, check):
    """Prefer UIA for whole values. Native multiline edits can insert at the caret."""
    if rid[0] != "native":
        result = accessibility._query(_literal_value, win, rid, text, replace, check)
        if result is not None:
            if not result:
                raise InterruptedError("目标未准确回读多行内容，已停止，未重复输入")
            return True
    token = _native_focus(win, editing=True)
    if rid[0] == "native" and token != rid:
        raise ValueError("输入焦点已变化，未输入")
    _, hwnd, _, _, cls = token
    if (
        not re.fullmatch(r"edit|richedit\w*", cls, re.I)
        or not gui.GetWindowLong(hwnd, C.GWL_STYLE) & C.ES_MULTILINE
    ):
        raise ValueError("当前控件没有安全的多行写入接口，未使用回车或 Tab 替代")
    from .background import _send_to, _unicode

    if not _unicode(hwnd):
        raise ValueError("当前编辑器不支持 Unicode 多行文本")
    data = text.replace("\n", "\r\n")
    limit = _send_to(hwnd, C.EM_GETLIMITTEXT)
    if limit and len(data.encode("utf-16-le")) // 2 > limit:
        raise ValueError("多行输入超过控件容量，未写入")
    buf = ctypes.create_unicode_buffer(data)
    check()
    if _native_focus(win, editing=True) != token or (
        rid[0] != "native" and _check_key_focus(win) != rid
    ):
        raise ValueError("原输入框已变化")
    if replace:
        _send_to(hwnd, C.EM_SETSEL, 0, -1)
        check()
        if _native_focus(win, editing=True) != token or (
            rid[0] != "native" and _check_key_focus(win) != rid
        ):
            raise InterruptedError("选区变化后未继续输入")
    check()
    _send_to(hwnd, C.EM_REPLACESEL, 1, ctypes.addressof(buf))
    return False


@_physical()
def _keys(turn, win, elem, args, revision, abort, clicked_focus=False):
    r = turn.runtime
    device = NativeDesktop()

    def stale():
        return (
            abort.is_set()
            or not r.armed
            or r.fence.is_set()
            or turn.generation != r.generation
            or turn.speech_revision != revision
            or r.io.target != win["hwnd"]
            or not displays.usable(turn.display_revision)
            or r.io.foreground() != win["hwnd"]
            or r.io.window_info(win["hwnd"]) != win
            or not r.screen.permitted(win["hwnd"])
        )

    device.cancelled = stale
    if stale():
        raise ValueError("输入焦点已经改变，未发送按键")

    def check():
        if stale() or r.worker_stopped(turn, abort) or stale():
            raise InterruptedError

    if "keys" in args:
        try:
            chords = keyboard_events.validate_sequence(args["keys"])
            focus = (
                _menu_key_focus
                if chords and set(chords) <= _MENU_KEYS
                else _sheet_key_focus
                if chords and all(_sheet_move(c) for c in chords)
                else _check_key_focus
            )
            return keyboard_events.dispatch_chords(turn, win, args, device, check, focus, _field)
        except InterruptedError as exc:
            stopped = (
                abort.is_set()
                or not r.armed
                or r.fence.is_set()
                or turn.generation != r.generation
                or turn.speech_revision != revision
                or r.worker_stopped(turn, abort)
            )
            if stopped or isinstance(exc, UserActive) or isinstance(exc.__cause__, UserActive):
                raise  # a revised request, a stop or the user's own input ends the turn
            # The window reacted to an earlier key of this sequence (a page or folder opened).
            raise PartialInput(
                "按键已部分送达，窗口或焦点随之变化（例如已打开或切换页面），剩余按键未发送，也未重放。"
                "请按最新画面继续。"
            ) from exc
    text = keyboard_events.validate_text(args["text"])
    multiline = "\n" in text or "\t" in text
    if multiline and args.get("submit") == "enter":
        raise ValueError("多行或制表符文本不自动提交")
    grid = _grid_focus(win)
    if grid is None:
        # A busy spreadsheet answered neither yes nor no: typing blindly could leave a cell
        # in edit mode for the rest of the task.
        raise ValueError("表格正忙，未能确认输入位置，未输入；请稍后观察再继续")
    if grid:
        # The active cell of a spreadsheet: values typed, Tab between columns, Enter commits
        # each row, so no cell is left in edit mode. Single values take the same path.
        block = [row.split("\t") for row in text.rstrip("\n").split("\n")]
        cells = sum(len(r) for r in block)
        protect = cells > 1 and not _OVERWRITE.search(_request_text(turn))
        formulas = any(str(v).strip()[:1] == "=" for row in block for v in row)
        start = None
        if cells > 1 or formulas:
            # Only the active cell is asked again (no fresh read of the whole grid right
            # before typing: that load itself kept Excel busy).
            try:
                focus = accessibility._query(accessibility._focused_field, win["hwnd"]) or {}
            except (accessibility.comtypes.COMError, OSError, ValueError):
                focus = {}
            start = focus.get("address")
        if protect:
            # A block never lands on filled cells unless the user asked to overwrite: a first
            # step taken before any look wrote a column of formulas over the product names,
            # and mode='replace' (now usual) skipped the start-cell check.
            # The cells come from the last look.
            seen = (getattr(turn, "snapshot", None) or {}).get("sheet") or {}
            sheet = {"active": start, "rows": seen.get("rows") or {}} if seen else None
            if filled := _filled_targets(sheet, block):
                raise ValueError(
                    f"目标区域里 {'、'.join(filled[:4])} 已有内容，未覆盖。先用名称框定位到要写的空白位置"
                    "（如 D1）再写；确实要覆盖时需要用户说明。"
                )
        if args.get("mode") != "replace":
            try:
                address, filled = accessibility._query(_grid_start, win)
            except (accessibility.comtypes.COMError, OSError, ValueError):
                address, filled = "", False
            if filled:
                # Typing a header into the wrong active cell once overwrote a product name.
                raise ValueError(
                    f"活动单元格 {address} 已有内容，未覆盖。先在名称框写入目标单元格地址（如 D1）并回车再写；"
                    "确需覆盖时用 mode='replace'。"
                )
        if formulas and (wrong := _formula_landing(start, block)):
            raise ValueError(wrong)
        device._guard()
        check()
        result = _grid_text(win, text, device, check)
        check()
        if start:
            turn._grid_landing = _landing(start, block)
        return result
    expected = (elem or {}).get("runtime_id") if "id" in args else None
    click = getattr(turn, "_clicked_focus", None)
    location = (
        click[2]
        if clicked_focus
        and click
        and len(click) == 5
        and click[0] == win["hwnd"]
        and click[3:] == (win["pid"], turn.rectangle)
        and getattr(turn, "_clicked_revision", None) == revision
        else False
    )
    # Nothing has been typed yet: a browser may need a moment to move focus after the click.
    for attempt in range(3):
        try:
            rid, _ = _field(win, expected, clicked_focus=location)
            break
        except ValueError:
            if attempt == 2 or stale():
                raise
            time.sleep(0.08)
    # Only the very first lookup can follow a newly mounted inner editor.
    # Retain its exact identity for every subsequent group of characters.
    proof = location if rid[0] == "native" else bool(location)
    if stale() or r.worker_stopped(turn, abort):
        raise InterruptedError
    _field(win, rid, clicked_focus=proof)
    check()
    if multiline:
        device._guard()
        try:
            grid = accessibility._query(_grid_cell, win)
        except (accessibility.comtypes.COMError, OSError):
            raise ValueError("表格正忙或单元格仍在编辑，未输入；请先观察再继续") from None
        if grid:
            result = _grid_text(win, text, device, check)
        else:
            result = _literal_text(win, rid, text, args.get("mode") == "replace", check)
        check()
        return result
    if (date := _date_parts(text)) is not None:
        try:
            order = accessibility._query(_date_order, win)
        except (accessibility.comtypes.COMError, OSError, ValueError):
            order = None
        if order:
            return _type_date(win, rid, date, order, device, check, proof)
    started = False
    if args.get("mode") == "replace":
        device.press("ctrl+a")
        started = True
        time.sleep(0.028)
    try:
        for index in range(0, len(text), 32):
            check()
            if started:
                _field(win, rid, clicked_focus=proof)
                check()
            started = True
            device.type_text(text[index : index + 32])
        time.sleep(0.05)
        if stale() or r.worker_stopped(turn, abort):
            raise InterruptedError
        submit = args.get("submit") == "enter"
        _, verified = _field(win, rid, text, clicked_focus=proof, submitting=submit)
        if submit:
            if stale() or r.worker_stopped(turn, abort):
                raise InterruptedError
            device.press("enter")
        return verified
    except ValueError as exc:
        if started:
            if stale() or r.worker_stopped(turn, abort):
                raise InterruptedError("输入焦点或内容已变化，后续按键已停止，未重复输入") from exc
            raise PartialInput(
                "文字已输入，但回读与预期不一致（可能插入到了原有内容中）或焦点已移走；"
                "未按回车，也未重发。请按最新画面核对该输入框，需要整体改写时用 mode='replace'。"
            ) from exc
        raise


async def _has_focus(win, elem):
    rid = (elem or {}).get("runtime_id")
    if not rid:
        return False
    try:
        return await asyncio.to_thread(_check_key_focus, win) == tuple(rid)
    except (ValueError, OSError):
        return False


class PartialInput(ValueError):
    """Some text was typed into the verified field but the result is not what was asked.

    Nothing is re-sent or submitted. The step fails, the task goes on from a fresh view.
    """


async def keyboard_action(turn, name, args, elem):
    r = turn.runtime
    if not r.system_pointer or not r.armed:
        raise ValueError("系统键盘不可用")
    if getattr(turn, "_pasted_clipboard", False):
        raise ValueError("本轮粘贴已派发，请先核实，未重发按键")
    clip = None
    if name == "write_text":
        text = keyboard_events.validate_text(args["text"])
        if "id" in args and ("x" in args or "y" in args):
            raise ValueError("输入框编号和坐标只能选一种定位方式")
        if ("\n" in text or "\t" in text) and args.get("submit") == "enter":
            raise ValueError("多行或制表符文本不自动提交")
        args = {**args, "text": text}
    else:
        if name == "clipboard":
            key = keyboard_events.CLIP_KEYS.get(args.get("action"))
            if not key:
                raise ValueError("剪贴板仅支持 copy 或 paste")
        elif name == "press":
            key = keyboard_events.normalize_chord(args["keys"])
        elif name == "key_sequence":
            key = args["keys"]
        else:
            raise ValueError("未知键盘工具")
        chords = keyboard_events.validate_sequence(key)
        clip = keyboard_events.authorize(turn, chords)
        args = {"keys": " ".join(chords)}
        if clip:
            args["_clip_stamp"] = keyboard_events.clipboard_sequence()
    direct_xy = None
    if not turn.target and "x" in args and "y" in args:
        direct_xy = await _autobind_from_desktop(turn, args)
    win = turn.target
    if not win:
        raise ValueError("请先选择输入窗口")
    h = turn.identity(win)
    revision = turn.speech_revision
    clicked_focus = False
    if "id" in args:
        searchable = bool(
            elem
            and re.search(
                r"搜索|查找|输入|回复|发送给|发消息|search|input|message|chat",
                elem.get("name", ""),
                re.I,
            )
        )
        if not elem or (
            elem.get("role") not in ("edit", "combobox", "textbox", "document", "spinner")
            and not searchable
        ):
            raise ValueError("请从当前画面选择普通输入框，或直接传输入框坐标 x,y")
        elem = await _into_view(turn, elem, turn.rectangle)
        # A click into a field that already has the focus only moves the caret and drops
        # its selection (an in-place rename box selects the old name: typing replaces it).
        if not await _has_focus(win, elem):
            await perform(turn, "click", (elem["x"], elem["y"]), hint=elem)
            await asyncio.sleep(0.05)
            clicked_focus = True
    elif "x" in args and "y" in args:
        rect = turn.rectangle
        if not rect:
            raise ValueError("先绑定目标窗口并观察最新画面")
        xy = direct_xy if direct_xy is not None else point(rect, args["x"], args["y"])
        with _passthrough_own_overlays(r, (xy,)):
            turn.hit(xy)
        await turn.confirm("点击输入框并输入文字", xy=xy)
        await perform(turn, "click", xy)
        await asyncio.sleep(0.05)
        clicked_focus = True
    else:
        if r.io.foreground() != h:
            await turn.present_selected(win)
            turn.dispatch_check()
            h = turn.identity(turn.target)
            win = turn.target
        last_click = getattr(turn, "_clicked_focus", None)
        if last_click and last_click[0] == h and time.perf_counter() - last_click[1] <= 4.0:
            clicked_focus = True
    if r.io.foreground() != h:
        raise ValueError("没有核实要输入的前台窗口")
    await r.before_action(turn)
    turn.dispatch_check()
    r.io.last_value_verified = False
    turn._grid_landing = None
    abort = threading.Event()
    idle = getattr(r, "input_idle", None)
    if idle is None:
        idle = r.input_idle = asyncio.Event()
    idle.clear()  # UI reads wait while these keys land (see DesktopRuntime.ui_query)
    try:
        verified = await asyncio.get_running_loop().run_in_executor(
            r.operator, _keys, turn, dict(win), elem, args, revision, abort, clicked_focus
        )
    finally:
        abort.set()
        idle.set()
    turn.check()
    turn.system_inputs = getattr(turn, "system_inputs", 0) + 1
    turn.dispatched_at = time.perf_counter()
    if hasattr(r.screen, "window"):
        r.screen.window.previous = None
    r.io.last_value_verified = verified
    if name != "write_text":
        # Keys (Tab, F2, Enter, shortcuts) move the focus: a recent click no longer tells
        # where typing lands, so the next write must find a real editable focus.
        turn._clicked_focus = None
    if name == "write_text":
        turn.last_write = (h, None, args["text"])
        suffix = "，已按回车，请核对结果" if args.get("submit") == "enter" else ""
        if landing := getattr(turn, "_grid_landing", None):
            rows = landing.count(":") and len(args["text"].rstrip("\n").split("\n"))
            return f"已写入表格 {landing}" + (f"（{rows} 行，逐行回车提交）" if rows else "") + "，请用 view.sheet 逐格核对"
        if _NAME_BOX.match(str((elem or {}).get("name") or "")) and args.get("submit") == "enter":
            return (
                f"已在名称框输入“{str(args['text'])[:20]}”并回车：只是把活动单元格定位过去，"
                "没有改动任何单元格的内容"
            )
        return ("内容已核实" if verified else "已在原窗口输入，请从界面核对文字") + suffix
    if clip == "paste":
        if not getattr(turn, "_pasted_clipboard", False):
            return "已粘贴本轮剪切或复制的内容，请从画面核对结果后继续。"
        return "已向原编辑区发出粘贴按键，未读取剪贴板内容或提交。"
    if clip in ("copy", "cut"):
        if getattr(turn, "_copied_stamp", None):
            return "剪贴板已更新，未读取或记录其内容。"
        return "已发出复制或剪切按键，未核实剪贴板变化，未重发。"
    return "已在前台目标窗口发送按键"
