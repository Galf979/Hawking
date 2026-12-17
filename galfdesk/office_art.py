"""Create editable Excel vector and cell illustrations in a fresh, verified Excel instance."""

import asyncio
import math
import re
import threading
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from .cell_art import CellGrid, paint, verify_cells


def _rgb(color):
    digits = color.removeprefix("#") if isinstance(color, str) else ""
    if not re.fullmatch("[0-9a-fA-F]{6}", digits):
        raise ValueError("请提供六位十六进制颜色")
    return int.from_bytes(bytes.fromhex(digits), "little")


@dataclass(frozen=True)
class Primitive:
    kind: str
    points: tuple
    fill: str | None
    bottom: str | None
    stroke: str | None
    width: float
    alpha: float
    closed: bool


class Scene:
    """Top-left canvas in points. All primitives are retained in painter's order."""

    def __init__(self, width=1000, height=680):
        if not (64 <= width <= 4096 and 64 <= height <= 4096):
            raise ValueError("画板尺寸应在 64 到 4096 点之间")
        self.width = width
        self.height = height
        self.items = []

    def __len__(self):
        return len(self.items)

    def _add(self, kind, points, fill, bottom, stroke, width, alpha, closed):
        if len(self.items) >= 3000:
            raise ValueError("单幅图最多支持 3000 个独立图形")
        if not (0 <= alpha <= 1 and 0 < width <= 100):
            raise ValueError("不支持该透明度或笔画宽度")
        for color in (fill, bottom, stroke):
            if color is not None:
                _rgb(color)
        if not (fill or stroke) or (bottom and not fill):
            raise ValueError("图形缺少填充色或线条色")
        if kind in ("rect", "oval") and min(points[0][2:]) <= 0:
            raise ValueError("图形的宽和高必须大于零")
        if not all(math.isfinite(v) and abs(v) <= 32768 for p in points for v in p):
            raise ValueError("图形坐标无效")
        item = Primitive(kind, points, fill, bottom, stroke, width, alpha, closed)
        self.items.append(item)
        return item

    def rect(self, x, y, w, h, fill, *, bottom=None, alpha=1.0):
        return self._add("rect", ((x, y, w, h),), fill, bottom, None, 1, alpha, True)

    def oval(self, x, y, w, h, fill, *, bottom=None, alpha=1.0):
        return self._add("oval", ((x, y, w, h),), fill, bottom, None, 1, alpha, True)

    def circle(self, cx, cy, r, fill, *, bottom=None, alpha=1.0):
        return self.oval(cx - r, cy - r, r * 2, r * 2, fill, bottom=bottom, alpha=alpha)

    def poly(self, points, fill, *, bottom=None, alpha=1.0):
        first, *rest = points
        return self.path(first, rest, fill, bottom=bottom, alpha=alpha)

    def line(self, points, color, width=1.0, *, alpha=1.0):
        first, *rest = points
        return self.path(first, rest, stroke=color, width=width, closed=False, alpha=alpha)

    def path(
        self, start, segments, fill=None, *, stroke=None, width=1.0, bottom=None, alpha=1.0, closed=True
    ):
        """Segments are (x,y) or cubic Bézier (control1, control2, end) as six numbers."""
        points = (tuple(start), *(tuple(v) for v in segments))
        if len(start) != 2 or not 2 <= len(points) <= 2048 or any(len(v) not in (2, 6) for v in points):
            raise ValueError("路径必须含起点及直线或贝塞尔曲线")
        if closed and points[-1][-2:] != points[0]:
            points += (points[0],)
        return self._add("path", points, fill, bottom, stroke, width, alpha, closed)


