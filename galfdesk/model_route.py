"""Per-task Ark model routing. Captured by asyncio tasks and asyncio.to_thread."""

from contextlib import contextmanager
from contextvars import ContextVar
from types import MappingProxyType

MODELS = MappingProxyType(
    {
        "deepseek": "deepseek-v4-1-flash-261214",
        "evolving": "doubao-seed-evolving",
        "turbo": "doubao-seed-2-2-turbo-261215",
    }
)
_active = ContextVar("galfdesk_planner_profile", default="legacy")


def current():
    return _active.get()


def selected():
    # Realtime retains control; only a necessary handoff uses this deputy.
    return MODELS.get("deepseek" if current() == "realtime" else current())


@contextmanager
def use_profile(profile):
    if not isinstance(profile, str) or profile not in ("legacy", "realtime", *MODELS):
        raise ValueError("未知桌面规划模式。")
    mark = _active.set(profile)
    try:
        yield
    finally:
        _active.reset(mark)
