"""Turn-local overlap of input feedback, passive capture and the next control read."""

import asyncio
import re
import time

from .anticipation import Anticipation
from .decision_flow import record
from .scene_feed import SceneFeed


def empty_surface(jpeg):
    """A painted title bar isn't evidence that the client has been rendered."""
    import cv2
    import numpy as np

    if not jpeg:
        return False
    try:
        image = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_REDUCED_COLOR_4)
        if image is None or min(image.shape[:2]) < 40:
            return False
        h, w = image.shape[:2]
        center = image[h // 4 : h * 9 // 10, w // 12 : w * 11 // 12]
        return bool(max(cv2.meanStdDev(center)[1].ravel()) < 0.9)
    except (cv2.error, ValueError, TypeError):
        return False


async def scroll_ready(turn, watch):
    """Re-sample a blank browser client before input. Never retry a delivered wheel."""
    r = turn.runtime
    if (
        not turn.control
        or not getattr(r.screen, "in_web", False)
        or not watch
        or not getattr(watch, "before_image", None)
        or any(
            e.get("in_document") and e.get("role") not in ("document", "pane")
            for e in turn.elements.values()
        )
        or not await asyncio.to_thread(empty_surface, watch.before_image)
    ):
        return True
    record(turn, "blank_surface")
    initial = dict(turn.target)
    original = turn.rectangle
    text = " ".join([turn.text or getattr(turn, "transcript", ""), *turn.speech_additions])
    show = re.search("让我看|给我看|显示出来|移到前面|放到前面|切到前台|展示给我", text)
    background = re.search("别|不|不要|后台|不用|禁止|勿|仅|只", text)
    for i, delay in enumerate((0.08, 0.14, 0.23, 0.32)):
        await asyncio.sleep(delay)
        turn.dispatch_check()
        if turn.allowed(watch.hwnd) != initial or r.io.target != watch.hwnd:
            raise ValueError("加载期间窗口已切换，未发出滚轮操作。")
        if i == 1 and show and not background and r.io.foreground() != watch.hwnd:
            await turn.present_selected(initial)
            record(turn, "present_for_view")
        if original != r.io.window_rect(watch.hwnd):
            raise ValueError("窗口大小改变，需要重新定位正文。")
        frame = await asyncio.wait_for(r.screen.window.get(0), 0.48)
        turn.dispatch_check()
        if frame and frame.jpeg and not await asyncio.to_thread(empty_surface, frame.jpeg):
            watch.before_image = frame.jpeg
            record(turn, "surface_ready")
            return True
    return False


def warm_readback(turn, name):
    # Called AFTER the input fence. Do not race web verification with a second UIA job.
    r = turn.runtime
    hints = getattr(r, "anticipation", None)
    if (
        turn.control
        and name in ("click_point", "click_control", "drag")
        and not r.screen.in_web
        and isinstance(hints, Anticipation)
        and getattr(r, "turn", None) is turn
        and not turn.outdated_action()
    ):
        if hints.warm(turn.control_limit):
            record(turn, "parallel_readbacks")


async def await_change(turn):
    """Wait for a fresh frame OR a revision, not a fixed sleep for every observe.

    The caller always re-reads the target and available controls before publishing.
    """
    feed = getattr(turn.runtime, "feed", None)
    if not isinstance(feed, SceneFeed) or not turn.target:
        return
    start = time.perf_counter()
    current = feed.frame()
    reference = getattr(turn, "decision_frame", None)
    after = getattr(turn, "dispatched_at", 0) or 0
    if current and current.captured_at > after and (not reference or current.jpeg != reference):
        record(turn, "ready_frame")
        return
    if not after and not turn.trail:
        return
    timeout = 0.29 if turn.pending_change else 0.105
    changed = asyncio.create_task(feed.wait_newer(start))
    speech = asyncio.create_task(turn.speech_changed.wait())
    try:
        done, _ = await asyncio.wait(
            (changed, speech), timeout=timeout, return_when=asyncio.FIRST_COMPLETED
        )
        turn.dispatch_check()
        if changed in done and changed.result():
            record(turn, "frame_wake")
    finally:
        for task in (changed, speech):
            if not task.done():
                task.cancel()
        await asyncio.gather(changed, speech, return_exceptions=True)
        record(turn, "settle_ms", round(1000 * (time.perf_counter() - start)))


def should_refresh(turn, name, args, reference):
    """A newly visible foreground window or document invalidates a stale visual conclusion.

    Only use metadata from the existing authorized feed. No screen access or remote I/O.
    """
    if name not in ("finish", "click_point", "drag", "write_text", "click_control", "press"):
        return False
    feed = getattr(turn.runtime, "feed", None)
    if not isinstance(feed, SceneFeed) or not turn.target or reference is None:
        return False
    window = turn.target
    info = turn.allowed(window["hwnd"])
    if not info or info.get("pid") != window["pid"] or info.get("title") != window.get("title"):
        return True
    if turn.runtime.io.target != window["hwnd"]:
        return True
    if name != "finish":
        return False
    latest = feed.frame()
    if not latest or not reference or latest.jpeg == reference:
        return False
    return latest.jpeg


def layout_changed(first, second):
    """Reject a stale finish after a large page transition, ignoring most tiny animations."""
    import cv2
    import numpy as np

    def sample(data):
        a = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
        return cv2.resize(a, (64, 36), interpolation=cv2.INTER_AREA) if a is not None else None

    try:
        a, b = sample(first), sample(second)
        if a is None or b is None:
            return False
        changed = cv2.absdiff(a, b) > 32
        return bool(changed.mean() > 0.25 and (changed.mean(axis=1) > 0.20).sum() >= 12)
    except (cv2.error, ValueError, TypeError):
        return False
