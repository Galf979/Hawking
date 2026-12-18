"""Local observations for an action that may complete after its dispatcher returned."""

import asyncio
from dataclasses import dataclass

from .runtime import ProtocolFailure
from .web_actions import identifier, page_shape


def opened_dialog(hwnd, pid):
    """Title of the modal dialog `hwnd` now waits on: its enabled popup in the same process."""
    try:
        import win32gui as gui
        import win32process

        if not gui.IsWindow(hwnd) or gui.IsWindowEnabled(hwnd):
            return None
        popup = gui.GetWindow(hwnd, 6)  # GW_ENABLEDPOPUP
        if (
            not popup
            or popup == hwnd
            or not gui.IsWindowVisible(popup)
            or win32process.GetWindowThreadProcessId(popup)[1] != pid
        ):
            return None
        return (gui.GetWindowText(popup) or "对话框")[:30]
    except Exception:  # noqa: BLE001 - a vanished window is simply no dialog
        return None


def closed_dialog(turn, hwnd, pid):
    """The step answered a dialog (OK, Save, Close) and it closed: what the turn returns to.

    Only a dialog this turn followed counts (VirtualTurn._follow_dialog remembers its owner).
    Returns feedback for the model, or None when `hwnd` was not such a dialog."""
    owner = getattr(turn, "dialog_owner", None)
    if not owner or owner == hwnd:
        return None
    try:
        import win32gui as gui
        import win32process

        if gui.IsWindow(hwnd) and gui.IsWindowVisible(hwnd):
            return None  # still open: not this case
        if (
            not gui.IsWindow(owner)
            or not gui.IsWindowVisible(owner)
            or win32process.GetWindowThreadProcessId(owner)[1] != pid
        ):
            return None
        if not gui.IsWindowEnabled(owner) and (title := opened_dialog(owner, pid)):
            # Save As answered with Save opened "replace the existing file?".
            return f"对话框已关闭，又弹出了对话框“{title}”，请按最新画面处理它"
        return f"对话框已关闭，回到“{(gui.GetWindowText(owner) or '原窗口')[:30]}”，请按最新画面继续"
    except Exception:  # noqa: BLE001 - a vanished window is simply no answer
        return None


def footprint(turn, name, args):
    node = turn.elements.get(args.get("id"))
    if name in ("click_control", "click_point"):
        if not node:
            from .desktop_screen import point

            xy = point(turn.runtime.screen.rect, args["x"], args["y"]) if "x" in args else None
            if xy:
                node = next(
                    (
                        n
                        for n in turn.elements.values()
                        if abs(n["x"] - xy[0]) < 5 and abs(n["y"] - xy[1]) < 5
                    ),
                    None,
                )
        if node:
            return turn.runtime.io.target, "click", identifier(node)
    return turn.runtime.io.target, name, repr(sorted(args.items()))


