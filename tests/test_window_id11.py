"""Synthetic observation IDs and Win32 metadata. No real windows or process lookups."""

from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from galfdesk import window_ops as w

APP = {"hwnd": 8028, "pid": 7204, "exe": "ExampleCanvas.exe", "title": "Sample notes"}
TWIN = {**APP, "hwnd": 8030}


def forbidden(*args, **kwargs):
    pytest.fail("no enumeration, other-window resolution, launch or desktop action")


@pytest.fixture
def env(monkeypatch):
    live = dict(APP)
    state = NS(windows={2: dict(APP), 4: dict(TWIN)}, live=live, created=150)

    def info(h):
        assert h == APP["hwnd"]
        return live.copy()

    state.io = NS(
        target=TWIN["hwnd"],
        window_info=Mock(side_effect=info),
        foreground=forbidden,
        windows=forbidden,
        activate=forbidden,
    )
    state.gui = NS(
        IsWindowVisible=Mock(return_value=True),
        IsWindowEnabled=Mock(return_value=True),
        GetAncestor=lambda h, k: h,
        GetWindow=Mock(return_value=0),
        GetWindowLong=Mock(return_value=0),
        GetClassName=Mock(return_value="SyntheticFrame"),
        IsIconic=forbidden,
        SetWindowPos=forbidden,
    )
    monkeypatch.setattr(w, "gui", state.gui)
    monkeypatch.setattr(w, "win32process", NS(GetWindowThreadProcessId=lambda h: (55, live["pid"])))
    monkeypatch.setattr(w, "_birth", lambda pid: state.created)
    monkeypatch.setattr(w, "_dwm", lambda *a: 0)
    monkeypatch.setattr(w, "_send_to", forbidden)
    monkeypatch.setattr(w.launcher, "open_application", forbidden)
    monkeypatch.setattr(w.launcher, "resolve_application", forbidden)
    monkeypatch.setattr(w.launcher, "_running_image", forbidden)
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize("app", ["", "ExampleCanvas", "exampleCANVAS.EXE"])
async def test_unregistered_image_is_pinned_to_displayed_id(env, app):
    result = await w.select_observed(env.io, env.windows, 2, app, allowed={APP["hwnd"]: APP["pid"]})
    assert result == APP and result is not env.windows[2]
    assert env.io.window_info.call_count == 2


@pytest.mark.asyncio
async def test_ordinal_is_not_a_raw_hwnd_or_a_request_to_search(env):
    for wrong in (APP["hwnd"], True, 2.0, "2", 0, -1, 8, None):
        assert await w.select_observed(env.io, env.windows, wrong) is None
    for app in (
        "Sample notes",
        "Canvas",
        "ExampleCanvas.exe /s",
        r"C:\X\ExampleCanvas.exe",
        "../ExampleCanvas",
        None,
    ):
        assert await w.select_observed(env.io, env.windows, 2, app) is None
    assert await w.select_observed(env.io, env.windows, 2, excluded={APP["hwnd"]}) is None
    assert await w.select_observed(env.io, env.windows, 2, allowed={}) is None
    env.io.window_info.assert_not_called()
    assert await w.select_observed(env.io, env.windows, 2, allowed={APP["hwnd"]: 7}) is None
    assert await w.select_observed(env.io, env.windows, 2, "浏览器") is None


@pytest.mark.asyncio
async def test_known_alias_retains_verified_family_match(env, monkeypatch):
    env.windows[2]["exe"] = env.live["exe"] = "notepad.exe"
    verified = Mock(return_value=True)
    monkeypatch.setattr(w.launcher, "_running_image", verified)
    assert await w.select_observed(env.io, env.windows, 2, "记事本") == env.live
    verified.assert_called_once()
    verified.return_value = False
    assert await w.select_observed(env.io, env.windows, 2, "记事本") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value", [("pid", 100), ("exe", "Different.exe"), ("title", "Other view")]
)
async def test_refuse_stale_or_changed_target_even_on_same_hwnd(env, field, value):
    env.live[field] = value
    assert await w.select_observed(env.io, env.windows, 2) is None
    env.io.window_info.side_effect = [dict(APP), dict(env.live)]
    assert await w.select_observed(env.io, env.windows, 2) is None


@pytest.mark.asyncio
async def test_observation_revoked_during_read_is_not_used(env):
    def refreshed(h):
        env.windows[2] = TWIN
        return dict(APP)

    env.io.window_info.side_effect = refreshed
    assert await w.select_observed(env.io, env.windows, 2) is None


@pytest.mark.asyncio
async def test_reject_protected_system_self_and_overlay_windows(env):
    for changes in (
        dict(title="身份验证器"),
        dict(title="登录"),
        dict(exe="powershell.exe"),
        dict(pid=w.os.getpid()),
        dict(title="Sign in"),
        dict(title="安全桌面"),
    ):
        env.windows[2] = dict(APP, **changes)
        env.live.update(env.windows[2])
        assert await w.select_observed(env.io, env.windows, 2) is None
    env.windows[2] = dict(APP)
    env.live.update(APP)
    for cls in ("Progman", "Shell_TrayWnd", "#32770"):
        env.gui.GetClassName.return_value = cls
        assert await w.select_observed(env.io, env.windows, 2) is None
    env.gui.GetClassName.return_value = "SyntheticFrame"
    for style in (w.C.WS_EX_NOACTIVATE, w.C.WS_EX_TOOLWINDOW):
        env.gui.GetWindowLong.return_value = style
        assert await w.select_observed(env.io, env.windows, 2) is None
