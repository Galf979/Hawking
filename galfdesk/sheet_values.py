"""Write ordinary values to an observed, already open sheet. Never activate, save or create."""

import asyncio
import math
import re
import threading
import time
import unicodedata
from dataclasses import dataclass

import pywintypes

from . import live_sheet as sheets
from . import presentation, window_ops
from .cell_art import column
from .contract import contains_key
from .runtime import ProtocolFailure

_CHANGED = "原表格窗口、工作簿或工作表已变化，请重新观察。"
_UNAVAILABLE = "尚未核实当前可写表格，请先定位到已打开的目标工作表。"
_GENERAL = {"general", "常规", "通用格式", "g/通用格式"}
_NUMBER = re.compile(r'(?:[$¥￥€£]|"[$¥￥€£]")?(?:#,##)?0(?:\.[0#]{1,14})?')
# Preserve text such as a postal code, a date-like identifier or a literal Boolean.
_COERCE = re.compile(r"\d|^(?:TRUE|FALSE|#.+)$", re.I)


class _Blocked(ValueError):
    """Fixed, local diagnostics only. Never expose a COM message or path."""


@dataclass(frozen=True, repr=False)
class _Binding:
    window: object
    sheet: sheets.SheetIdentity
    revision: int


@dataclass
class _Progress:
    attempted: int = 0
    verified: int = 0

    def failure(self):
        unsure = "最后一次写入状态不明。" if self.attempted > self.verified else ""
        return ProtocolFailure(
            f"本次已回读一致 {self.verified} 格，后续操作已停止。{unsure}请核对原表，未重发或保存。"
        )


def validate(args):
    """Only scalar, literal values and bounded numeric addresses reach COM."""
    if not isinstance(args, dict) or set(args) != {"row", "column", "values"}:
        raise ValueError("写入一行只需 row、column 和 values。")
    row, col, values = args["row"], args["column"], args["values"]
    if (
        type(row) is not int
        or type(col) is not int
        or not 1 <= row <= 1048576
        or not 1 <= col <= 16384
        or not isinstance(values, list)
        or not 1 <= len(values) <= 32
        or col + len(values) - 1 > 16384
    ):
        raise ValueError("行列从 1 开始，每次只能填同一行中连续的 1 至 32 格，不能越界。")
    for value in values:
        if type(value) is str:
            literal = unicodedata.normalize("NFKC", value).lstrip()
            if (
                not literal
                or len(value) > 500
                or not value.isprintable()
                or literal[0] in "=+-@'−"
                or contains_key(literal)
            ):
                raise ValueError("只允许单行普通文字，禁止公式、凭据和控制字符。")
        elif type(value) in (int, float):
            if (
                abs(value) >= 10**15
                or not math.isfinite(value)
                or (value and abs(value) < 2.2250738585072014e-308)
                or float(format(value, ".15g")) != value
            ):
                raise ValueError("数字超出表格可精确记录的范围。")
        else:
            raise ValueError("单元格值只能是文字或数字。")
    return row, col, tuple(values)


def _describe(win, revision):
    token = window_ops._identify(win)
    return _Binding(token, sheets._inspect(win), revision)


async def observe(turn):
    """Pin the COM identity before inference. No paths or cell values leave the local process."""
    turn.row_binding = None
    r = turn.runtime
    win = turn.target
    if (
        not win
        or not r.armed
        or r.screen.allowed is not None
        or win.get("exe", "").casefold() not in ("et.exe", "wps.exe", "excel.exe")
        or win.get("hwnd") != r.io.target
    ):
        return False
    original = dict(win)
    revision = turn.speech_revision
    foreground = r.io.foreground() if getattr(r, "system_pointer", False) is True else None
    try:
        binding = await asyncio.wait_for(asyncio.to_thread(_describe, original, revision), 0.85)
    except (ValueError, OSError, RuntimeError, AttributeError, pywintypes.error, pywintypes.com_error):
        return False
    turn.check()
    if turn.target != original or turn.speech_revision != revision or r.io.target != original["hwnd"]:
        return False
    turn.row_binding = binding
    turn.row_foreground = foreground
    return True


def _blank(app, cell, value):
    fmt = str(cell.NumberFormat).strip()
    if (
        cell.MergeCells not in (False, 0)
        or cell.HasFormula not in (False, 0)
        or cell.HasArray not in (False, 0)
        or cell.Value2 is not None
        or cell.EntireColumn.Hidden not in (False, 0)
        or cell.EntireRow.Hidden not in (False, 0)
        or cell.Interior.ColorIndex != -4142
        or cell.Interior.Pattern != -4142
        or app.WorksheetFunction.CountA(cell) != 0
    ):
        raise _Blocked("目标单元格不是可见普通空白格，未覆盖原有内容、公式或填色。")
    if fmt.casefold() not in _GENERAL and not (
        fmt == "@" if isinstance(value, str) else _NUMBER.fullmatch(fmt)
    ):
        raise _Blocked("目标单元格格式与待写入值不匹配，未更改原格式。")
    return fmt


def _matches(cell, expected):
    actual = cell.Value2
    if cell.HasFormula not in (False, 0):
        return False
    if isinstance(expected, str):
        return type(actual) is str and actual == expected
    return type(actual) in (int, float) and actual == expected


