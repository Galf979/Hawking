"""UIA tests using artificial elements and a private Qt window, no global input."""

import ctypes
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

if sys.platform != "win32":
    pytest.skip("UIA works on Windows", allow_module_level=True)

from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QLabel,
    QLineEdit,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from galfdesk import accessibility as a


class Fake:
    CachedIsPassword = False
    CachedIsOffscreen = False
    CachedIsEnabled = True
    CachedControlType = 50
    CachedBoundingRectangle = SimpleNamespace(left=-200, top=30, right=-10, bottom=90)

    @property
    def CachedName(self):
        pytest.fail("an input or protected element name must never be read")


@pytest.mark.parametrize("key", list(a._INPUTS))
def test_private_names_hidden(key):
    hint = a._hint(Fake(), {50: key}, (-125, 45, 200, 200))
    assert hint == {"role": key.lower(), "name": a._INPUTS[key], "x": -68, "y": 67}


@pytest.mark.parametrize(
    "attr,value", [("CachedIsPassword", True), ("CachedIsOffscreen", True), ("CachedIsEnabled", False)]
)
def test_ineligible_names_not_read(attr, value):
    el = Fake()
    setattr(el, attr, value)
    assert a._hint(el, {50: "Button"}, (-500, -500, 1000, 1000)) is None


def test_coordinates_and_label_safety():
    bounds = Fake.CachedBoundingRectangle
    assert a._center(bounds, (0, 0, 100, 100)) is None
    assert a._center(bounds, (-11, 80, 8, 200)) is None
    label = SimpleNamespace(
        CachedIsPassword=False,
        CachedIsOffscreen=False,
        CachedIsEnabled=True,
        CachedControlType=2,
        CachedBoundingRectangle=bounds,
        CachedName=" 验证  \n 按钮 ",
    )
    assert a._hint(label, {2: "Button"}, (-250, 0, 250, 100))["name"] == "验证 按钮"
    label.CachedName = "API_key: do-not-send"
    assert a._hint(label, {2: "Button"}, (-250, 0, 250, 100)) is None
    assert a.controls(0, (0, 0, 200, 200)) == []


def test_own_window_uia():
    from PySide6.QtCore import Qt

    app = QApplication.instance() or QApplication([])
    window = QWidget()
    window.setWindowFlag(Qt.WindowType.Tool, True)
    window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    window.setWindowOpacity(0.0)
    window.setWindowTitle("Galf Desk · 控件识别测试")
    window.resize(420, 440)
    normal = QLineEdit("dummy-edit")
    normal.setAccessibleName("dummy-label")
    secret = QLineEdit("dummy-value")
    secret.setAccessibleName("dummy-secret")
    secret.setEchoMode(QLineEdit.EchoMode.Password)
    confirm = QPushButton("测试按钮")
    clicks = []
    confirm.clicked.connect(lambda: clicks.append("ok"))
    check = QCheckBox("验证开关")
    tabs = QTabWidget()
    tabs.addTab(QWidget(), "第一页")
    tabs.addTab(QWidget(), "第二页")
    caption = QLabel("短标签")
    layout = QVBoxLayout(window)
    for item in (caption, normal, secret, confirm, check, tabs):
        layout.addWidget(item)
    window.show()
    app.processEvents()
    handle = int(window.winId())
    assert handle
    pool = ThreadPoolExecutor(max_workers=1)

    def query(fn, *args, **kwargs):
        before = time.perf_counter()
        job = pool.submit(fn, *args, **kwargs)
        while not job.done():
            app.processEvents()
            time.sleep(0.001)
            if time.perf_counter() - before > 8:
                pytest.fail("UIA timeout on own window")
        return job.result()

    try:
        hints = query(a.controls, handle, (-50000, -50000, 100000, 100000))
        assert any(c["role"] == "button" and c["name"] == "测试按钮" for c in hints)
        assert [h["name"] for h in hints if h["role"] == "edit"] == ["输入框"]
        assert "dummy" not in str(hints)
        by_name = {h["name"]: h for h in hints}
        assert by_name["短标签"]["role"] == "text"
        assert by_name["第二页"]["parent"] == "tab"

        def point(name):
            info = by_name[name]
            return info["x"], info["y"]

        x, y = point("输入框")
        identity = query(a.dispatch_at, handle, x, y)
        assert identity
        with pytest.raises(ValueError):
            query(a.dispatch_at, handle, x, y, expected=(-1,), text="stale")
        assert normal.text() == "dummy-edit"
        query(a.dispatch_at, handle, x, y, expected=identity, text="新的标题")
        app.processEvents()
        assert normal.text() == "新的标题"
        # A read-back alone is not permission to overwrite a user's intervening edit.
        with pytest.raises(ValueError):
            query(a.dispatch_at, handle, x, y, expected=identity, previous="已经过时", text="纠正后")
        assert normal.text() == "新的标题"
        query(a.dispatch_at, handle, x, y, expected=identity, previous="新的标题", text="纠正后")
        app.processEvents()
        assert normal.text() == "纠正后"
        assert query(a.password_at, handle, x, y)
        masked = query(a.password_regions, handle)
        assert len(masked) >= 2
        password_box = next(b for b in masked if b[1] > y)
        px, py = (password_box[0] + password_box[2]) // 2, (password_box[1] + password_box[3]) // 2
        assert query(a.password_at, handle, px, py)
        with pytest.raises(ValueError):
            query(a.dispatch_at, handle, px, py, text="forbidden")
        assert not query(a.password_at, handle, *point("测试按钮"))
        for name in ("测试按钮", "验证开关", "第二页"):
            query(a.dispatch_at, handle, *point(name))
            app.processEvents()
        assert clicks == ["ok"] and check.isChecked() and tabs.currentIndex() == 1
        for field in (normal, secret):
            field.setFocus()
            app.processEvents()
            if ctypes.windll.user32.GetForegroundWindow() != handle:
                continue
            assert query(a.password_focused) is (field is secret)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
        window.close()
        app.processEvents()


