"""Read one authorized view for a decision, and report only observable snapshot changes."""

import asyncio
import os
import re
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass

import pywintypes

from . import accessibility, displays
from .contract import contains_key
from .desktop_screen import SHELL, protected
from .runtime import ProtocolFailure
from .scene_feed import _PRIVATE, SceneFeed
from .task_memory import _safe

_NONE = (None, "none")
_CACHE = 0.15
# UIA can spend several hundred milliseconds walking an office suite's tree.
# This bounds the whole operation, independently of the much shorter pixel cache.
_BUDGET = 1.15
_SECRET = re.compile(
    r"\b(?:authorization|passcode|passphrase|credential|secret|access[_ -]?token|otp|pin)\b"
    r"|(?:token|cookie|api[_ -]?key|signature)\s*[:=]|私钥|动态码|安全码|^\d{4,8}$",
    re.I,
)


def _private(info):
    title = info.get("title") or ""
    return protected(info) or contains_key(title) or _PRIVATE.search(title) or _SECRET.search(title)


def _binding(turn):
    """No desktop fallback on a stale, protected or temporarily unavailable binding."""
    turn.check()
    runtime = turn.runtime
    screen = runtime.screen
    version = displays.revision()
    window = getattr(screen, "window", None)
    io = getattr(runtime, "io", None)
    target = getattr(turn, "target", None) or {}
    h = target.get("hwnd")
    generation = getattr(turn, "generation", None)
    if (
        getattr(runtime, "armed", True) is False
        or getattr(runtime, "closed", False)
        or getattr(screen, "closed", False)
        or getattr(window, "closed", False)
        or (generation is not None and getattr(runtime, "generation", generation) != generation)
        or not displays.usable(getattr(turn, "display_revision", version))
        or (getattr(io, "target", h) or 0) != (h or 0)
        or (getattr(window, "hwnd", 0) or 0) != (h or 0)
    ):
        return None
    if not h:
        source = getattr(screen, "desktop", None)
        if (
            target
            or source is None
            or getattr(source, "closed", False)
            or any(getattr(obj, "allowed", None) is not None for obj in (screen, window, source))
        ):
            return None
        foreground = getattr(io, "foreground", None)
        visible = foreground() if callable(foreground) else 0
        identity = None
        if visible and visible in getattr(screen, "excluded", ()):
            if visible not in getattr(source, "excluded", ()):
                return None
        elif visible:
            info = io.window_info(visible)
            if (
                not info
                or info.get("hwnd") != visible
                or not info.get("pid")
                or not info.get("exe")
                or SHELL.fullmatch(info["exe"])
                or _private(info)
            ):
                return None
            identity = (info["pid"], info.get("exe"), info.get("title"))
        return (
            "desktop",
            source,
            (
                generation,
                version,
                getattr(source, "_epoch", None),
                visible,
                identity,
                id(window),
                getattr(window, "_epoch", None),
            ),
        )
    pid = target.get("pid")
    if (
        type(h) is not int
        or h <= 0
        or type(pid) is not int
        or pid <= 0
        or pid == os.getpid()
        or getattr(window, "pid", pid) != pid
        or _private(target)
        or (getattr(turn, "rectangle", None) and window.rect != turn.rectangle)
    ):
        return None
    for obj in (screen, window):
        allowed = getattr(obj, "allowed", None)
        if h in getattr(obj, "excluded", ()) or (allowed is not None and allowed.get(h) != pid):
            return None
    permitted = getattr(window, "permitted", None)
    if callable(permitted) and not permitted(h):
        return None
    lookup = getattr(io, "window_info", None)
    info = lookup(h) if callable(lookup) else target
    if (
        not info
        or info.get("hwnd") != h
        or info.get("pid") != pid
        or _private(info)
        or any(k in target and target[k] != info.get(k) for k in ("exe", "title"))
        or (getattr(window, "allowed", None) is None and SHELL.fullmatch(info.get("exe") or ""))
    ):
        return None
    return (
        "window",
        window,
        (
            generation,
            version,
            getattr(window, "_epoch", None),
            h,
            pid,
            getattr(window, "rect", None),
            info.get("exe"),
            info.get("title"),
        ),
    )


def _fresh(source, after, prior):
    stamp = getattr(source, "taken", 0)
    return bool(
        stamp
        and stamp > after
        and 0 <= time.perf_counter() - stamp <= _CACHE
        and (prior is None or getattr(source, "_job", None) is not prior)
    )


def _screened(turn, source, frame):
    """Reuse a privacy check only if the passive feed screened this exact capture."""
    feed = getattr(turn.runtime, "feed", None)
    sample = feed.frame() if feed else None
    return bool(
        sample
        and sample.hwnd == source.hwnd
        and sample.pid == source.pid
        and sample.captured_at == source.taken
        and sample.serial == frame.serial
        and sample.jpeg is frame.jpeg
    )


