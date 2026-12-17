"""The experiment selector and startup flags, with in-memory engines only."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from PySide6.QtWidgets import QApplication

import main
from galfdesk import island


@pytest.fixture
def make_desk(monkeypatch):
    monkeypatch.setattr(
        island, "_speaker_backend", lambda: NS(enabled=lambda: False, registered=lambda: False)
    )
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    if app.platformName() != "offscreen":
        pytest.skip("Only running provider controls offscreen")
    app.setQuitOnLastWindowClosed(False)
    monkeypatch.setattr(island, "ReplyVoice", lambda: Mock(speaking=False, error="", playback=None))
    monkeypatch.setattr(island.NativeDesktop, "foreground", lambda: 0)
    monkeypatch.setattr(island, "load_key", lambda: pytest.fail("unexpected credential access"))
    monkeypatch.setattr(island, "Duplex", Mock(side_effect=AssertionError("unexpected socket")))
    panels = []
    armed = []

    def create(*args, **kwargs):
        engine = NS(busy=False, turn=None, start=Mock(), disarm=Mock(), shutdown=AsyncMock())

        def arm():
            armed.append(
                (engine.qwen_only, engine.planner_profile, engine.enhance, kwargs["model_led"])
            )

        engine.arm = arm
        return engine

    monkeypatch.setattr(island, "VirtualRuntime", create)

    def maker(*argv):
        ui = island.Island(**main._model_options(argv))
        ui.ghost.hold = Mock()
        ui.exclusions = lambda: set()
        panels.append(ui)
        return ui, armed

    yield maker
    for ui in panels:
        ui.engine = ui.channel = None
        ui.loop.stop()
        ui.tracker.stop()
        ui.ghost.close()
        ui.deleteLater()
    app.processEvents()


@pytest.mark.parametrize(
    "profile,group,model",
    [
        ("deepseek", "A", "DeepSeek V4.1 Flash 1214"),
        ("evolving", "B", "Seed Evolving"),
        ("turbo", "C", "Seed 2.2 Turbo"),
    ],
)
@pytest.mark.asyncio
async def test_startup_disclosure_and_session_lock(make_desk, profile, group, model):
    ui, armed = make_desk("--show-controls", "--planner-profile", profile, "--background-pointer")
    ui.system_pointer.setChecked(False)
    assert ui.planner_profile == profile and ui.model_picker.isEnabled()
    assert not ui.qwen_only and ui.boost.isChecked() and not ui.boost.isEnabled()
    compact = "DeepSeek 1214" if profile == "deepseek" else model
    assert ui.model_picker.currentText() == f"{group} · 豆包实时 + {compact}"
    assert all(x in ui.scope.text() for x in ("豆包", "整个屏幕", model, "方舟", "截图", "计费"))
    ui.share.setChecked(False)
    assert "任务窗口" in ui.scope.text() and "整个屏幕" not in ui.scope.text()
    ui.track()
    assert all(x in ui.accessibleDescription() for x in (model, "后台模式", "语音未开启", "空闲"))
    assert (
        ui.model_picker.fontMetrics().horizontalAdvance(ui.model_picker.currentText())
        <= ui.model_picker.width() - 30
    )
    ui.submit("查看窗口")
    assert armed == [(False, profile, True, True)]
    assert not ui.model_picker.isEnabled()
    for other in ("qwen", "doubao", "evolving", "deepseek", "turbo"):
        ui.model_picker.setCurrentIndex(ui.model_picker.findData(other))
        assert ui.planner_profile == profile and ui.model_picker.currentData() == profile
    ui.engine.start.assert_called_once()
    ui.stop()
    await asyncio.gather(*list(ui.jobs))
    assert ui.model_picker.isEnabled() and not ui.boost.isEnabled()
    ui.model_picker.setCurrentIndex(ui.model_picker.findData("doubao"))
    assert ui.boost.isEnabled() and ui.planner_profile == "legacy"


@pytest.mark.asyncio
async def test_exact_legacy_checkbox_restored_across_other_models(make_desk):
    ui, armed = make_desk()
    ui.boost.setChecked(False)
    for key in ("evolving", "turbo", "qwen", "deepseek", "qwen", "doubao"):
        ui.model_picker.setCurrentIndex(ui.model_picker.findData(key))
        assert ui.boost.isChecked() == (key in island.PLANNER_PROFILES)
        assert ui.boost.isEnabled() == (key == "doubao")
    ui.ensure()
    assert armed == [(False, "legacy", False, True)]
    ui.stop()
    await asyncio.gather(*list(ui.jobs))


def test_no_implicit_change_or_conflicting_provider_flags():
    assert main._model_options(["--show-controls"]) == {}
    assert main._model_options(["--background-pointer", "--qwen"]) == {"qwen": True}
    assert main._model_options(["--planner-profile=turbo"]) == {"planner_profile": "turbo"}
    with pytest.raises(SystemExit):
        main._model_options(["--planner-profile", "other"])
    with pytest.raises(SystemExit):
        main._model_options(["--planner-profile", "evolving", "--qwen"])