class _Drawing:
    """Cache named COM member IDs per scene to avoid thousands of cross-process lookups."""

    def __init__(self, shapes, sx, sy):
        self.shapes = shapes._oleobj_
        self.sx = sx
        self.sy = sy
        self.ids = {}

    def _dispatch(self, obj, key, *args, mode=1, result=True):
        # IDispatch method=1, property-get=2, property-put=4.
        if key not in self.ids:
            self.ids[key] = obj.GetIDsOfNames(key.split(".")[1])
        return obj.Invoke(self.ids[key], 0, mode, result, *args)

    def _get(self, obj, key):
        return self._dispatch(obj, key, mode=2)

    def _set(self, obj, key, value):
        self._dispatch(obj, key, value, mode=4, result=False)

    def draw(self, item):
        sx, sy = self.sx, self.sy
        if item.kind == "path":
            x, y = item.points[0]
            builder = self._dispatch(self.shapes, "Shapes.BuildFreeform", 1, x * sx, y * sy)
            for segment in item.points[1:]:
                if len(segment) == 2:
                    self._dispatch(
                        builder,
                        "Freeform.AddNodes",
                        0,
                        0,
                        segment[0] * sx,
                        segment[1] * sy,
                        result=False,
                    )
                else:
                    self._dispatch(
                        builder,
                        "Freeform.AddNodes",
                        1,
                        1,
                        *(n * (sy if i % 2 else sx) for i, n in enumerate(segment)),
                        result=False,
                    )
            shape = self._dispatch(builder, "Freeform.ConvertToShape")
        else:
            x, y, w, h = item.points[0]
            shape = self._dispatch(
                self.shapes,
                "Shapes.AddShape",
                1 if item.kind == "rect" else 9,
                x * sx,
                y * sy,
                w * sx,
                h * sy,
            )
        line = self._get(shape, "Shape.Line")
        if item.stroke:
            self._set(line, "Line.Visible", -1)
            self._set(self._get(line, "Line.ForeColor"), "Color.RGB", _rgb(item.stroke))
            self._set(line, "Line.Weight", max(0.2, item.width * (sx + sy) / 2))
            if item.alpha != 1:
                self._set(line, "Line.Transparency", 1 - item.alpha)
        else:
            self._set(line, "Line.Visible", 0)
        fill = self._get(shape, "Shape.Fill")
        if item.fill:
            if item.bottom:
                self._dispatch(fill, "Fill.TwoColorGradient", 1, 1, result=False)
                self._set(self._get(fill, "Fill.BackColor"), "Color.RGB", _rgb(item.bottom))
            self._set(self._get(fill, "Fill.ForeColor"), "Color.RGB", _rgb(item.fill))
            if item.alpha != 1:
                self._set(fill, "Fill.Transparency", 1 - item.alpha)
        else:
            self._set(fill, "Fill.Visible", 0)


def _layout(book, canvas, subject):
    sheet = book.Worksheets(1)
    sheet.Name = re.sub(r"[\\/:?*\[\]]", "", subject).strip(" '")[:29] or "画板"
    # Use the same metrics for screen and printer in this new workbook only.
    normal = book.Styles("Normal")
    normal.Font.Name = "Arial"
    normal.Font.Size = 11
    cell_mode = isinstance(canvas, CellGrid)
    region = sheet.Range(canvas.area if cell_mode else "A1:P40")
    if cell_mode:
        region.ColumnWidth = max(0.9, min(14, 144 / canvas.width))
        region.RowHeight = float(region.Width) / canvas.width
    else:
        region.ColumnWidth = 10.5 if canvas.width >= canvas.height else 7.0
        region.RowHeight = region.Width * canvas.height / canvas.width / 40
    win = book.Windows(1)
    win.DisplayGridlines = False
    win.DisplayHeadings = False
    win.Zoom = max(
        20, min(115, int(91 * min(win.UsableWidth / region.Width, win.UsableHeight / region.Height)))
    )
    page = sheet.PageSetup
    page.PrintArea = canvas.area if cell_mode else "$A$1:$P$40"
    page.Orientation = 2 if canvas.width >= canvas.height else 1
    page.Zoom = False
    page.FitToPagesWide = 1
    page.FitToPagesTall = 1
    page.CenterHorizontally = True
    page.CenterVertically = True
    page.LeftMargin = page.RightMargin = page.TopMargin = page.BottomMargin = 0
    page.HeaderMargin = page.FooterMargin = 0
    with suppress(Exception):
        page.PaperSize = 9
    return sheet, float(region.Width) / canvas.width, float(region.Height) / canvas.height