def fake_node(role, id=1):
    bounds = SimpleNamespace(left=13, top=20, right=75, bottom=70)
    return SimpleNamespace(
        CurrentIsOffscreen=False,
        CurrentIsEnabled=True,
        CurrentIsPassword=False,
        CachedBoundingRectangle=bounds,
        CurrentBoundingRectangle=bounds,
        CachedProcessId=10,
        CurrentProcessId=10,
        GetRuntimeId=lambda: (id,),
        role=role,
    )


@pytest.mark.parametrize(
    "role,pattern,method",
    [
        ("Button", "Invoke", "Invoke"),
        ("Hyperlink", "Invoke", "Invoke"),
        ("TreeItem", "SelectionItem", "Select"),
        ("CheckBox", "Toggle", "Toggle"),
        ("MenuItem", "ExpandCollapse", "Expand"),
    ],
)
def test_click_child_routes_to_parent_exactly_once(monkeypatch, role, pattern, method):
    base = fake_node("Window")
    target = fake_node(role)
    label = fake_node("Text")
    monkeypatch.setattr(a, "_path_at", lambda *_: ((base, "Window"), (target, role), (label, "Text")))
    api = SimpleNamespace(
        RawViewWalker=SimpleNamespace(GetParentElement=lambda _: base),
        CompareElements=lambda one, two: one is two,
    )
    lib = SimpleNamespace(ExpandCollapseState_LeafNode=3, ExpandCollapseState_Expanded=1)
    calls = []
    obj = SimpleNamespace(CurrentExpandCollapseState=0)
    setattr(obj, method, lambda: calls.append(method))
    monkeypatch.setattr(
        a, "_pattern", lambda node, _, key: obj if node is target and key == pattern else None
    )
    a._dispatch(api, lib, 1, 31, 29, None, None, lambda: calls.append("checked"))
    assert calls == ["checked", method]
    target.CurrentIsPassword = True
    with pytest.raises(ValueError):
        a._dispatch(api, lib, 1, 31, 29, None, None, None)
    assert calls == ["checked", method]


def test_ambiguous_invocation_is_never_retried(monkeypatch):
    root = fake_node("Button")
    monkeypatch.setattr(a, "_path_at", lambda *_: ((root, "Button"),))
    api = SimpleNamespace(RawViewWalker=None, CompareElements=lambda *_: True)
    delivered = []

    def timeout():
        delivered.append(1)
        raise TimeoutError()

    monkeypatch.setattr(a, "_pattern", lambda *_: SimpleNamespace(Invoke=timeout))
    with pytest.raises(InterruptedError):
        a._dispatch(api, None, 1, 33, 40, None, None, None)
    assert delivered == [1]

    def cancel():
        raise InterruptedError()

    with pytest.raises(InterruptedError):
        a._dispatch(api, None, 1, 33, 40, None, None, cancel)
    assert delivered == [1]


def test_no_target_differs_from_denied_or_failed(monkeypatch):
    assert a.password_at(0, 0, 0)
    with pytest.raises(ValueError):
        a.password_regions(0)
    root = fake_node("Canvas")
    monkeypatch.setattr(a, "_path_at", lambda *_: ((root, "Canvas"),))
    with pytest.raises(a.NoTarget):
        a._dispatch(None, None, 1, 31, 29, None, None, None)
    with pytest.raises(ValueError) as failure:
        a._dispatch(None, None, 1, 31, 29, (1,), "example", None)
    assert not isinstance(failure.value, a.NoTarget)


@pytest.mark.parametrize("invalid", ["readonly", "moved", "cross_process", "new_identity"])
def test_reject_editor_changes_before_writing(monkeypatch, invalid):
    node = fake_node("Edit")
    written = []
    if invalid == "moved":
        node.CurrentBoundingRectangle = SimpleNamespace(left=300, top=10, right=350, bottom=50)
    if invalid == "cross_process":
        node.CurrentProcessId += 5
    pattern = SimpleNamespace(CurrentIsReadOnly=invalid == "readonly", SetValue=written.append)
    api = SimpleNamespace(RawViewWalker=None, CompareElements=lambda *_: True)
    monkeypatch.setattr(a, "_path_at", lambda *_: ((node, "Edit"),))
    monkeypatch.setattr(a, "_pattern", lambda *_: pattern)
    with pytest.raises(ValueError):
        a._dispatch(api, None, 1, 33, 29, (2,) if invalid == "new_identity" else (1,), "new", None)
    assert not written
