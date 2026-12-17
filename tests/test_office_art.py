"""Excel renderer checks using only synthetic scenes or fake automation clients."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from galfdesk import office_art as art


def _stress_scene():
    # Generic geometry fixture; no production scene is selected by subject.
    scene = art.Scene(1000, 700)
    for row in range(14):
        for col in range(12):
            x, y = col * 80, row * 46
            scene.rect(x, y, 48, 32, "#131455", bottom="#775533")
            scene.oval(x, y, 32, 18, "#112299", alpha=0.7)
            scene.path(
                (x, y),
                [(x + 8, y + 15, x + 24, y + 12, x + 30, y + 40)],
                stroke="#881133",
                closed=False,
            )
    return scene


def test_scene_construction_and_palette():
    a = _stress_scene()
    b = _stress_scene()
    assert a.items == b.items
    assert 400 < len(a) <= 3000
    assert (a.width, a.height) == (1000, 700)
    assert {v.kind for v in a.items} == {"rect", "oval", "path"}
    assert any(v.bottom for v in a.items)
    assert any(v.alpha < 1 for v in a.items)
    assert sum(any(len(seg) == 6 for seg in v.points) for v in a.items) > 40
    assert art._rgb("#FF8000") == 0x0080FF


def test_vector_primitives_and_closure():
    s = art.Scene()
    assert s.circle(10, 20, 8, "#ffaa00").points == ((2, 12, 16, 16),)
    curve = s.path((0, 1), [(1, 2, 3, 4, 5, 6), (3, 4)], "#ff0000")
    assert curve.points[0] == curve.points[-1]
    line = s.line([(0, 1), (3, 4)], "#fffabc", width=2)
    assert line.closed is False and line.points[-1] == (3, 4)
    for bad in [
        lambda: s.line([(1, 1)], "#ffffff"),
        lambda: s.rect(float("nan"), 1, 3, 4, "#ffffff"),
        lambda: s.poly([(0, 1), (3, 4)], "invalid"),
        lambda: s.path((1, 2), [(1, 2, 3)], "#eeffaa"),
        lambda: s.rect(0, 0, 1, 1, "#ffffff", alpha=-0.5),
    ]:
        with pytest.raises(ValueError):
            bad()


@pytest.mark.asyncio
async def test_cancel_before_start(tmp_path):
    with pytest.raises(InterruptedError):
        await art.render_scene(
            _stress_scene(), "测试画板", tmp_path, cancelled=lambda: True, visible=False
        )
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_task_cancel_signals_worker(monkeypatch, tmp_path):
    event = asyncio.Event()

    def worker(scene, subject, folder, check, report, visible, preview):
        report("working")
        while True:
            check()

    monkeypatch.setattr(art, "_render", worker)
    task = asyncio.create_task(
        art.render_scene(
            _stress_scene(), "测试画板", tmp_path, progress=lambda _: event.set(), visible=False
        )
    )
    await asyncio.wait_for(event.wait(), timeout=3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exists,visible,count", [(True, False, 0), (False, True, 0), (False, False, 1)]
)
async def test_do_not_modify_existing_excel(monkeypatch, tmp_path, exists, visible, count):
    import win32com.client
    import win32process

    quits = []
    dummy = SimpleNamespace(
        Hwnd=101, Visible=visible, Workbooks=SimpleNamespace(Count=count), Quit=lambda: quits.append(1)
    )
    monkeypatch.setattr(win32process, "EnumProcesses", lambda: [123] if exists else [])
    monkeypatch.setattr(win32process, "GetWindowThreadProcessId", lambda _: (1, 123))
    monkeypatch.setattr(win32com.client, "DispatchEx", lambda *a, **kw: dummy)
    with pytest.raises(RuntimeError, match="专用"):
        await art.render_scene(_stress_scene(), "测试画板", tmp_path, visible=False)
    assert not quits and not hasattr(dummy, "DisplayAlerts")
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("collision", [True, False])
async def test_dedicated_cell_workbook_no_overwrite_or_external_writes(
    monkeypatch, tmp_path, collision
):
    import win32com.client
    import win32process

    grid = art.CellGrid((("#001100", "#223344"), ("#001100", "#223344")))
    original = tmp_path / "单元格画-abcdef012345.xlsx"
    if collision:
        original.write_bytes(b"existing")
    monkeypatch.setattr(art.uuid, "uuid4", lambda: SimpleNamespace(hex="abcdef012345"))
    monkeypatch.setattr(win32process, "EnumProcesses", lambda: [98])
    monkeypatch.setattr(win32process, "GetWindowThreadProcessId", lambda hwnd: (1, 211))
    books = SimpleNamespace(Count=0)
    sheet = SimpleNamespace(
        Shapes=SimpleNamespace(Count=0), Range=lambda _: SimpleNamespace(Interior=SimpleNamespace())
    )
    book = SimpleNamespace()

    def add(kind):
        assert kind == -4167
        books.Count = 1
        return book

    books.Add = Mock(side_effect=add)
    excel = SimpleNamespace(Hwnd=105, Visible=False, Workbooks=books, Quit=Mock())
    monkeypatch.setattr(win32com.client, "DispatchEx", lambda *a, **kw: excel)
    monkeypatch.setattr(art, "_layout", lambda *args: (sheet, 1, 1))

    def save(path, format_id):
        assert Path(path) == original and format_id == 51
        assert original.read_bytes() == b""
        original.write_bytes(b"synthetic")

    book.SaveAs = Mock(side_effect=save)
    book.Close = Mock(side_effect=lambda flag: setattr(books, "Count", 0))
    verify = Mock(return_value=4)
    monkeypatch.setattr(art, "verify_cells", verify)
    if collision:
        with pytest.raises(FileExistsError):
            await art.render_scene(grid, "单元格画", tmp_path, visible=False)
        assert original.read_bytes() == b"existing"
        book.SaveAs.assert_not_called()
        verify.assert_not_called()
    else:
        result = await art.render_scene(grid, "单元格画", tmp_path, visible=False)
        assert result["mode"] == "cells" and result["verified"]
        assert result["shape_count"] == 0 and result["cell_count"] == 4 and result["color_count"] == 2
        assert result["rows"] == result["columns"] == 2
        verify.assert_called_once()
    books.Add.assert_called_once()
    book.Close.assert_called_once_with(False)
    excel.Quit.assert_called_once()
    assert not excel.Visible
