"""Closed-vocabulary generation, cell rasterization and file verification without Excel or API calls."""

import asyncio
import re
import threading
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock
from zipfile import ZipFile

import pytest

from galfdesk import art, planner
from galfdesk import cell_art as cells
from galfdesk import office_art as excel
from galfdesk.runtime import ProtocolFailure


def recipe():
    return dict(
        mode="vector",
        canvas=[100, 100],
        background="#FFFFFF",
        shapes=[["rect", "#0022FF", 0, 0, 50, 100], ["oval", "#FF5544", 25, 25, 50, 50]],
    )


def turn_for(path, command):
    runtime = NS(
        screen=NS(allowed={}),
        art_visible=False,
        art_test=True,
        art_dir=path,
        art_preview=True,
        generation=2,
        armed=True,
        enhance=True,
        fence=threading.Event(),
        notify=Mock(),
        last_artifact=None,
    )
    return NS(
        runtime=runtime,
        text=command,
        transcript="低优先级转写",
        generation=2,
        event=Mock(),
        check=Mock(),
        first_action=None,
    )


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def denied(*a, **kw):
        pytest.fail("no network, credentials or real Excel")

    monkeypatch.setattr(planner, "load_ark", denied)
    monkeypatch.setattr(planner, "_post", denied)
    monkeypatch.setattr(excel, "_render", denied)


@pytest.mark.parametrize(
    ("command", "mode"),
    [
        ("Excel 单元格填色画一个轮廓", "cells"),
        ("用格子上色", "cells"),
        ("pixel art in Excel", "cells"),
        ("在Excel里用矢量图画一株草", "vector"),
        ("不要用单元格，使用自由曲线", "vector"),
        ("只用单元格颜色，不准用矢量图形", "cells"),
        ("用 Excel 作画", "auto"),
    ],
)
def test_medium(command, mode):
    assert art._mode(command) == mode


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("32×16 像素画", (32, 16)),
        ("16行32列", (32, 16)),
        ("64列，30行", (64, 30)),
        ("64X64", (64, 64)),
        ("不指定大小", None),
    ],
)
def test_grid(raw, expected):
    assert art._grid(raw) == expected


@pytest.mark.parametrize(
    "shape",
    [
        ["line", "#112233", 1, 2, 3],
        ["eval", "#112233", 1, 2, 3, 4],
        ["rect", "#112233", 0, 0, 101, 50],
        ["oval", "#112233", True, 1, 1, 1],
        ["poly", "#112233", 0, 0, 1, 1, 1, 1],
        ["stroke", "#112233", 0, 0, 0, 20, 10],
        ["blob", "#112233", 0, 0, 1, 2, 3, 4, 5],
        ["line", "#112233", 0, 0, float("nan"), 0],
        ["line", "#112233", 0, 0, float("inf"), 2],
        ["line", "=bad()", 1, 0, 3, 2],
    ],
)
def test_rejects_unsafe_geometry(shape):
    with pytest.raises(ValueError):
        art.from_recipe({**recipe(), "shapes": [shape]})


def test_cell_geometry_and_editability():
    grid = art._plan(recipe(), "cells", (4, 4))
    assert grid.area == "A1:D4"
    assert grid.pixels[0] == ("#0022FF", "#0022FF", "#FFFFFF", "#FFFFFF")
    assert grid.pixels[1] == ("#0022FF", "#FF5544", "#FF5544", "#FFFFFF")
    assert cells.column(27) == "AA"
    assert cells.column(192) == "GJ"
    with pytest.raises(ValueError):
        art._plan(recipe(), "cells", (192, 192))
    with pytest.raises(ValueError):
        art.from_recipe({**recipe(), "vba": "forbidden"})
    with pytest.raises(ValueError):
        art.from_recipe({**recipe(), "canvas": [0, 200]})


def test_paths_and_batched_addresses():
    data = recipe()
    data["shapes"] += [
        ["curve", "#000000", 3, 1, 1, 20, 50, 45, 30, 99, 99],
        ["blob", "#FFAABB", 0, 40, 5, 49, 27, 21, 45, 10],
        ["poly", "#CC5500", 2, 30, 50, 75, 30, 70],
        ["stroke", "#DDEE55", 3, 90, 5, 95, 75],
    ]
    grid = art._plan(data, "cells", (100, 100))
    assert len(set(sum(grid.pixels, ()))) >= 6
    visited = {}
    for ink, address in cells._groups(grid):
        assert len(address) <= 220
        for area in address.split(","):
            x, y, u, v = re.fullmatch(r"([A-Z]+)(\d+):([A-Z]+)(\d+)", area).groups()

            def index(n):
                result = 0
                for c in n:
                    result = result * 26 + ord(c) - 64
                return result

            for j in range(int(y), int(v) + 1):
                for i in range(index(x), index(u) + 1):
                    assert (i, j) not in visited
                    assert grid.pixels[j - 1][i - 1] == ink
                    visited[i, j] = ink
    assert len(visited) == 10000


