"""A real Qt document window. All content is ephemeral; all events are local."""

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QInputMethodEvent, QKeyEvent, QMouseEvent, QWheelEvent
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .contract import INITIAL, LABELS, MODULES


def label(text, style="normal", wrapped=False):
    w = QLabel(text)
    w.setTextFormat(Qt.TextFormat.PlainText)
    w.setObjectName(style)
    w.setWordWrap(wrapped)
    return w


def button(text, handler=None, style="secondary"):
    b = QPushButton(text)
    b.setObjectName(style)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    if handler:
        b.clicked.connect(handler)
    return b


def stack(layout, *widgets):
    for w in widgets:
        if isinstance(w, (QVBoxLayout, QHBoxLayout)):
            layout.addLayout(w)
        elif isinstance(w, int):
            layout.addStretch(w)
        else:
            layout.addWidget(w)
    return layout


def row(*widgets, gap=10):
    line = QHBoxLayout()
    line.setSpacing(gap)
    return stack(line, *widgets)


class Sandbox(QFrame):
    def __init__(self):
        super().__init__()
        self.setObjectName("sandbox")
        self.show_click = None
        self.dispatching = False
        self.composing = False
        self.setMinimumWidth(475)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 22, 24, 22)
        outer.setSpacing(15)
        self.heading = label("我的文档", "h2")
        self.back = button("返回列表", self.library, "link")
        outer.addLayout(row(self.heading, 1, self.back))
        self.search = QLineEdit()
        self.search.setPlaceholderText("输入文档名称")
        self.search.setMaxLength(60)
        self.search.returnPressed.connect(self.find)
        self.find_button = button("搜索", self.find, "primary")
        outer.addLayout(row(self.search, self.find_button))
        self.pages = QStackedWidget()
        outer.addWidget(self.pages, 1)
        library = QWidget()
        books = QVBoxLayout(library)
        books.setContentsMargins(0, 5, 0, 0)
        books.setSpacing(12)
        self.summary = label("", "meta")
        self.paper = button("论文计划        /        5 个模块", self.open_paper, "paper")
        self.paper.setMinimumHeight(64)
        self.placeholder = QFrame()
        self.placeholder.setObjectName("hintBox")
        intro = QVBoxLayout(self.placeholder)
        intro.setAlignment(Qt.AlignmentFlag.AlignCenter)
        intro.setSpacing(12)
        self.mark = label("Aa", "glyph")
        self.message = label("", "h3")
        self.explain = label("", "meta")
        for item in (self.mark, self.message, self.explain):
            item.setAlignment(Qt.AlignmentFlag.AlignCenter)
            intro.addWidget(item)
        stack(books, self.summary, self.paper)
        books.addWidget(self.placeholder, 1)
        self.pages.addWidget(library)

        document = QWidget()
        doc = QVBoxLayout(document)
        doc.setSpacing(8)
        doc.setContentsMargins(0, 0, 0, 0)
        self.listing = QScrollArea()
        self.listing.setWidgetResizable(True)
        self.listing.setFrameShape(QFrame.Shape.NoFrame)
        self.listing.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.listing.setMinimumHeight(168)
        group = QWidget()
        self.listing.setWidget(group)
        sections = QVBoxLayout(group)
        sections.setSpacing(6)
        sections.setContentsMargins(0, 0, 5, 0)
        self.buttons = []
        for i in range(len(MODULES)):
            w = button("", lambda checked=False, n=i: self.select(n), "module")
            w.setCheckable(True)
            w.setMinimumHeight(42)
            sections.addWidget(w)
            self.buttons.append(w)
        sections.addStretch()
        doc.addWidget(self.listing, 1)
        self.edit_info = label("", "meta")
        self.title = QLineEdit()
        self.title.setMaxLength(60)
        self.title.setPlaceholderText("请先选中模块")
        self.title.returnPressed.connect(self.save)
        self.title.textEdited.connect(self.remember_draft)
        self.title.textChanged.connect(self.update_editor)
        self.save_button = button("保存", self.save, "primary")
        stack(doc, self.edit_info, row(self.title, self.save_button))
        self.pages.addWidget(document)
        self.targets = {
            "search": self.search,
            "find": self.find_button,
            "paper": self.paper,
            "title": self.title,
            "save": self.save_button,
            "back": self.back,
            **dict(zip(MODULES, self.buttons, strict=True)),
        }
        self.reset()

    def reset(self):
        self.user_drafts = {}
        self.preview = None
        self.composing = False
        self.titles = dict(zip(MODULES, INITIAL, strict=True))
        self.search.clear()
        self.writes = 0
        self.library()

    def library(self):
        self.preview = None
        self.selected = None
        self.page = "library"
        self.pages.setCurrentIndex(0)
        self.heading.setText("我的文档")
        self.back.hide()
        self.paper.hide()
        self.summary.setText("文档库   /   本地样本")
        self.mark.setText("Aa")
        self.message.setText("查找测试文档")
        self.explain.setText("搜索「论文计划」后可打开并编辑模块")
        self.title.clear()
        self.listing.verticalScrollBar().setValue(0)
        self.update_editor()

    def find(self):
        self.library()
        self.page = "results"
        found = self.search.text().strip() in "论文计划"
        self.paper.setVisible(found)
        self.summary.setText("搜索结果   /   " + ("1 份文档" if found else "无匹配"))
        self.mark.setText("01" if found else "Aa")
        self.message.setText("选择文档进入编辑" if found else "没有找到该文档")
        self.explain.setText("当前仅修改测试副本" if found else "请尝试搜索「论文计划」")

    def open_paper(self):
        self.preview = None
        self.pages.setCurrentIndex(1)
        self.back.show()
        self.page = "document"
        self.heading.setText("论文计划")
        self.selected = None
        self.title.clear()
        self.update_editor()

    def select(self, i):
        self.selected = MODULES[i]
        self.preview = None
        self.title.setText(self.user_drafts.get(self.selected, self.titles[self.selected]))
        self.update_editor()

    def remember_draft(self, text):
        if self.dispatching or not self.selected:
            return
        self.preview = None
        if text == self.titles[self.selected]:
            self.user_drafts.pop(self.selected, None)
        else:
            self.user_drafts[self.selected] = text

    def discard(self):
        # Undo only a still-visible model preview. Never replace a human edit on cancel.
        if self.preview is None:
            return
        key, text, cursor = self.preview
        self.preview = None
        if key != self.selected or text != self.title.text():
            return
        self.title.setText(self.user_drafts.get(key, self.titles[key]))
        self.title.setCursorPosition(cursor)
        self.update_editor()

    def save(self):
        if (
            self.selected
            and self.title.text().strip()
            and self.title.text() != self.titles[self.selected]
        ):
            self.titles[self.selected] = self.title.text()
            self.preview = None
            self.user_drafts.pop(self.selected, None)
            self.writes += 1
            self.update_editor()
            self.edit_info.setText(LABELS[MODULES.index(self.selected)] + "   /   已保存到测试副本")

    def update_editor(self):
        self.title.setEnabled(bool(self.selected))
        changed = bool(self.selected and self.titles[self.selected] != self.title.text())
        self.save_button.setEnabled(bool(changed and self.title.text().strip()))
        for i, key in enumerate(MODULES):
            w = self.buttons[i]
            w.setChecked(key == self.selected)
            brief = w.fontMetrics().elidedText(
                self.titles[key], Qt.TextElideMode.ElideRight, max(210, self.width() - 205)
            )
            w.setText(f"{LABELS[i]}       {brief.replace('&', '&&')}")
        self.edit_info.setText(
            "选择一个模块以查看标题"
            if not self.selected
            else LABELS[MODULES.index(self.selected)]
            + ("   /   未保存的草稿" if changed else "   /   已选中")
        )

    def observed(self):
        """UI read-back used by the planner; centers use normalized sandbox coordinates."""
        return {
            "page": self.page,
            "query": self.search.text(),
            "selected": self.selected,
            "titles": self.titles.copy() if self.page == "document" else {},
            "draft": self.title.text(),
            "manual_draft": self.selected in self.user_drafts and self.preview is None,
            "writes": self.writes,
            "controls": {
                name: [round(p.x() * 1000 / self.width()), round(p.y() * 1000 / self.height())]
                for name, p in self.centers().items()
            },
            "scroll": self.listing.verticalScrollBar().value(),
        }

    def centers(self):
        result = {}
        for name, widget in self.targets.items():
            if widget.isVisibleTo(self) and widget.isEnabled():
                p = widget.mapTo(self, widget.rect().center())
                if self.rect().contains(p) and self.childAt(p) == widget:
                    result[name] = p
        return result

    def resolve(self, name, args):
        centers = self.centers()
        target = args.get("target")
        if name == "click_at":
            p = QPoint(
                round((self.width() - 1) * args["x"] / 1000),
                round((self.height() - 1) * args["y"] / 1000),
            )
            hit = self.childAt(p)
            target = next((k for k in centers if self.targets[k] == hit), None)
        else:
            p = centers.get(target)
        if target not in centers:
            raise ValueError("目标不可见、不可用或坐标未命中，请重新观察")
        return target, self.targets[target], p

    def is_save(self, name, args):
        if name in ("click", "click_at"):
            return self.resolve(name, args)[0] == "save"
        return name == "press" and args["target"] == "title" and args["key"] == "enter"

    def _click(self, widget, pos):
        if self.childAt(pos) != widget:
            raise ValueError("控件位置已变化")
        if self.show_click:
            self.show_click(pos)
        local = QPointF(widget.mapFrom(self, pos))
        global_pos = QPointF(self.mapToGlobal(pos))
        # Events are addressed directly. Keep real keyboard focus with the operator.
        left = Qt.MouseButton.LeftButton
        for kind, buttons in (
            (QEvent.Type.MouseButtonPress, left),
            (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton),
        ):
            QApplication.sendEvent(
                widget,
                QMouseEvent(kind, local, global_pos, left, buttons, Qt.KeyboardModifier.NoModifier),
            )

    @staticmethod
    def _key(widget, key):
        code = {
            "ctrl+a": Qt.Key.Key_A,
            "backspace": Qt.Key.Key_Backspace,
            "enter": Qt.Key.Key_Return,
            "escape": Qt.Key.Key_Escape,
        }[key]
        mods = (
            Qt.KeyboardModifier.ControlModifier if key == "ctrl+a" else Qt.KeyboardModifier.NoModifier
        )
        for event in [QEvent.Type.KeyPress, QEvent.Type.KeyRelease]:
            QApplication.sendEvent(widget, QKeyEvent(event, code, mods))

    def execute(self, name, args):
        """Synchronous and bounded. No native desktop dispatch, clipboard or process access."""
        if self.composing:
            raise ValueError("等待输入法完成编辑")
        self.dispatching = True
        cursor = self.preview[2] if self.preview else self.title.cursorPosition()
        before = self.title.text()
        try:
            return self._dispatch(name, args)
        finally:
            self.dispatching = False
            if (
                args.get("target") == "title"
                and self.selected
                and (name == "type_text" or (name == "press" and args.get("key") == "backspace"))
                and before != self.title.text()
            ):
                self.preview = (self.selected, self.title.text(), cursor)
                self.update_editor()

    def _dispatch(self, name, args):
        if self.window().isMinimized() or not self.isVisible():
            raise ValueError("测试窗口已隐藏")
        if name == "observe":
            return "已读取窗口"
        if name == "scroll":
            if self.page != "document":
                raise ValueError("请先打开文档")
            w = self.listing.viewport()
            p = w.rect().center()
            QApplication.sendEvent(
                w,
                QWheelEvent(
                    QPointF(p),
                    QPointF(w.mapToGlobal(p)),
                    QPoint(),
                    QPoint(0, -120 * args["steps"]),
                    Qt.MouseButton.NoButton,
                    Qt.KeyboardModifier.NoModifier,
                    Qt.ScrollPhase.NoScrollPhase,
                    False,
                ),
            )
            return "滚动模块列表"
        if name not in ("click", "click_at", "press", "type_text"):
            raise ValueError("不支持该操作")
        target, widget, p = self.resolve(name, args)
        self._click(widget, p)
        if name in ("click", "click_at"):
            if target in MODULES:
                return "选中" + LABELS[MODULES.index(target)]
            return {
                "search": "定位搜索框",
                "paper": "打开论文计划",
                "title": "定位标题框",
                "find": "搜索文档",
                "save": "保存标题",
                "back": "返回列表",
            }[target]
        if not isinstance(widget, QLineEdit):
            raise ValueError("只允许在输入框键入")
        if name == "press":
            if args["key"] == "escape":
                self.discard()
            else:
                self._key(widget, args["key"])
            return "按键 " + args["key"]
        self._key(widget, "ctrl+a")
        text = args["text"]
        ime = QInputMethodEvent()
        ime.setCommitString(text)
        QApplication.sendEvent(widget, ime)
        if widget.text() != text:
            raise ValueError("输入内容与回读不一致")
        return "填写标题草稿" if target == "title" else "填写搜索词"
