"""Bounded local operation telemetry, never prompts, arguments, images or raw errors."""

import json
import os
import re
import threading
import time
from contextvars import ContextVar
from datetime import datetime

from .config import BASE

_clock = ContextVar("galf_timing", default=None)
_lock = threading.Lock()
_ACTIONS = frozenset(
    (
        "open_app",
        "find_app",
        "new_workbook",
        "focus_window",
        "present_window",
        "web_search",
        "web_open",
        "wecom_tab",
        "window_state",
        "show_desktop",
        "click_point",
        "click_control",
        "write_text",
        "write_row",
        "pointer_gesture",
        "key_sequence",
        "clipboard",
        "find_element",
        "wait_for",
        "verify",
        "inspect_region",
        "move",
        "drag",
        "press",
        "scroll",
        "observe",
        "excel_art",
        "paint_sheet",
        "answer",
        "draw_path",
        "web_task",
        "finish",
        "stop",
        "clarify",
        "page_click",
        "page_fill",
        "browser",
        "search",
        "app",
        "present",
        "window",
        "open_window",
        "context",
    )
)
_ROUTES = _ACTIONS | {
    "Realtime",
    "Direct",
    "Planner",
    "Respond",
    "SpokenPlan",
    "QwenText",
    "QwenSpeech",
    "Seed",
    "local_voice",
    "other",
}
_LAUNCH_FAILURES = {
    "unrecognized": "unsupported",
    "unavailable": "not_located",
    "unverified": "not_verified",
    "blocked": "access",
}
_LAUNCH_STATES = _LAUNCH_FAILURES.keys() | {"window_ready", "workbook_ready"}
_LAUNCH_LIMIT = 8


def begin(turn, provider):
    from . import model_route

    op = getattr(getattr(provider, "intent", None), "operation", type(provider).__name__)
    turn.timing = {
        "route": op if op in _ROUTES else "other",
        "model_ms": [],
        "input_ms": 0,
        "observe_ms": 0,
    }
    if model_route.selected():
        turn.timing["planner_profile"] = model_route.current()
    return _clock.set(turn.timing)


def record_model(elapsed_ms):
    data = _clock.get()
    if data is not None and len(data["model_ms"]) < 32:
        data["model_ms"].append(max(0, round(elapsed_ms)))


def record_planner(elapsed_ms, status, with_image):
    """Bounded transport telemetry. No task data, model text or raw error body."""
    from .model_route import current, selected

    data = _clock.get()
    if data is None or not selected() or current() != data.get("planner_profile"):
        return
    entries = data.setdefault("planner_calls", [])
    if len(entries) >= 32:
        return
    allowed = {"ok", "timeout", "connection", "format", "cancelled", "empty", "truncated", "http"}
    entries.append(
        {
            "profile": current(),
            "ms": max(0, round(elapsed_ms)),
            "status": status if status in allowed else "error",
            "image": bool(with_image),
        }
    )


def record_launch(app, status):
    """Keep only the launcher's canonical name and a known stage for this turn."""
    data = _clock.get()
    if data is None or type(status) is not str or status not in _LAUNCH_STATES:
        return
    from .launcher import canonical_name

    try:
        name = canonical_name(app) if type(app) is str else "other"
    except ValueError:
        name = "other"
    launches = data.setdefault("launches", [])
    launches.append({"app": name, "status": status})
    del launches[:-_LAUNCH_LIMIT]


def timed(stage, started):
    data = _clock.get()
    if data is not None and stage in ("input_ms", "observe_ms"):
        data[stage] += max(0, round((time.perf_counter() - started) * 1000))


def action_boundary(turn, started):
    """Times from the last complete transcript to entry into the executable operation.

    Unlike first_ms this ignores read-only actions and rejected tool proposals.
    No inference is made about whether the receiving application accepted the input.
    """
    data = _clock.get()
    if data is None or data is not getattr(turn, "timing", None):
        return
    final = getattr(turn, "asr_final_at", 0)
    if final and final <= started:
        data.setdefault("asr_to_action_ms", round((started - final) * 1000))
    previous = getattr(turn, "_last_action_entry", 0)
    if previous and started >= previous:
        data.setdefault("action_intervals_ms", []).append(round((started - previous) * 1000))
    turn._last_action_entry = started


