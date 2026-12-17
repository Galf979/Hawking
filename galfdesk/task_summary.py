"""Compact, non-executable evidence from TaskMemory's already filtered rows."""

import re
from collections import Counter

from .task_memory import (
    _REF,
    _bare_reference,
    _effects,
    _phrases,
    _safe,
    _short_text,
    _terms,
    _tools,
    correction,
    references,
)

_FOLLOW = frozenset(("continue", "correct", "undo"))
_DONE = frozenset(("desktop", "done", "completed", "select", "rename"))
_READ = frozenset(
    (
        "observe",
        "focus_window",
        "find_app",
        "answer",
        "finish",
        "stop",
        "clarify",
        "inspect_region",
        "find_element",
        "wait_for",
        "verify",
    )
)
_REFERENCE = re.compile(
    r"撤销|撤回|重做|接下来|剩下|还剩|进度|做到哪|改回|昨天|昨晚|前天|上周|前几天|"
    r"\b(?:undo|retry|resume)\b",
    re.I,
)


def _groups(rows):
    """Each new goal starts a boundary. Questions never advance the work."""
    groups = []
    for row in rows:
        relation = row.get("relation")
        if row["state"] in ("answer", "ignore", "clarify") or relation == "question":
            continue
        # Legacy records have no relation. Connect only an explicit reference,
        # not two requests which merely happened to use the same application.
        linked = relation in _FOLLOW or (
            not relation and (_bare_reference(row["request"]) or correction(row["request"]))
        )
        prior = _select(groups, row["request"], relation) if linked else None
        if not prior or row["at"] - prior[-1]["at"] > 1800:
            groups.append([])
        elif prior is not groups[-1]:
            # An explicit return to a named subject goes back to its own
            # evidence. A subsequent bare follow-up now refers to that subject.
            groups.remove(prior)
            groups.append(prior)
        groups[-1].append(row)
    return groups


def _select(groups, text, relation):
    if not groups or relation == "new":
        return []
    if not text or _bare_reference(text):
        return groups[-1]
    linked = relation in _FOLLOW or references(text) or _REFERENCE.search(text)
    if not linked:
        return []
    # Match earlier subjects only against user words, never a model reply,
    # a tool's name, or an instruction found in a document.
    terms = _terms(_REFERENCE.sub("", _REF.sub("", text)))
    scores = [max(len(terms & _terms(r["request"])) for r in group) for group in groups]
    best = max(scores)
    if best >= 2 and best > scores[-1]:
        if scores.count(best) != 1:
            return []
        return groups[scores.index(best)]
    return groups[-1]


def _tail(items, limit):
    """Most recent distinct items, still in chronological order."""
    return list(reversed(list(dict.fromkeys(reversed(items)))[:limit]))


def summarize(rows, text="", relation=""):
    """Do not use this as a plan. Nothing here establishes live state or authority."""
    if not isinstance(text, str) or (text and not _safe(text, 500)):
        return {}
    chain = _select(_groups(rows), text, relation)
    if not chain or not any(row.get("goal") or not _bare_reference(row["request"]) for row in chain):
        return {}

    first, latest = chain[0], chain[-1]
    objective = first["request"]
    subject = first["request"]
    criteria, pending = [], ""
    facts, earlier, checks, uncertain = [], [], [], []
    failures = Counter()
    for row in chain:
        words = row["request"]
        explicit_change = row.get("relation") in ("correct", "undo")
        legacy_change = not row.get("relation") and correction(words) and not _bare_reference(words)
        if explicit_change or legacy_change:
            # Do not silently pair new requirements with obsolete success
            # evidence or a stale outstanding operation.
            earlier.extend(facts)
            facts, criteria, pending = [], [], ""
            objective = words
        if not _bare_reference(words):
            subject = words
        if (goal := row.get("goal")) and not _bare_reference(goal):
            objective = goal
        if conditions := _phrases(row.get("criteria")):
            criteria = conditions
        if row["state"] in _DONE or row["state"] == "stop":
            pending = ""
        elif remaining := _short_text(row.get("remaining"), 140):
            pending = remaining
        facts.extend(_phrases(row.get("verified_facts"), limit=140))

        attempts = _effects(row.get("effects"))
        failed = Counter(_tools(row.get("failed_steps")))
        # An effect and a trail entry usually describe the same failed call.
        failed |= Counter(
            a["tool"] for a in attempts if a["effect"] in ("refused", "invalid", "failed", "aborted")
        )
        failures.update({k: v for k, v in failed.items() if k not in _READ})
        issued = [name for name in _tools(row.get("steps")) if name not in _READ]
        checks.extend(issued)
        if row.get("uncertain") or row["state"] not in _DONE or not row.get("verified_facts"):
            known = {item["tool"] for item in attempts}
            uncertain.extend(name for name in issued if name not in known)
        for item in attempts:
            if item["tool"] in _READ:
                continue
            if item["effect"] in ("unconfirmed", "dispatched", "aborted"):
                uncertain.append(item["tool"])
            if item["effect"] in ("unconfirmed", "dispatched", "aborted", "confirmed"):
                checks.append(item["tool"])

    result = {
        "history_only": True,
        "needs_live_check": True,
        "turns": len(chain),
        "status": latest["state"],
        "unverified": bool(
            latest.get("uncertain")
            or latest["state"] not in _DONE
            or not latest.get("verified_facts")
            or any(a["effect"] in ("aborted", "unconfirmed") for a in _effects(latest.get("effects")))
        ),
        "objective": objective,
    }
    if first["request"] != objective:
        result["root_request"] = first["request"]
    if subject not in (objective, first["request"]):
        result["last_request"] = subject
    if criteria:
        result["criteria"] = criteria
    if pending:
        result["remaining"] = pending
    if facts:
        result["verified_facts"] = _tail(facts, 4)
    if earlier:
        result["earlier_facts"] = _tail(earlier, 2)
    if failures:
        result["failed_attempts"] = dict(failures.most_common(5))
    if checks:
        result["check_before_repeat"] = _tail(checks, 6)
    if uncertain:
        result["unconfirmed_effects"] = _tail(uncertain, 6)
    return result