def _version(turn):
    """Loop-owned state only. Scheduling must not query a second window or native UIA."""
    runtime = turn.runtime
    screen = runtime.screen
    w = getattr(screen, "window", None)
    target = getattr(turn, "target", None)
    if (
        getattr(runtime, "model_led", False) is not True
        or not getattr(runtime, "enhance", True)
        or not getattr(runtime, "armed", False)
        or getattr(runtime, "turn", turn) is not turn
        or getattr(turn, "quick", False)
        or getattr(turn, "fast_view", False)
        or (getattr(turn, "fast_speech_view", False) and not getattr(turn, "trail", ()))
        or getattr(turn, "result", None)
        or not target
        or not getattr(turn, "rectangle", None)
        or not getattr(w, "hwnd", None)
        or getattr(screen, "allowed", None) is not None
        or getattr(w, "allowed", None) is not None
        or target.get("hwnd") != w.hwnd
        or target.get("pid") != getattr(w, "pid", None)
        or not hasattr(w, "taken")
        or not hasattr(w, "latest")
        or getattr(runtime, "generation", None) != getattr(turn, "generation", None)
    ):
        return None
    return (
        id(screen),
        id(w),
        w.hwnd,
        w.pid,
        getattr(w, "_epoch", None),
        tuple(turn.rectangle),
        hash((target.get("exe"), target.get("title"))),
        displays.revision(),
        getattr(turn, "generation", None),
        getattr(turn, "speech_revision", 0),
        getattr(turn, "dispatched_at", 0),
        getattr(turn, "effect_at", 0),
    )


@dataclass(slots=True)
class _Prime:
    version: tuple
    after: float
    started: float
    task: asyncio.Task | None = None
    frame_id: int = 0
    serial: int = 0
    sampled: float = 0.0

    def matches(self, source, frame, after):
        return (
            time.perf_counter() - self.started <= _BUDGET
            and self.frame_id == id(frame)
            and self.serial == frame.serial
            and source.taken >= self.sampled > after
        )


def discard(turn):
    """Synchronous revocation on the owning loop; never close the shared capture provider."""
    job = getattr(turn, "_view_prime", None)
    if job is not None:
        turn._view_prime = None
        if job.task and not job.task.done():
            job.task.cancel()


async def _prepare(turn, job):
    # Return metadata only; the shared provider retains sole ownership of the pixels.
    if job.version != _version(turn) or turn._view_prime is not job:
        return None
    jpeg, scope = await _read(turn, after=job.after, speculative=job)
    if scope != "window" or job.version != _version(turn) or turn._view_prime is not job:
        return None
    source = turn.runtime.screen.window
    frame = getattr(source, "latest", None)
    if frame and frame.jpeg is jpeg and hasattr(frame, "serial"):
        job.frame_id, job.serial, job.sampled = id(frame), frame.serial, source.taken
        return True
    return False


def prime(turn, *, after=0.0) -> bool:
    """Queue at most one overlapping frame check during a bound control scan."""
    version = _version(turn)
    existing = getattr(turn, "_view_prime", None)
    after = max(after, getattr(turn, "effect_at", 0) or 0, getattr(turn, "dispatched_at", 0) or 0)
    if (
        version
        and existing
        and existing.version == version
        and existing.after >= after
        and time.perf_counter() - existing.started <= _BUDGET
    ):
        return False
    discard(turn)
    if not version:
        return False
    job = _Prime(version, after, time.perf_counter())
    turn._view_prime = job
    job.task = asyncio.create_task(_prepare(turn, job), name="turn-window-evidence")
    job.task.add_done_callback(lambda task: None if task.cancelled() else task.exception())
    return True


async def evidence_frame(turn, *, after=0.0) -> tuple[bytes | None, str]:
    """A positive after is a perf_counter fence. Only 'window' supports relative clicks."""
    job = getattr(turn, "_view_prime", None)
    if job is None:
        return await _read(turn, after=after)
    try:
        turn.check()
        if job.version != _version(turn):
            return _NONE
        if after > job.started:
            # This request is newer than the speculative read. Do not accept
            # an old capture merely because its worker completed late.
            discard(turn)
            return await _read(turn, after=after)
        try:
            sample = await job.task
        except asyncio.CancelledError:
            turn.check()
            if asyncio.current_task().cancelling():
                raise
            return _NONE
        turn.check()
        if not sample or getattr(turn, "_view_prime", None) is not job or _version(turn) != job.version:
            return _NONE
        return await _read(turn, after=max(after, job.after), prepared=job)
    finally:
        if getattr(turn, "_view_prime", None) is job:
            discard(turn)