def end(token, turn, state):
    _clock.reset(token)
    first = turn.first_action
    reason = (
        getattr(turn, "last_failure", "") or (turn.runtime.error if state == "failed" else "") or ""
    )
    reason_type = next(
        (
            key
            for key, rule in (
                ("quota", "配额|45000292"),
                ("access", "敏感|受保护|权限|凭据|密码|验证器"),
                ("timeout", "超时|未及时"),
                ("not_located", "定位|没找到|找不到|未找到|窗口移动"),
                ("unsupported", "不支持|无法操作|不能点击"),
                ("connection", "网络|中断|握手"),
                ("input_focus", "编辑焦点|编辑区|输入框焦点|普通可编辑输入框|未发送按键"),
                ("not_verified", "核实|核验|未确认|没有变化"),
                ("enhance_off", "智能增强"),
                ("claim_blocked", "没有操作回执|不能用承诺"),
                ("key_scope", "按键不在|快捷键"),
            )
            if re.search(rule, reason)
        ),
        "other" if reason else "",
    )
    pending = bool(getattr(turn, "pending_change", None))
    pending = pending or getattr(turn, "presentation_pending", False) is True
    controller = getattr(turn, "control", None)
    if getattr(turn, "_row_presented", False) is True:
        turn.timing["row_presented"] = True
    row = getattr(turn, "row_receipt", None)
    if isinstance(row, dict) and type(row.get("count")) is int and 0 < row["count"] <= 32:
        turn.timing["cells_read_back"] = row["count"]
    if getattr(getattr(turn, "runtime", None), "system_pointer", False) is True:
        turn.timing["pointer"] = "system"
        turn.timing["system_inputs"] = int(getattr(turn, "system_inputs", 0))
    if type(getattr(turn, "navigation_clicks", None)) is int:
        turn.timing["background_navigation"] = turn.navigation_clicks
    if type(getattr(turn, "view_prefetches", None)) is int:
        turn.timing.setdefault("pipeline", {})["frame_starts"] = turn.view_prefetches
    for key in ("ink_count", "ink_added", "ink_erased", "ink_batches"):
        if type(getattr(turn, key, None)) is int:
            turn.timing[key] = getattr(turn, key)
    interrupt = getattr(turn, "interrupt_reason", "")
    if state == "interrupted" and interrupt in (
        "speech_correction",
        "voice_stop",
        "new_intent",
        "keyboard_input",
        "voice_session_closed",
    ):
        turn.timing["interrupt_reason"] = interrupt
    scroll = getattr(turn, "scroll_receipt", None)
    if (
        isinstance(scroll, dict)
        and scroll.get("state") in ("moved", "edge", "unverified", "target_changed", "unavailable")
        and scroll.get("method") in ("position", "image", "none")
        and scroll.get("direction") in (-1, 1)
        and type(scroll.get("delta")) in (int, float)
        and abs(scroll["delta"]) < 100000
    ):
        turn.timing["scroll"] = {k: scroll[k] for k in ("state", "method", "direction", "delta")}
        if scroll["state"] in ("unverified", "unavailable", "target_changed") and state != "desktop":
            reason_type = "scroll_" + scroll["state"]
    if getattr(turn, "reply_issue", "") in ("format", "empty", "timeout", "truncated", "connection"):
        turn.timing.update(reply_issue=turn.reply_issue, reply_retries=turn.reply_retries)
    if getattr(turn, "speech_additions", None):
        turn.timing["additions"] = len(turn.speech_additions)
    if controller is not None and isinstance(getattr(controller, "reviews", None), int):
        pending = pending or bool(controller.restrict or controller.need_result)
        counts = getattr(controller, "failure_counts", None)
        if isinstance(counts, dict):
            totals = {
                key: counts[key]
                for key in (
                    "location_miss",
                    "point_limit",
                    "invalid_tool",
                    "invalid_args",
                    "missing_field",
                    "unknown_field",
                    "invalid_value",
                    "no_progress",
                    "duplicate_action",
                    "stale_choice",
                    "repeat_observe",
                    "revision",
                    "scope_mismatch",
                    "held_back",
                    "point_changed",
                    "point_occluded",
                    "lost_control",
                    "off_display",
                    "partial_input",
                    "app_busy",
                    "window_changed",
                )
                if type(counts.get(key)) is int and counts[key] > 0
            }
            if totals:
                turn.timing["failure_counts"] = totals
                if state == "failed" and reason_type in ("", "other"):
                    reason_type = next(
                        (
                            key
                            for key in (
                                "point_limit",
                                "no_progress",
                                "invalid_args",
                                "invalid_tool",
                                "location_miss",
                                "scope_mismatch",
                            )
                            if key in totals
                        ),
                        reason_type,
                    )
        turn.timing.update(
            reviews=controller.reviews,
            replans=controller.replans,
            declined=controller.blocked,
            frame_scopes=list(getattr(turn, "frame_scopes", ()))[-24:],
            verified_by=getattr(turn, "verification_method", ""),
            first_verified_ms=(
                max(0, round((turn.first_verified_at - turn.started) * 1000))
                if getattr(turn, "first_verified_at", None)
                else None
            ),
        )
    workspace = getattr(turn, "workspace_report", None)
    if workspace is not None and isinstance(getattr(workspace, "total", None), int):
        turn.timing["workspace"] = workspace.facts()
    if getattr(turn, "window_ids_required", False) is True and state == "failed":
        reason_type = "window_resolution"
    shown = getattr(turn, "presentation_receipt", None)
    if isinstance(shown, tuple) and len(shown) == 3 and shown[2] in ("active", "visible"):
        turn.timing["presented"] = shown[2]
    painted = getattr(turn, "paint_receipt", None)
    if isinstance(painted, dict):
        turn.timing["in_place"] = {
            k: painted[k]
            for k in ("design_ms", "painting_ms", "verified_cells")
            if type(painted.get(k)) is int
        }
    if state == "stop" and not reason:
        launches = turn.timing.get("launches")
        if pending and not reason_type.startswith("scroll_"):
            reason_type = "not_verified"
        elif launches:
            reason_type = _LAUNCH_FAILURES.get(launches[-1]["status"], "")
    return {
        **turn.timing,
        "outcome": state,
        "cause": reason_type,
        "total_ms": max(0, round((time.perf_counter() - turn.started) * 1000)),
        "first_ms": max(0, round((first - turn.started) * 1000)) if first else None,
        "actions": [[name if name in _ACTIONS else "other", bool(ok)] for name, ok in turn.trail[-32:]],
        "context_turns": int(getattr(turn, "context_turns", 0)),
        "unverified": pending,
        "reobservations": min(100, int(getattr(turn, "refreshes", 0))),
    }


class Recorder:
    """Enabled only in the interactive app. At most two 128 KiB log segments."""

    def __init__(self, folder=None):
        self.path = (folder or BASE / ".local") / "execution.jsonl"
        self.failed = False

    def rejected(self, reason):
        if reason in ("low_confidence", "no_route", "duplicate", "echo", "too_long"):
            self.write({"route": "local_voice", "outcome": reason})

    def write(self, fields):
        try:
            with _lock:
                self.path.parent.mkdir(exist_ok=True, parents=True)
                if self.path.is_symlink() or self.path.parent.is_symlink():
                    return
                if self.path.exists() and self.path.stat().st_size > 128 * 1024:
                    os.replace(self.path, self.path.with_suffix(".previous.jsonl"))
                with self.path.open("a", encoding="utf8") as fp:
                    row = {
                        "time": datetime.now().astimezone().isoformat(timespec="milliseconds"),
                        **fields,
                    }
                    fp.write(json.dumps(row, separators=(",", ":")) + "\n")
                self.failed = False
        except (OSError, TypeError, ValueError):
            self.failed = True