def write_tiny(path, wrong=False):
    with ZipFile(path, "w") as z:
        z.writestr(
            "xl/styles.xml",
            """<styleSheet><fills>
        <fill><patternFill patternType="solid"><fgColor rgb="FF1100AA"/></patternFill></fill>
        <fill><patternFill patternType="solid"><fgColor rgb="FFFFDDEE"/></patternFill></fill>
        </fills><cellXfs><xf fillId="0"/><xf fillId="1"/></cellXfs></styleSheet>""",
        )
        z.writestr(
            "xl/worksheets/sheet1.xml",
            f"""<worksheet><sheetData>
        <row><c r="A1" s="0"/><c r="B1" s="1"/></row>
        <row><c r="A2" s="0"/><c r="B2" s="{0 if wrong else 1}"/></row>
        </sheetData></worksheet>""",
        )


def test_real_fill_io_with_fake_ranges(tmp_path):
    grid = cells.CellGrid((("#1100AA", "#FFDDEE"),) * 2)
    ranges = {}
    sheet = NS(Range=lambda addr: ranges.setdefault(addr, NS(Interior=NS())))
    assert cells.paint(sheet, grid, Mock(), Mock()) == 2
    assert set(ranges) == {"A1:A2", "B1:B2"}
    assert ranges["A1:A2"].Interior.Color == 0xAA0011
    assert ranges["B1:B2"].Interior.Pattern == 1
    path = tmp_path / "sample.xlsx"
    write_tiny(path)
    assert cells.verify_cells(path, grid, Mock()) == 4
    write_tiny(path, True)
    with pytest.raises(RuntimeError):
        cells.verify_cells(path, grid, Mock())
    with pytest.raises(InterruptedError):
        cells.paint(sheet, grid, Mock(side_effect=InterruptedError), Mock())


@pytest.mark.asyncio
async def test_original_command_always_beats_subject_and_each_request_generates(tmp_path, monkeypatch):
    cmd = "用 Excel 做 48×32 单元格像素画，平涂深蓝，不要装饰，主体靠右。"
    turn = turn_for(tmp_path, cmd)
    model = AsyncMock(return_value=recipe())
    monkeypatch.setattr(planner, "request_json", model)

    async def render(scene, title, output, **opts):
        assert not opts["visible"] and opts["preview"] and not opts["cancelled"]()
        assert output == tmp_path and isinstance(scene, cells.CellGrid)
        assert (scene.width, scene.height) == (48, 32)
        path = output / "fake.xlsx"
        path.write_bytes(b"synthetic")
        return dict(
            path=path,
            hwnd=0,
            mode="cells",
            cell_count=1536,
            shape_count=0,
            verified=True,
            rows=32,
            columns=48,
        )

    monkeypatch.setattr(excel, "render_scene", render)
    for _ in range(2):
        summary = await art.draw(turn, "圣诞树")
        assert "1536" in summary
    assert model.await_count == 2
    prompt, fields, jpeg = model.await_args.args
    assert fields["request"] == cmd and fields["subject_hint"] == "圣诞树"
    assert jpeg is None and "圣诞树" not in prompt and "精美" not in prompt
    assert turn.runtime.last_artifact["verified"]


@pytest.mark.asyncio
async def test_spoken_command_and_vector_take_precedence(tmp_path, monkeypatch):
    turn = turn_for(tmp_path, "")
    turn.transcript = "帮我用Excel的矢量图形画一棵圣诞树，只要轮廓。"
    model = AsyncMock(return_value={**recipe(), "mode": "cells"})
    monkeypatch.setattr(planner, "request_json", model)
    path = tmp_path / "scene.xlsx"
    path.write_bytes(b"mock")
    renderer = AsyncMock(return_value=dict(path=path, shape_count=3, verified=True, mode="vector"))
    monkeypatch.setattr(excel, "render_scene", renderer)
    await art.draw(turn, "圣诞树")
    assert model.await_args.args[1]["request"] == turn.transcript
    assert isinstance(renderer.await_args.args[0], excel.Scene)
    assert turn.runtime.last_artifact["mode"] == "vector"


@pytest.mark.asyncio
async def test_no_template_after_invalid_or_cancelled_request(tmp_path, monkeypatch):
    turn = turn_for(tmp_path, "请用 Excel 绘画")
    model = AsyncMock(return_value={"macro": "forbidden"})
    monkeypatch.setattr(planner, "request_json", model)
    with pytest.raises(ProtocolFailure):
        await art.draw(turn, "圣诞树")
    assert model.await_count == 2 and not list(tmp_path.iterdir())
    turn.runtime.art_test = False
    with pytest.raises(ProtocolFailure):
        await art.draw(turn, "画板")
    turn.check.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await art.draw(turn, "画板")
    assert model.await_count == 2
