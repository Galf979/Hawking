"""All window, filesystem and UIA operations are synthetic, including activation."""

from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from galfdesk import desktop_icons as icons


@pytest.fixture
def sim(monkeypatch):
    node = NS(
        CurrentName="Example",
        CurrentProcessId=31,
        CurrentIsPassword=False,
        CurrentIsEnabled=True,
        CurrentIsOffscreen=False,
        CurrentBoundingRectangle=NS(left=-120, right=-60, top=20, bottom=80),
        GetRuntimeId=Mock(return_value=(1, 17)),
    )
    api = NS(ElementFromPoint=Mock(return_value=node), CompareElements=lambda a, b: a is b)
    action = Mock()
    env = NS(
        item=node,
        api=api,
        action=action,
        nodes=[node],
        layer=51,
        files={"example": ("Example", (2, 17, 8, 9))},
        desktop=(20, 51, 31, 578),
        patterns={"Invoke": NS(Invoke=action)},
        open_link=Mock(),
    )
    monkeypatch.setattr(icons.a, "_query", lambda fn, *args: fn(api, None, *args))
    monkeypatch.setattr(icons, "_desktop", lambda: env.desktop)
    monkeypatch.setattr(icons, "_files", lambda names: env.files)
    monkeypatch.setattr(icons, "_matches", lambda *_: env.nodes)
    monkeypatch.setattr(icons, "_at", lambda _: env.layer)
    monkeypatch.setattr(icons, "_monitor", lambda *_: 1)
    monkeypatch.setattr(icons.a, "_pattern", lambda n, lib, kind: env.patterns.get(kind))
    monkeypatch.setattr(icons, "_open_shortcut", env.open_link)
    return env


def test_exact_coordinates_in_physical_pixels_and_one_semantic_open(sim):
    (icon,) = icons.find(["Example"])
    assert (icon["hwnd"], icon["x"], icon["y"]) == (20, -90, 40)
    assert icon.get("covered", False) is False
    sim.action.assert_not_called()
    icons.invoke(icon)
    sim.action.assert_called_once_with()


def test_covered_is_opt_in_and_never_reads_the_covering_app(sim):
    sim.layer = 601
    assert not icons.find(["Example"])
    (icon,) = icons.find(["Example"], include_covered=True)
    assert icon["covered"] is True
    icons.invoke(icon)
    sim.open_link.assert_called_once()
    sim.action.assert_not_called()
    sim.api.ElementFromPoint.assert_not_called()
    sim.layer = 602
    with pytest.raises(ValueError):
        icons.invoke(icon)
    sim.layer = 51
    with pytest.raises(ValueError):
        icons.invoke(icon)
    sim.open_link.assert_called_once()
    sim.action.assert_not_called()


def test_duplicate_hidden_or_different_process_is_not_a_candidate(sim):
    sim.nodes.append(sim.item)
    assert not icons.find(["Example"])
    sim.nodes.pop()
    sim.item.CurrentIsOffscreen = True
    assert not icons.find(["Example"], include_covered=True)
    sim.item.CurrentIsOffscreen = False
    sim.item.CurrentProcessId = 99
    assert not icons.find(["Example"], include_covered=True)
    sim.item.CurrentProcessId = 31
    sim.files = {}
    assert not icons.find(["Example"], include_covered=True)
    sim.action.assert_not_called()


def test_off_display_is_not_merely_covered(sim, monkeypatch):
    monkeypatch.setattr(icons, "_monitor", lambda *_: 0)
    assert not icons.find(["Example"], include_covered=True)
    sim.api.ElementFromPoint.assert_not_called()


@pytest.mark.parametrize("change", ["desktop", "file", "position", "runtime_id", "layer", "hit", "id"])
def test_no_delivery_after_stale_evidence(sim, change):
    (icon,) = icons.find(["Example"])
    if change == "desktop":
        sim.desktop = (20, 51, 31, 999)
    elif change == "file":
        sim.files["example"] = ("Example", (2, 18, 8, 9))
    elif change == "position":
        sim.item.CurrentBoundingRectangle.left += 8
    elif change == "runtime_id":
        sim.item.GetRuntimeId.return_value = (1, 18)
    elif change == "layer":
        sim.layer = 53
    elif change == "hit":
        sim.api.ElementFromPoint.return_value = None
    else:
        icon["id"] = "untrusted"
    with pytest.raises(ValueError):
        icons.invoke(icon)
    sim.action.assert_not_called()


def test_cancellation_immediately_before_delivery_and_ambiguous_failure(sim):
    (icon,) = icons.find(["Example"])
    with pytest.raises(InterruptedError):
        icons.invoke(icon, Mock(side_effect=[False, False, False, True]))
    sim.action.assert_not_called()
    sim.action.side_effect = OSError
    legacy = Mock()
    sim.patterns["LegacyIAccessible"] = NS(CurrentDefaultAction="打开", DoDefaultAction=legacy)
    with pytest.raises(InterruptedError):
        icons.invoke(icon)
    sim.action.assert_called_once_with()
    legacy.assert_not_called()


def test_nonopen_default_action_refused_in_covered_mode(sim):
    sim.layer = 80
    legacy = NS(CurrentDefaultAction="选择", DoDefaultAction=Mock())
    sim.patterns = {"LegacyIAccessible": legacy}
    assert not icons.find(["Example"], include_covered=True)
    legacy.CurrentDefaultAction = "打开"
    (icon,) = icons.find(["Example"], include_covered=True)
    icons.invoke(icon)
    sim.open_link.assert_called_once()
    legacy.DoDefaultAction.assert_not_called()


def test_regular_explorer_folder_is_not_the_desktop(monkeypatch):
    monkeypatch.setattr(icons, "_shell", lambda: 4)
    monkeypatch.setattr(icons.NativeDesktop, "window_info", lambda h: {"exe": "explorer.exe", "pid": 7})
    monkeypatch.setattr(icons.gui, "GetClassName", lambda h: "CabinetWClass")
    monkeypatch.setattr(icons, "_find", lambda *args: 0)
    assert icons._desktop() is None
    assert icons._name("Example.LNK") == "Example"
    assert not any(icons._name(name) for name in ("../x", "x*", "aux", "file:arg", "X.lnk.lnk"))
