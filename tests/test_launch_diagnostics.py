"""In-memory launch diagnostics; no recorder, applications, or filesystem access."""

import json
import time
from types import SimpleNamespace as NS

from galfdesk import diagnostics


def report(events=(), *, pending=False, failure="", state="stop", actions=()):
    turn = NS(
        started=time.perf_counter(),
        first_action=None,
        trail=actions,
        last_failure=failure,
        pending_change=object() if pending else None,
    )
    token = diagnostics.begin(turn, NS())
    try:
        for app, status in events:
            diagnostics.record_launch(app, status)
    finally:
        data = diagnostics.end(token, turn, state)
    return data


def test_only_canonical_app_names_and_enumerated_stages_survive():
    data = report(
        [
            ("Microsoft Excel", "window_ready"),
            (r"C:\fake\private.xlsx", "unrecognized"),
            ("arbitrary text", "blocked"),
            (None, "unavailable"),
            ("Word", "untrusted status"),
            ("Excel", ["workbook_ready"]),
            ("Excel", "workbook_ready"),
        ],
        actions=[("open_app", True), ("new_workbook", True)],
        state="desktop",
    )
    assert data["launches"] == [
        {"app": "Excel", "status": "window_ready"},
        {"app": "other", "status": "unrecognized"},
        {"app": "other", "status": "blocked"},
        {"app": "other", "status": "unavailable"},
        {"app": "Excel", "status": "workbook_ready"},
    ]
    assert data["actions"][-1] == ["new_workbook", True]
    assert all(s not in json.dumps(data) for s in ("private", "arbitrary", "Microsoft", "untrusted"))


def test_turn_local_recent_history_and_no_empty_launch_field():
    diagnostics.record_launch("Word", "window_ready")
    data = report([("Word", "unrecognized")] * 11 + [("Excel", "window_ready")])
    assert len(data["launches"]) == 8 and data["launches"][-1]["app"] == "Excel"
    assert data["cause"] == ""
    assert "launches" not in report()
    assert "launches" not in report([("Excel", "bad")])


def test_stop_uses_pending_or_last_launch_failure_without_overwriting_a_reason():
    events = [("Excel", "unavailable"), ("Excel", "unverified")]
    data = report(events, actions=[("open_app", False), ("open_app", False), ("stop", True)])
    assert data["cause"] == "not_verified"
    assert report([("Excel", "blocked")])["cause"] == "access"
    assert report([("Excel", "blocked")], pending=True)["cause"] == "not_verified"
    assert report(pending=True)["cause"] == "not_verified"
    assert report(events, pending=True, failure="等待超时")["cause"] == "timeout"
    assert report(events, state="interrupted")["cause"] == ""