async def _read(turn, *, after, speculative=None, prepared=None):
    try:
        async with asyncio.timeout(_BUDGET), AsyncExitStack() as leases:
            initial = _binding(turn)
            if not initial:
                return _NONE
            scope, source, stamp = initial
            revision = getattr(turn, "speech_revision", 0)
            job = speculative or prepared
            if job and scope != "window":
                return _NONE

            def current():
                if revision != getattr(turn, "speech_revision", 0):
                    return False
                if job and (turn._view_prime is not job or _version(turn) != job.version):
                    return False
                value = _binding(turn)
                return value and value[0] == scope and value[1] is source and value[2] == stamp

            feed = getattr(turn.runtime, "feed", None) if scope == "window" else None
            if isinstance(feed, SceneFeed):
                await leases.enter_async_context(feed.evidence_read())
                if not current():
                    return _NONE

            # A job started before dispatch may complete after it. Force a new read
            # in that case, even though its completion timestamp looks recent.
            after = max(after, getattr(turn, "dispatched_at", 0) or 0)
            if scope == "desktop":
                # The desktop cache can still show the window just minimized.
                # A bind/release during this read also changes the stamp above.
                window = getattr(turn.runtime.screen, "window", None)
                after = max(after, getattr(window, "released_at", 0) or 0)
            prior = getattr(turn, "dispatched_job", None) if scope == "window" else None
            age = _CACHE if _fresh(source, after, prior) else 0
            frame = await source.get(age)
            if not frame or not frame.jpeg or not current():
                return _NONE
            if getattr(source, "latest", frame) is not frame:
                return _NONE
            if hasattr(source, "taken") and not _fresh(source, after, prior):
                return _NONE
            # The provider owns the pixels until the visible content has passed
            # its privacy check. No native lookup for synthetic providers.
            # get(age) is a cheap geometry/permission check for fresh pixels.
            # If UIA outlasted the cache, only reuse screening for a fresh,
            # identical render within the original deadline.
            if prepared and prepared.matches(source, frame, after):
                if isinstance(feed, SceneFeed):
                    feed.note_screened(frame)
            elif getattr(source, "native", None) is not None and not (
                scope == "window" and _screened(turn, source, frame)
            ):
                hwnd = source.hwnd if scope == "window" else (stamp[3] if stamp[4] else None)
                if hwnd and await asyncio.to_thread(accessibility.private_scene, hwnd):
                    return _NONE
                if not current() or source.latest is not frame:
                    return _NONE
                if not _fresh(source, after, prior):
                    # A long privacy walk expires the initial cache entry. Verify
                    # the same image once more on the same HWND, without using a
                    # new set of pixels under an earlier privacy decision.
                    if scope != "window":
                        return _NONE
                    confirmed = await source.get(0)
                    if (
                        not current()
                        or confirmed is not frame
                        or source.latest is not frame
                        or not _fresh(source, after, prior)
                    ):
                        return _NONE
                if not speculative and isinstance(feed, SceneFeed):
                    feed.note_screened(frame)
            return frame.jpeg, scope
    except (
        ProtocolFailure,
        pywintypes.error,
        TimeoutError,
        OSError,
        RuntimeError,
        ValueError,
        AttributeError,
        TypeError,
        KeyError,
    ):
        turn.check()
        return _NONE


def _label(value):
    return _safe(value, 64) if isinstance(value, str) and not _SECRET.search(value.strip()) else ""


def _labels(value):
    return value if isinstance(value, (tuple, list)) else (value,)


def _facts(view):
    controls, selected, texts = {}, {}, {}
    document = view.get("document")
    if not isinstance(document, dict):
        document = {}
    for label in _labels(document.get("selected")):
        if name := _label(label):
            selected[name] = True
    for item in _labels(view.get("controls")):
        if not isinstance(item, dict) or item.get("role") in ("edit", "combobox", "password"):
            continue
        name = _label(item.get("name"))
        role = _label(item.get("role"))
        if not name or not role:
            continue
        key = f"{role} · {name}"
        controls[key] = None
        if type(item.get("selected")) is bool:
            selected[key] = item["selected"]
        for value in _labels(item.get("nearby")):
            if caption := _label(value):
                texts[caption] = None
    for value in (*_labels(document.get("headings")), view.get("text"), view.get("excerpt")):
        if caption := _label(value):
            texts[caption] = None
    return controls, selected, texts


def snapshot_delta(before: dict, after: dict) -> dict:
    """A small diff of visible facts, without inferring cause or completion."""
    result = {}
    for field in ("active", "page_title", "window_id", "foreground_id", "user_view"):
        old, new = (view.get(field) for view in (before, after))
        if field.endswith("_id"):
            old, new = (v if type(v) is int and v > 0 else None for v in (old, new))
        else:
            old, new = (_label(v) or None for v in (old, new))
        if old != new:
            result[field] = {"from": old, "to": new}
    prev, old_selection, old_text = _facts(before)
    curr, selection, text = _facts(after)
    changes = {
        "controls_added": [key for key in curr if key not in prev],
        "controls_removed": [key for key in prev if key not in curr],
        "selected": [k for k, v in selection.items() if v and not old_selection.get(k)],
        "deselected": [k for k, v in old_selection.items() if v and selection.get(k) is False],
        "text_added": [k for k in text if k not in old_text],
        "text_removed": [k for k in old_text if k not in text],
    }
    result.update({k: v[:5] for k, v in changes.items() if v})
    return result
