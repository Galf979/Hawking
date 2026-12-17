"""Read-only synthetic windows. No microphone, UIA provider, OCR service or screen."""

import asyncio
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from galfdesk import perception as p

RECT = (-600, 10, 1001, 501)
TARGET = {"hwnd": 22, "pid": 33, "title": "Example"}
BOX = {"x": 200, "y": 100, "end_x": 400, "end_y": 300}


@pytest.fixture
def view(monkeypatch):
    window = NS(
        hwnd=22, pid=33, serial=7, crop=AsyncMock(return_value=np.zeros((101, 201, 3), np.uint8))
    )
    runtime = NS(
        screen=NS(window=window),
        io=NS(target=22, window_rect=Mock(return_value=RECT)),
        ui_query=AsyncMock(return_value=[]),
    )
    t = NS(
        target=dict(TARGET),
        rectangle=RECT,
        runtime=runtime,
        allowed=Mock(return_value=dict(TARGET)),
        check=Mock(),
        speech_revision=1,
        dispatched_at=1.2,
    )
    t.frame = AsyncMock(return_value=(b"test", "window"))
    t.ocr = Mock(return_value=[dict(text="第二项", source="ocr", xy=[300, 200])])
    t.private = Mock(return_value=False)
    monkeypatch.setattr(p.turn_view, "evidence_frame", t.frame)
    monkeypatch.setattr(p, "_ocr", t.ocr)
    monkeypatch.setattr(p.accessibility, "private_scene", t.private)
    monkeypatch.setattr(p.accessibility, "controls", Mock(side_effect=AssertionError("real lookup")))
    return t


@pytest.mark.asyncio
async def test_private_window_after_ocr_or_new_invalid_request_discards_old_readback(view):
    view.private.side_effect = [False, True]
    await p.inspect(view, "inspect_region", BOX)
    assert not p.take(view)["matched"]
    view.readback = (view.target, view.rectangle, 1, {"matched": True})
    with pytest.raises(ValueError):
        await p.inspect(view, "find_element", {"query": "验证码"})
    assert p.take(view) is None


@pytest.mark.parametrize(
    "text",
    ["", "密钥", "验证码", "password", "12345678901", "https://example.invalid", "a@b", "a" * 97],
)
def test_reject_private_queries(text):
    with pytest.raises(ValueError):
        p.validate("find_element", dict(query=text))


@pytest.mark.parametrize("role", ["edit", "document", "password", "combobox", "spinner", "textbox"])
def test_skip_form_values_and_redact_internal_fields(role):
    data = [
        dict(name="目标", role=role),
        dict(name="目标密码", role="button"),
        dict(name="目标", role="button", runtime_id=[12], value="sensitive"),
    ]
    assert p._matches(data, "目标", False) == [dict(text="目标", role="button")]


@pytest.mark.asyncio
async def test_find_normalizes_and_prefers_exact_control(view):
    view.runtime.ui_query.return_value = [
        dict(role="button", name="Open more", x=0, y=20),
        dict(role="tabitem", name="Ｏｐｅｎ", x=-100, y=210, runtime_id=[123]),
    ]
    await p.inspect(view, "find_element", {"query": "o P e n"})
    assert p.take(view)["matches"] == [
        dict(role="tabitem", text="Ｏｐｅｎ", xy=[500, 400], source="control")
    ]
    assert p.take(view) is None
    view.frame.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("selected", "title", "ok"),
    [(True, "编辑", True), (False, "编辑", False), (True, "编辑区", False), (1, "编辑", False)],
)
async def test_selection_needs_exact_explicit_selection(view, selected, title, ok):
    view.runtime.ui_query.return_value = [
        dict(name=title, selected=selected, role="tabitem", x=-1, y=114)
    ]
    await p.inspect(view, "verify", dict(query="编辑", condition="selected"))
    assert p.take(view)["matched"] is ok
    view.frame.assert_not_awaited()


@pytest.mark.asyncio
async def test_wait_locally_rechecks_control_but_not_same_ocr_frame(view):
    view.ocr.return_value = []
    view.runtime.ui_query.side_effect = [[], [], [dict(name="就绪", role="button", x=0, y=200)]]
    await p.inspect(view, "wait_for", dict(query="就绪", timeout_ms=1000))
    assert view.runtime.ui_query.await_count == 3 and p.take(view)["matched"]
    view.ocr.assert_called_once()


