"""In system-pointer mode the user reaching for the real mouse or keyboard takes over."""

import asyncio
from types import SimpleNamespace

import pytest

from galfdesk.virtual import VirtualRuntime


def busy_runtime(notes, *, system_pointer):
    r = VirtualRuntime(
        lambda kind, info: notes.append((kind, info)),
        None,
        lambda: None,
        allowed={},
        system_pointer=system_pointer,
    )
    r.armed = True
    r.loop = asyncio.get_running_loop()
    r.turn = SimpleNamespace(approving=False, stream=None)
    r.task = asyncio.create_task(asyncio.sleep(20))
    r.tasks.add(r.task)
    return r


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["mouse", "key"])
async def test_system_pointer_hands_control_back(kind):
    notes = []
    r = busy_runtime(notes, system_pointer=True)
    try:
        r._manual(kind)
        await asyncio.sleep(0.05)
        assert r.armed and not r.busy
        assert ("stopped", "已交还手动控制，请给出下一条指令") in notes
    finally:
        await r.shutdown()


@pytest.mark.asyncio
async def test_background_mode_keeps_working_while_the_user_types():
    notes = []
    r = busy_runtime(notes, system_pointer=False)
    try:
        r._manual("mouse")
        r._manual("key")
        await asyncio.sleep(0.05)
        assert r.armed and r.busy and not notes
    finally:
        await r.shutdown()
