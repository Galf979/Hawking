"""Synthetic Qwen providers, in-memory windows and no external model or desktop access."""

import asyncio
import json
import sys
import time
from contextlib import asynccontextmanager
from types import ModuleType
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from galfdesk import planner, provider_scope, window_ops
from galfdesk.live import SpokenPlan
from galfdesk.pipeline import Pipeline
from galfdesk.runtime import Call, ProtocolFailure
from galfdesk.virtual import VirtualRuntime, VirtualTurn

WIN = {"hwnd": 45, "pid": 171, "title": "合成窗口", "exe": "fixture.exe"}
VIEW = {"active": "合成窗口", "user_view": "active", "window_id": 4, "controls": []}


def forbidden(*args, **kwargs):
    pytest.fail("unexpected provider, external capture or desktop access")


@asynccontextmanager
async def no_capture():
    yield


@pytest_asyncio.fixture
async def runtime(monkeypatch):
    for attr in ("load_ark", "_post", "request_json"):
        monkeypatch.setattr(planner, attr, forbidden)
    for attr in ("launch", "stage", "collect", "light_observation"):
        monkeypatch.setattr(Pipeline, attr, forbidden)
    native = NS(
        target=WIN["hwnd"],
        window_info=Mock(return_value=WIN.copy()),
        foreground=forbidden,
        last_value_verified=False,
        close=Mock(),
    )
    r = VirtualRuntime(Mock(), forbidden, forbidden, model_led=True, native=native, allowed={})
    assert not r.qwen_only
    r.qwen_only = True
    r.enhance = False
    r.armed = True
    r.feed = NS(active=no_capture, shutdown=AsyncMock(), frame=lambda: None)
    r.screen.get = r.screen.window.get = r.inject = forbidden
    r.screen.window.rect = (0, 0, 800, 480)
    r.focus = r.leave_panel = AsyncMock()

    async def observe(t):
        t.target = t.target or WIN.copy()
        t.windows = {4: t.target}
        return dict(VIEW)

    monkeypatch.setattr(VirtualTurn, "observe", observe)
    try:
        yield r
    finally:
        await r.shutdown()


def synthetic_turn(r, text):
    t = VirtualTurn(r, r.generation, text=text)
    t.target = WIN.copy()
    t.windows = {4: t.target}
    t.snapshot = dict(VIEW)
    return t


async def send(t, name, **args):
    call = Call(f"test-{len(t.seen)}", name, json.dumps(args, ensure_ascii=False))
    return await t.apply([call])


@pytest.mark.asyncio
async def test_keyboard_always_uses_qwen_provider_and_shared_controller(runtime, monkeypatch):
    selected = []

    class QwenText:
        def __init__(self, text):
            self.goal = self.transcript = text
            selected.append(text)

        async def run(self, t, audio):
            assert audio is None and t.control.qwen_only and not t.runtime.enhance
            assert provider_scope.qwen_only.get()
            assert await asyncio.to_thread(provider_scope.qwen_only.get)
            await send(t, "clarify", question="需要查看哪一项？")

    module = ModuleType("galfdesk.qwen_live")
    module.QwenText = QwenText
    monkeypatch.setitem(sys.modules, module.__name__, module)
    runtime.enhance = True
    await runtime.start(None, NS(run=forbidden), text="查看其中一项")
    assert selected == ["查看其中一项"]
    assert runtime.last["mode"] == "clarify"
    assert not provider_scope.qwen_only.get()


@pytest.mark.asyncio
async def test_missing_or_seed_voice_provider_never_uses_previous_connection(runtime):
    runtime.provider = NS(run=forbidden)
    for provider in (
        None,
        NS(q=object(), transcript="", run=forbidden),
        SpokenPlan.__new__(SpokenPlan),
    ):
        with pytest.raises(ProtocolFailure):
            runtime.start(None, provider)
    assert not runtime.busy


@pytest.mark.asyncio
async def test_qwen_scope_restored_when_provider_fails_or_is_cancelled(runtime, monkeypatch):
    t = synthetic_turn(runtime, "test")
    for failure in (RuntimeError, asyncio.CancelledError):

        async def run(*args, exc=failure):
            assert provider_scope.qwen_only.get()
            raise exc()

        monkeypatch.setattr(runtime, "_run_provider", run)
        with pytest.raises(failure):
            await runtime._run(t, NS(), None)
        assert not provider_scope.qwen_only.get()


