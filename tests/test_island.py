"""No credentials, user windows or network required for controller regression tests."""

import asyncio
from types import SimpleNamespace

import numpy as np
import pytest
from PySide6.QtWidgets import QApplication

from galfdesk.background import BackgroundDesktop
from galfdesk.island import Island
from galfdesk.live import NoiseGate, meaningful
from galfdesk.media import CHUNK
from galfdesk.panel import Panel
from galfdesk.virtual import VirtualRuntime, explicit_link


def test_tap_noise_does_not_start_a_task():
    gate = NoiseGate()
    gate.vad = SimpleNamespace(is_speech=lambda p, rate: any(p))
    for _ in range(6):
        for i in range(19):
            pulse = np.full(320, 1800, dtype="<i2").tobytes() if i < 3 else bytes(CHUNK)
            assert gate.filter(pulse)[0] == bytes(CHUNK)
    assert not meaningful("嗯，呃，啊。")
    assert meaningful("请查一下火山引擎大会")


def test_matching_link_is_unambiguous():
    links = {
        1: {"name": "【活动】日程介绍", "role": "hyperlink"},
        2: {"name": "【活动】展区介绍", "role": "hyperlink"},
    }
    assert explicit_link("点击左侧的展区介绍", links) == links[2]
    assert explicit_link("不要点击展区介绍", links) is None
    assert explicit_link("点击日程介绍或展区介绍", links) is None
    assert explicit_link("请搜索一个网站", links) is None


@pytest.mark.asyncio
async def test_normal_input_and_single_escape_do_not_cancel():
    stopped = asyncio.Event()
    r = VirtualRuntime(lambda *_: None, None, stopped.set, allowed={})
    r.armed = True
    r.loop = asyncio.get_running_loop()
    assert isinstance(r.io, BackgroundDesktop)
    r.turn = SimpleNamespace(approving=False, stream=None)
    r.task = asyncio.create_task(asyncio.sleep(20))
    r.tasks.add(r.task)
    try:
        for signal in ("key", "mouse", "mouse", "escape"):
            r._manual(signal)
        await asyncio.sleep(0.02)
        assert r.armed and r.busy and not r.fence.is_set()
        r._manual("escape")
        await asyncio.wait_for(stopped.wait(), 1)
        assert not r.armed and r.fence.is_set()
    finally:
        await r.shutdown()


@pytest.mark.asyncio
async def test_starts_disconnected_and_edit_does_not_preempt(monkeypatch):
    monkeypatch.setattr(
        "galfdesk.island._speaker_backend",
        lambda: SimpleNamespace(enabled=lambda: False, registered=lambda: False),
    )
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    p = Panel()
    bar = Island(p)
    try:
        assert bar.engine is None and bar.channel is None and bar.boost.isChecked()
        assert bar.width() <= 350 and bar.height() <= 60
        bar.engine = SimpleNamespace(busy=True)
        bar.editor.setText("先打字但暂不发送")
        bar.editor.textEdited.emit(bar.editor.text())
        assert bar.engine.busy and bar.channel is None
    finally:
        bar.engine = None
        bar.loop.stop()
        bar.hide()
        app.removeEventFilter(p)
        p.screen.close()
