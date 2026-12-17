"""Rasterize bounded vector primitives and write ordinary, individually editable Excel cells."""

import re
from collections import defaultdict
from dataclasses import dataclass
from itertools import groupby
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import cv2
import numpy as np

MAX_AXIS = 192
MAX_CELLS = 24576


def dimensions(cols, rows):
    if (
        type(cols) is not int
        or type(rows) is not int
        or not 2 <= min(cols, rows)
        or max(cols, rows) > MAX_AXIS
        or cols * rows > MAX_CELLS
    ):
        raise ValueError("网格大小超出范围，请使用每边 2 至 192 格、总计不超过 24576 格的画布")
    return cols, rows


@dataclass(frozen=True)
class CellGrid:
    pixels: tuple[tuple[str, ...], ...]

    def __post_init__(self):
        dimensions(self.width, self.height)
        colors = {ink for row in self.pixels for ink in row}
        if (
            any(len(row) != self.width for row in self.pixels)
            or not 2 <= len(colors) <= 128
            or any(not isinstance(c, str) or not re.fullmatch(r"#[0-9A-F]{6}", c) for c in colors)
        ):
            raise ValueError("像素画需要规则网格和 2 至 128 种有效颜色")

    @property
    def width(self):
        return len(self.pixels[0]) if self.pixels else 0

    @property
    def height(self):
        return len(self.pixels)

    @property
    def area(self):
        return f"A1:{column(self.width)}{self.height}"


def column(n):
    label = ""
    while n > 0:
        n, k = divmod(n - 1, 26)
        label = chr(65 + k) + label
    return label


def _flatten(points):
    yield points[0]
    previous = points[0]
    for segment in points[1:]:
        if len(segment) == 2:
            yield segment
        else:
            a, b = previous
            c, d, e, f, x, y = segment
            for i in range(1, 17):
                t = i / 16
                u = 1 - t
                yield (
                    u**3 * a + 3 * u * u * t * c + 3 * u * t * t * e + t**3 * x,
                    u**3 * b + 3 * u * u * t * d + 3 * u * t * t * f + t**3 * y,
                )
        previous = segment[-2:]


def rasterize(scene, cols, rows):
    """Paint the model's geometry in order, without screenshots or embedded images."""
    dimensions(cols, rows)
    sx, sy = cols / scene.width, rows / scene.height
    yy, xx = np.indices((rows, cols), dtype=float)
    xx += 0.5
    yy += 0.5
    pixels = np.zeros((rows, cols), dtype=np.uint8)
    palette = {}
    for item in scene.items:
        if item.alpha != 1 or item.bottom or bool(item.fill) == bool(item.stroke):
            raise ValueError("像素画只支持不透明的纯色图元")
        ink = (item.fill or item.stroke).upper()
        index = palette.setdefault(ink, len(palette))
        if index >= 128:
            raise ValueError("像素画配色超出限制")
        if item.kind in ("rect", "oval"):
            x, y, w, h = item.points[0]
            x, y, w, h = x * sx, y * sy, w * sx, h * sy
            if item.kind == "rect":
                inside = (x <= xx) & (xx < x + w) & (y <= yy) & (yy < y + h)
            else:
                inside = ((xx - x) * 2 / w - 1) ** 2 + ((yy - y) * 2 / h - 1) ** 2 <= 1.0
            pixels[inside] = index
        else:
            path = np.array([(x * sx - 0.5, y * sy - 0.5) for x, y in _flatten(item.points)])
            fixed = np.rint(path * 256).astype(np.int32)
            if item.fill:
                cv2.fillPoly(pixels, [fixed], index, shift=8)
            else:
                thickness = max(1, round(item.width * (sx + sy) / 2))
                cv2.polylines(pixels, [fixed], False, index, thickness, shift=8)
    inks = tuple(palette)
    return CellGrid(tuple(tuple(inks[n] for n in row) for row in pixels))


def _groups(grid):
    """Compress adjacent horizontal runs with identical coverage on successive rows."""
    groups = defaultdict(list)
    active = {}
    for y, row in enumerate((*grid.pixels, ()), 1):
        current = {}
        x = 1
        for ink, cells in groupby(row):
            end = x + sum(1 for _ in cells) - 1
            key = (ink, x, end)
            current[key] = active.pop(key, y)
            x = end + 1
        for (ink, start, end), first in active.items():
            groups[ink].append(f"{column(start)}{first}:{column(end)}{y - 1}")
        active = current
    for ink, regions in groups.items():
        batch = ""
        for region in regions:
            if len(batch) + 1 + len(region) > 220:
                yield ink, batch
                batch = ""
            batch = (batch + "," if batch else "") + region
        if batch:
            yield ink, batch


def paint(sheet, grid, check, report):
    """Only color and geometry are written. No values, formulas, merged cells or shapes."""
    batches = list(_groups(grid))
    for i, (ink, address) in enumerate(batches):
        check()
        if i % max(1, len(batches) // 8) == 0:
            report(f"正在为单元格上色 · {i + 1}/{len(batches)}")
        interior = sheet.Range(address).Interior
        expected = int.from_bytes(bytes.fromhex(ink[1:]), "little")
        interior.Pattern = 1
        interior.Color = expected
        if interior.Color != expected or interior.Pattern != 1:
            raise RuntimeError("Excel 未能回读预期的单元格颜色")
    return len({c for c, _ in batches})


def verify_cells(path, grid, check):
    """Compare every saved worksheet fill against the intended color matrix."""
    with ZipFile(path) as package:
        sheet = ET.fromstring(package.read("xl/worksheets/sheet1.xml"))
        styles = ET.fromstring(package.read("xl/styles.xml"))
    if sheet.find(".//{*}f") is not None or sheet.find("{*}drawing") is not None:
        raise RuntimeError("单元格画布出现意外公式或图片")
    fills = []
    for item in styles.findall("./{*}fills/{*}fill"):
        fg = item.find("./{*}patternFill[@patternType='solid']/{*}fgColor")
        rgb = fg.get("rgb", "") if fg is not None else ""
        fills.append("#" + rgb[-6:].upper() if rgb else None)
    lookup = [fills[int(x.get("fillId", "0"))] for x in styles.findall("./{*}cellXfs/{*}xf")]
    actual = {
        cell.get("r"): lookup[int(cell.get("s", "0"))]
        for cell in sheet.findall("./{*}sheetData/{*}row/{*}c")
    }
    for y, row in enumerate(grid.pixels, 1):
        check()
        for x, color in enumerate(row, 1):
            if actual.get(f"{column(x)}{y}") != color:
                raise RuntimeError("已保存的单元格颜色与画面不符")
    return grid.width * grid.height