@pytest.mark.asyncio
async def test_voice_standalone_window_goal_can_finish_on_native_receipt(runtime, monkeypatch):
    select = AsyncMock(return_value=WIN.copy())
    change = AsyncMock(return_value=WIN.copy())
    monkeypatch.setattr(window_ops, "select_observed", select)
    monkeypatch.setattr(window_ops, "set_window_state", change)

    async def run(t, audio):
        assert t.speech_turn and t.transcript == "把当前窗口最大化"
        assert provider_scope.qwen_only.get()
        t.control.qwen_frame("window", time.perf_counter())
        assert t.result is None and not t.control.effects
        await send(t, "window_state", action="maximize", window=4)

    voice = NS(q=object(), transcript="把当前窗口最大化", initial_tool="window_state", run=run)
    await runtime.start(None, voice)
    assert runtime.last["mode"] == "desktop"
    assert runtime.turn.verification_method == "native"
    select.assert_awaited_once()
    change.assert_awaited_once()


@pytest.mark.asyncio
async def test_wrong_window_action_does_not_reach_executor(runtime, monkeypatch):
    monkeypatch.setattr(window_ops, "select_observed", forbidden)
    monkeypatch.setattr(window_ops, "set_window_state", forbidden)
    t = synthetic_turn(runtime, "把当前窗口最大化")
    reply = await send(t, "window_state", action="minimize", window=4)
    assert not reply["ok"] and reply["replan"] and t.result is None


@pytest.mark.asyncio
async def test_compound_turn_keeps_both_steps_and_requires_explicit_evidence(runtime):
    t = synthetic_turn(runtime, "请把当前窗口显示到前台，然后最大化")

    async def present(*_):
        t.presentation_pending = False
        t.presentation_receipt = (45, 171, "active")
        return "窗口已显示"

    async def change(action, *args, **kwargs):
        t.window_receipt = action
        t.state_window = WIN.copy()
        return "窗口已最大化"

    t.present_target = present
    t.change_window = change
    first = await send(t, "present_window", window=4, after="finish")
    assert first["ok"] and not first["goal_complete"] and first["replan"] and not t.result
    second = await send(t, "window_state", action="maximize", window=4)
    assert second["ok"] and not second["goal_complete"] and not t.result
    assert not (await send(t, "finish", summary="已完成"))["ok"]
    done = await send(
        t, "finish", summary="窗口已显示并最大化", evidence="窗口在前台，已回读最大化状态"
    )
    assert done["ok"] and t.result["mode"] == "desktop"


@pytest.mark.asyncio
async def test_drawing_requires_a_post_effect_frame_of_the_original_target(runtime):
    t = synthetic_turn(runtime, "在这一页作画")
    t.operate = AsyncMock(return_value="收到笔迹")
    t.control.qwen_frame("window", time.perf_counter())
    result = await send(t, "draw_path", points="160,170 190,210")
    assert result["ok"] and result["requires_visual_check"] and not t.result
    finish = {"summary": "已画好", "evidence": "窗口中已显示线段"}
    assert not (await send(t, "finish", **finish))["ok"]
    t.control.qwen_frame("desktop", time.perf_counter())
    assert not (await send(t, "finish", **finish))["ok"]
    t.target = {**WIN, "hwnd": 46}
    t.control.qwen_frame("window", time.perf_counter())
    assert not (await send(t, "finish", **finish))["ok"]
    t.target = WIN.copy()
    t.control.qwen_frame("window", time.perf_counter())
    assert (await send(t, "finish", **finish))["ok"]
    t.operate.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_evidence_only_finish_no_repeated_or_uncertain_writes(runtime):
    t = synthetic_turn(runtime, "在原普通字段填写示例")
    t.operate = AsyncMock(return_value="已派发")
    finish = {"summary": "已完成", "evidence": "新文字可见"}
    t.control.qwen_frame("window", time.perf_counter())
    assert not (await send(t, "finish", **finish))["ok"]
    assert (await send(t, "write_text", text="示例"))["ok"]
    assert not (await send(t, "write_text", text="示例"))["ok"]
    t.uncertain.add("write_text")
    t.control.qwen_frame("window", time.perf_counter())
    assert not (await send(t, "finish", **finish))["ok"]
    assert not t.result
    t.operate.assert_awaited_once()