@pytest.mark.asyncio
async def test_wait_timeout_is_not_absence_proof(view):
    msg = await p.inspect(view, "wait_for", dict(query="未到", timeout_ms=100))
    assert "没有取得" in msg and not p.take(view)["matched"]
    assert view.runtime.ui_query.await_count >= 2


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["target", "pid", "hwnd", "bounds", "title", "revision", "cancel"])
async def test_midflight_change_invalidates_result(view, mismatch):
    async def changed(*a):
        if mismatch == "target":
            view.runtime.io.target = 99
        if mismatch == "pid":
            view.runtime.screen.window.pid += 1
        if mismatch == "hwnd":
            view.runtime.screen.window.hwnd += 1
        if mismatch == "title":
            view.allowed.return_value["title"] = "Changed"
        if mismatch == "revision":
            view.speech_revision += 1
        if mismatch == "bounds":
            view.runtime.io.window_rect.return_value = (0, 0, 128, 128)
        if mismatch == "cancel":
            view.check.side_effect = asyncio.CancelledError
        return []

    view.runtime.ui_query.side_effect = changed
    with pytest.raises((ValueError, asyncio.CancelledError)):
        await p.inspect(view, "verify", {"query": "第二项"})
    view.ocr.assert_not_called()
    assert p.take(view) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["title", "bounds", "revision", "none"])
async def test_take_once_and_only_for_unchanged_turn(view, mismatch):
    await p.inspect(view, "inspect_region", BOX)
    view.runtime.screen.window.crop.assert_awaited_once_with((-400, 60, 201, 101))
    view.frame.assert_awaited_once_with(view, after=1.2)
    if mismatch == "title":
        view.target["title"] = "Changed"
    if mismatch == "bounds":
        view.rectangle = (0, 0, 20, 20)
    if mismatch == "revision":
        view.speech_revision += 1
    result = p.take(view)
    if mismatch == "none":
        assert result["matched"] and result["matches"][0]["source"] == "ocr"
    else:
        assert result is None
    assert p.take(view) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["private", "desktop", "none", "new_frame", "empty"])
async def test_no_foreign_stale_or_private_ocr(view, bad):
    if bad == "private":
        view.private.return_value = True
    if bad in ("desktop", "none"):
        view.frame.return_value = (b"image", bad)
    if bad == "empty":
        view.frame.return_value = (None, "window")
    if bad == "new_frame":

        def stale(*a):
            view.runtime.screen.window.serial += 1
            return [dict(text="第二项", xy=[300, 200])]

        view.ocr.side_effect = stale
    await p.inspect(view, "find_element", dict(query="第二项"))
    assert not p.take(view)["matched"]
    if bad != "new_frame":
        view.ocr.assert_not_called()
    if bad in ("desktop", "none", "empty"):
        view.runtime.screen.window.crop.assert_not_awaited()


@pytest.mark.asyncio
async def test_simulated_ocr_rescaling_and_redaction(monkeypatch):
    writer = Mock()
    bitmap = Mock()
    word = NS(text="标签", bounding_rect=NS(x=10, y=10, width=20, height=20))
    lines = [NS(text=text, words=[word]) for text in ("密码 12", "https://example.invalid", "标签")]
    engine = NS(recognize_async=AsyncMock(return_value=NS(lines=lines)))
    monkeypatch.setitem(
        sys.modules,
        "winrt.windows.graphics.imaging",
        NS(
            BitmapAlphaMode=NS(IGNORE=0),
            BitmapPixelFormat=NS(BGRA8=1),
            SoftwareBitmap=NS(create_copy_from_buffer=Mock(return_value=bitmap)),
        ),
    )
    monkeypatch.setitem(sys.modules, "winrt.windows.storage.streams", NS(DataWriter=lambda: writer))
    monkeypatch.setitem(
        sys.modules,
        "winrt.windows.media.ocr",
        NS(
            OcrEngine=NS(
                max_image_dimension=2000, try_create_from_user_profile_languages=lambda: engine
            )
        ),
    )
    result = await p.recognize(np.zeros((100, 200, 3), np.uint8), (-400, 60, 200, 100), RECT)
    assert result == [dict(text="标签", xy=[210, 120], source="ocr")]
    writer.close.assert_called_once()
    bitmap.close.assert_called_once()