def _render(scene, subject, folder, check, report, visible, preview):
    import pythoncom
    import win32process
    from win32com.client import DispatchEx

    start = time.perf_counter()
    folder = folder.resolve()
    owned = keep = False
    reserved = []
    book = excel = None
    check()
    pythoncom.CoInitialize()
    try:
        report("正在新建独立 Excel 画板")
        before = set(win32process.EnumProcesses())
        excel = DispatchEx("Excel.Application", clsctx=pythoncom.CLSCTX_LOCAL_SERVER)
        hwnd = int(excel.Hwnd)
        pid = win32process.GetWindowThreadProcessId(hwnd)[1]
        if not pid or pid in before or excel.Visible or excel.Workbooks.Count:
            raise RuntimeError("无法确认专用空白 Excel 实例，已停止")
        owned = True
        check()
        excel.DisplayAlerts = False
        excel.EnableEvents = False
        excel.ScreenUpdating = False
        book = excel.Workbooks.Add(-4167)  # xlWBATWorksheet
        sheet, sx, sy = _layout(book, scene, subject)
        check()
        shapes = sheet.Shapes
        is_cells = isinstance(scene, CellGrid)
        colors = 0
        if is_cells:
            colors = paint(sheet, scene, check, report)
            total = 0
        else:
            renderer = _Drawing(shapes, sx, sy)
            total = len(scene)
            for index, item in enumerate(scene.items):
                check()
                if index % max(1, total // 10) == 0:
                    report(f"绘制{subject} · {index}/{total}")
                renderer.draw(item)
        count = int(shapes.Count)
        if count != total:
            raise RuntimeError("Excel 图形数量未通过核对")
        check()
        if excel.Workbooks.Count != 1 or win32process.GetWindowThreadProcessId(excel.Hwnd)[1] != pid:
            raise RuntimeError("专用 Excel 实例已变化，未继续写入")
        report("正在保存并核对 Excel 内容")
        folder.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "", subject).strip(" .")[:32] or "画板"
        path = folder / f"{safe}-{uuid.uuid4().hex[:12]}.xlsx"
        # Exclusively reserve a previously unused path before SaveAs.
        path.touch(exist_ok=False)
        reserved.append((path, path.stat()))
        check()
        book.SaveAs(str(path), 51)
        check()
        result = {
            "path": str(path),
            "hwnd": int(excel.Hwnd),
            "shape_count": count,
            "mode": "cells" if is_cells else "vector",
            "cell_count": 0,
        }
        if is_cells:
            n = verify_cells(path, scene, check)
            result.update(rows=scene.height, columns=scene.width, color_count=colors, cell_count=n)
        else:
            with ZipFile(path) as package:
                drawing = ET.fromstring(package.read("xl/drawings/drawing1.xml"))
            if len(drawing.findall(".//{*}sp")) != count or drawing.find(".//{*}pic") is not None:
                raise RuntimeError("已保存的工作簿未通过矢量图形核验")
        result["verified"] = True
        if preview:
            check()
            pdf = path.with_suffix(".pdf")
            pdf.touch(exist_ok=False)
            reserved.append((pdf, pdf.stat()))
            check()
            sheet.ExportAsFixedFormat(0, str(pdf))
            result["pdf"] = str(pdf)
        check()
        if visible:
            excel.EnableEvents = True
            excel.DisplayAlerts = True
            excel.ScreenUpdating = True
            excel.Visible = True
            keep = True
            result["hwnd"] = int(excel.Hwnd)
        result["ms"] = round((time.perf_counter() - start) * 1000)
        return result
    finally:
        if owned and not keep:
            with suppress(Exception):
                if book is not None:
                    book.Close(False)
            with suppress(Exception):
                if (
                    not excel.Visible
                    and not excel.Workbooks.Count
                    and win32process.GetWindowThreadProcessId(excel.Hwnd)[1] == pid
                ):
                    excel.Quit()
                elif win32process.GetWindowThreadProcessId(excel.Hwnd)[1] == pid:
                    # A user may have opened another workbook in our instance while we drew.
                    excel.EnableEvents = True
                    excel.DisplayAlerts = True
                    excel.ScreenUpdating = True
        pythoncom.CoUninitialize()
        # Only clean up empty reservations created by this run, never existing workbooks.
        for path, original in reserved:
            with suppress(OSError):
                current = path.stat()
                if current.st_size == 0 and (current.st_ino, current.st_dev) == (
                    original.st_ino,
                    original.st_dev,
                ):
                    path.unlink()


async def render_scene(
    scene,
    subject,
    output_dir,
    *,
    cancelled=lambda: False,
    progress=lambda text: None,
    visible=True,
    preview=False,
):
    """Draw with Excel COM in a private single-apartment worker, not the Qt thread."""
    if not isinstance(scene, CellGrid) and (not isinstance(scene, Scene) or not scene.items):
        raise ValueError("请提供非空画板")
    if not isinstance(subject, str) or not subject.strip():
        raise ValueError("请提供画面主题")
    loop = asyncio.get_running_loop()
    stop = threading.Event()

    def check():
        if stop.is_set() or cancelled():
            raise InterruptedError("已取消 Excel 绘制")

    def report(message):
        loop.call_soon_threadsafe(progress, message)

    job = loop.run_in_executor(
        None, _render, scene, subject, Path(output_dir), check, report, visible, preview
    )
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        stop.set()
        with suppress(Exception):
            await asyncio.shield(job)
        raise