@dataclass
class Watch:
    hwnd: int
    pid: int
    title: str
    page: frozenset
    serial: int | None
    name: str
    web_control: bool
    before_image: bytes | None = None
    content_id: int | None = None
    selection: tuple | None = None
    document: int | None = None
    bindings: frozenset = frozenset()

    @classmethod
    async def begin(cls, turn, name, node):
        window = turn.runtime.screen.window
        win = turn.target
        serial = None
        before_image = None
        content_id = None
        page = page_shape(turn.elements)
        # A web navigation is verified using document controls and title. An ad
        # animating in the corner is not evidence of a successful link click.
        web_control = bool(node and node.get("in_document") and node["role"] in {"hyperlink", "button"})
        system_mode = getattr(turn.runtime, "system_pointer", False) is True
        if not web_control and (
            system_mode or not (name == "write_text" and node and node.get("in_document"))
        ):
            try:
                frame = await asyncio.wait_for(window.get(), 0.6 if name == "scroll" else 0.35)
                serial = frame.serial
                if isinstance(getattr(frame, "jpeg", None), bytes):
                    content_id = hash(frame.jpeg)
                if name == "scroll":
                    before_image = getattr(frame, "jpeg", None)
            except (TimeoutError, ValueError, OSError, RuntimeError, ProtocolFailure, AttributeError):
                pass
        turn.check()
        watch = cls(
            win["hwnd"],
            win["pid"],
            win["title"],
            page,
            serial,
            name,
            web_control,
            before_image,
            content_id,
        )
        if name in ("click_point", "click_control"):
            if node and node.get("runtime_id") and node.get("selected") is not True:
                watch.selection = (tuple(node["runtime_id"]), node.get("role"), node.get("name"))
            watch.document = cls._document(turn.elements)
            watch.bindings = frozenset(
                (w["hwnd"], w["pid"])
                for w in (getattr(turn, "windows", {}) or {}).values()
                if isinstance(w, dict) and w.get("pid") and w.get("hwnd")
            )
        return watch

    @staticmethod
    def _document(items):
        doc = {e.get("expected_document") for e in items.values() if e.get("expected_document")}
        return hash(doc.pop()) if len(doc) == 1 else None

    def opened_window(self, turn):
        """A fresh same-process visible foreground window is a lead, not task completion."""
        if not self.bindings or (self.hwnd, self.pid) not in self.bindings:
            return None
        r = turn.runtime
        if r.io.target != self.hwnd or (turn.target or {}).get("pid") != self.pid:
            return None
        new = [
            (i, w)
            for i, w in turn.windows.items()
            if w.get("pid") == self.pid
            and w.get("exe") == turn.target.get("exe")
            and (w.get("hwnd"), self.pid) not in self.bindings
        ]
        if len(new) != 1:
            return None
        i, w = new[0]
        if r.io.foreground() == w["hwnd"] and turn.allowed(w["hwnd"]) == w:
            return i
        return None

    def changed(self, win, items):
        if not win or (win["hwnd"], win["pid"]) != (self.hwnd, self.pid):
            return False
        if self.name in ("write_text", "scroll"):
            return False
        if self.selection and any(
            item.get("selected") is True
            and (tuple(item.get("runtime_id") or ()), item.get("role"), item.get("name"))
            == self.selection
            for item in items.values()
        ):
            return True
        if self.document is not None and (current := self._document(items)) is not None:
            if self.document != current:
                return True
        if (
            win["title"]
            and self.title != win["title"]
            and win["title"] not in ("Google Chrome", "Microsoft Edge")
        ):
            return True
        shape = page_shape(items)
        # Expanding the observation from 48 to 128 controls is not a page change.
        return bool(self.page and shape and self.page - shape and shape - self.page)

    async def poll(self, turn):
        r = turn.runtime
        if self.name == "scroll":
            from .scroll_evidence import verify

            before, self.before_image = self.before_image, None
            return await verify(turn, self, before)
        if self.name == "write_text" and getattr(r.io, "last_value_verified", False) is True:
            return "已回读目标输入框，内容一致"
        for i, delay in enumerate((0.040, 0.100, 0.210, 0.360)):
            await asyncio.sleep(delay)
            turn.check()
            win = turn.allowed(self.hwnd)
            if not win and (dialog := opened_dialog(self.hwnd, self.pid)):
                # The step opened a modal dialog of the same app (a warning, a confirmation):
                # that is its visible result, and the next look follows the dialog.
                return f"弹出了对话框“{dialog}”，请按最新画面处理它"
            if not win and (closed := closed_dialog(turn, self.hwnd, self.pid)):
                # Clicking OK in Excel's circular-reference warning, or Save in Save As, closes
                # the bound dialog. That ended the whole task as a "changed window".
                return closed
            if not win or win["pid"] != self.pid or r.io.target != self.hwnd:
                raise ProtocolFailure("验证过程中目标窗口已变化，未向其他程序补发操作")
            if self.changed(win, {}):
                return "页面标题已变化"
            if i == 1:
                turn.event("progress", "正在等待应用响应，核对页面变化")
            try:
                if self.web_control and i in (1, 3):
                    items = await asyncio.wait_for(r.ui_query_from_window(self.hwnd), 1.0)
                    turn.check()
                    if self.changed(win, dict(enumerate(items))):
                        return "网页控件已变化"
                elif self.serial is not None:
                    after = await asyncio.wait_for(r.screen.window.get(0), 0.4)
                    if after.serial != self.serial and (
                        self.content_id is None or hash(after.jpeg) != self.content_id
                    ):
                        # Do not use a redraw to certify a failed read-back.
                        if self.name == "write_text" and getattr(r.io, "_semantic", None):
                            continue
                        return "目标窗口画面已变化"
            except (TimeoutError, ValueError, OSError, RuntimeError, ProtocolFailure, AttributeError):
                continue
        turn.check()
        return ""