def _write(io, win, binding, row, col, values, progress, stopped):
    with sheets._session(win) as (app, identity):
        if identity != binding.sheet:
            raise _Blocked(_CHANGED)
        sheet = app.ActiveSheet

        def check():
            if stopped():
                raise InterruptedError
            current = io.window_info(identity.root)
            if (
                io.target != identity.root
                or not current
                or window_ops._identify(current) != binding.window
                or sheets._identity(app, current, identity.host) != identity
            ):
                raise _Blocked(_CHANGED)
            if not presentation.visibility(io, current):
                raise _Blocked("表格窗口被遮挡或已最小化，未切换至其他窗口。")
            if stopped():
                raise InterruptedError

        check()
        if row > int(sheet.Rows.Count) or col + len(values) - 1 > int(sheet.Columns.Count):
            raise _Blocked("超出当前工作表的有效范围。")
        cells = [sheet.Range(f"{column(col + i)}{row}") for i in range(len(values))]
        # Preflight the whole span first, then recheck immediately before each assignment.
        for cell, value in zip(cells, values, strict=True):
            _blank(app, cell, value)
        for cell, value in zip(cells, values, strict=True):
            check()
            fmt = _blank(app, cell, value)
            literal = value
            if isinstance(value, str) and fmt != "@" and _COERCE.search(value):
                literal = "'" + value
            if stopped():
                raise InterruptedError
            progress.attempted += 1
            cell.Value2 = literal
            if not _matches(cell, value):
                raise ValueError("写入后未能回读相同类型和值。")
            progress.verified += 1
        check()
        if not all(_matches(c, v) for c, v in zip(cells, values, strict=True)):
            raise ValueError("写入后原单元格已变化。")
        check()


def _check_pending(turn):
    if getattr(turn, "_row_started", False) or turn.uncertain or turn.pending_change:
        raise ProtocolFailure("已派发或正在核对上次操作，未重复写入。")


async def _ensure_present(turn, win, binding):
    """Raise the exact previously observed target once, never follow a foreground change."""
    r = turn.runtime
    if getattr(r, "system_pointer", False) is not True:
        return
    if await asyncio.to_thread(presentation.visibility, r.io, win):
        return
    previous = getattr(turn, "row_foreground", None)
    if not previous or getattr(turn, "_row_presented", False) or r.io.foreground() != previous:
        raise _Blocked("前台窗口已改变或原表仍被遮挡，未抢占新窗口。")
    if await asyncio.to_thread(_describe, win, binding.revision) != binding:
        raise _Blocked(_CHANGED)
    turn.dispatch_check()
    turn.identity(win)
    if r.io.foreground() != previous or turn.speech_revision != binding.revision:
        raise _Blocked(_CHANGED)
    turn._row_presented = True
    await turn.present_selected(win)
    turn.dispatch_check()
    turn.identity(win)
    if turn.target != win or r.io.target != win["hwnd"]:
        raise _Blocked(_CHANGED)


async def write_row(turn, args):
    """Operate on exactly one observed sheet. Never replay uncertain effects."""
    row, col, values = validate(args)
    r = turn.runtime
    win = dict(turn.target or {})
    binding = getattr(turn, "row_binding", None)
    if not r.armed or r.screen.allowed is not None:
        raise ProtocolFailure("当前范围未开启真实表格写入。")
    _check_pending(turn)
    if (
        not isinstance(binding, _Binding)
        or binding.revision != turn.speech_revision
        or (win.get("hwnd"), win.get("pid")) != (binding.sheet.root, binding.sheet.pid)
    ):
        raise ValueError(_UNAVAILABLE)
    turn.dispatch_check()
    turn.identity(win)
    address = sheets._address(col, row, len(values), 1)
    await turn.confirm(f"在当前工作表 {address} 填入 {len(values)} 项")
    await r.before_action(turn)
    turn.dispatch_check()
    turn.identity(win)
    await _ensure_present(turn, win, binding)
    turn.dispatch_check()
    _check_pending(turn)
    if binding != turn.row_binding or binding.revision != turn.speech_revision:
        raise ValueError(_CHANGED)
    progress = _Progress()
    abort = threading.Event()

    def stopped():
        return r.worker_stopped(turn, abort) or turn.speech_revision != binding.revision

    turn._row_started = True
    try:
        await asyncio.get_running_loop().run_in_executor(
            r.operator, _write, r.io, win, binding, row, col, values, progress, stopped
        )
    except asyncio.CancelledError:
        turn.uncertain.add("write_row")
        raise
    except Exception as exc:
        if progress.attempted:
            turn.uncertain.add("write_row")
            raise progress.failure() from None
        turn._row_started = False
        if isinstance(exc, (InterruptedError, _Blocked)):
            raise
        raise ValueError("无法核实可写的目标工作表，未写入。") from None
    finally:
        abort.set()
    turn.check()
    turn.row_revision = binding.revision
    turn.row_receipt = {
        "hwnd": binding.sheet.root,
        "pid": binding.sheet.pid,
        "row": row,
        "column": col,
        "count": progress.verified,
        "range": address,
    }
    turn.dispatched_at = turn.verified = time.perf_counter()
    turn.first_action = turn.first_action or turn.dispatched_at
    return f"已在当前工作表 {address} 写入并核对 {progress.verified} 个单元格，尚未保存。"
