"""Synthetic presentation objects only. No live COM, UI or network."""

from contextlib import contextmanager
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk import page_binding
from galfdesk import page_pen as pen
from galfdesk.runtime import ProtocolFailure

pytestmark = pytest.mark.asyncio
A = ((100, 100), (140, 170))
B = ((220, 130), (320, 290))
C = ((500, 300), (600, 400))


class Shape:
    def __init__(self, objects, sid, xy=(0, 0, 1, 1)):
        self.objects = objects
        self.Id = sid
        self.Name = "fixture"
        self.Fill = NS(Visible=0)
        self.Line = NS(Visible=-1, Weight=1, ForeColor=NS(RGB=0))
        x, y, a, b = xy
        self.Left, self.Top = min(x, a), min(y, b)
        self.Width, self.Height = abs(x - a), abs(y - b)
        self.HasTextFrame = False

    def Delete(self):
        self.objects.events.append(("delete", self.Id))
        if self.objects.deletion == "denied":
            raise OSError("provider refused")
        if self.objects.deletion != "ignored":
            self.objects.items.remove(self)
        if self.objects.after_delete:
            self.objects.after_delete()


class Shapes:
    def __init__(self):
        self.items = [Shape(self, 1)]
        self.events = []
        self.deletion = None
        self.after_delete = None
        self.broken = None
        self.counter = 10

    @property
    def Count(self):
        return len(self.items)

    def Item(self, index):
        return self.items[index - 1]

    def AddLine(self, *xy):
        self.counter += 1
        self.events.append(("add", self.counter))
        if self.broken == "raise":
            raise OSError("unknown delivery")
        shape = Shape(self, self.counter, xy)
        self.items.append(shape)
        if self.broken == "geometry":
            shape.Left += 120
        return shape


@pytest.fixture
def page(monkeypatch):
    shapes = Shapes()
    slide = NS(Shapes=shapes)
    identity = NS(
        root=900,
        pid=87,
        created=1,
        document=b"first",
        slide_id=17,
        width=800.0,
        height=500.0,
        count=1,
        blank=False,
    )
    turn = NS(
        target={"hwnd": 900, "pid": 87},
        page_identity=identity,
        check=Mock(),
        identity=Mock(),
        confirm=AsyncMock(),
        runtime=NS(screen=NS(allowed=None), worker_stopped=lambda *_: False),
        speech_additions=(),
        text="画两条线",
        original_request="",
        model_objective="",
        transcript="",
    )

    @contextmanager
    def active(_):
        yield NS(), NS(), slide, turn.page_identity

    monkeypatch.setattr(page_binding, "active_page", active)
    monkeypatch.setattr(page_binding, "check_page", lambda *_: None)
    monkeypatch.setattr(pen, "_OWNED_BATCHES", {})
    monkeypatch.setattr(pen, "_UNCERTAIN", set())
    monkeypatch.setattr(pen, "time", NS(sleep=lambda _: None))
    return turn, shapes


@pytest.mark.parametrize(
    "utterance",
    [
        "在空白处加一条线",
        "刚才",
        "画板",
        "不要删除任何东西",
        "不要删除，清空整页",
        "清空整页吗？",
        "清空画布左半边",
        "把这页的房子删除",
        "只擦上一笔",
        "我刚才说，清空画板",
    ],
)
async def test_invalid_scope_never_erases_anything(page, utterance):
    t, shapes = page
    t.text = utterance
    t.model_objective = "清空整页"
    with pytest.raises(ValueError):
        await pen.add(t, (), replace_mode="page")
    assert not shapes.events and not t.ink_batches and not t.ink_count


async def test_earlier_clear_cannot_override_later_original_words(page):
    t, shapes = page
    t.text = "清空整页"
    t.speech_additions = ("等一等，只改一笔",)
    with pytest.raises(ValueError):
        await pen.add(t, (), replace_mode="page")
    with pytest.raises(ValueError):
        await pen.add(t, ())
    assert not shapes.events


async def test_change_counts_distinguish_batch_edits_and_confirmed_erasures(page):
    t, shapes = page
    await pen.add(t, (A, B))
    t.text = "重新画上一批"
    await pen.add(t, (C,), replace_mode="last")
    assert shapes.events == [("add", 11), ("add", 12), ("add", 13), ("delete", 12), ("delete", 11)]
    assert (t.ink_added, t.ink_erased, t.ink_batches, t.ink_count) == (3, 2, 2, 3)
    t.text = "擦除助手全部笔迹"
    await pen.add(t, (), replace_mode="all")
    assert [item.Id for item in shapes.items] == [1]
    t.text = "清空整页"
    await pen.add(t, (), replace_mode="page")
    assert (t.ink_added, t.ink_erased, t.ink_batches, t.ink_count) == (3, 4, 4, 5)
    with pytest.raises(ValueError):
        await pen.add(t, (), replace_mode="page")
    assert t.ink_batches == 4 and t.ink_count == 5


@pytest.mark.parametrize("case", ["document", "process", "same_id", "position", "user_text", "absent"])
async def test_unverifiable_identity_refuses_replacement_before_drawing(page, case):
    t, shapes = page
    await pen.add(t, (A,))
    old = shapes.items[-1]
    if case == "document":
        t.page_identity.document = b"second"
    elif case == "process":
        t.page_identity.created += 1
    elif case == "same_id":
        shapes.items[-1] = Shape(shapes, old.Id)
    elif case == "position":
        old.Left += 40
    elif case == "user_text":
        old.HasTextFrame = True
        old.TextFrame = NS(HasText=-1)
    elif case == "absent":
        shapes.items.pop()
    t.text = "重画上一批"
    with pytest.raises(ValueError):
        await pen.add(t, (B,), replace_mode="last")
    assert shapes.events == [("add", 11)]


@pytest.mark.parametrize("broken", ["geometry", "raise"])
async def test_failed_replacement_keeps_original_and_blocks_automatic_replay(page, broken):
    t, shapes = page
    await pen.add(t, (A,))
    t.text = "重画上一批"
    shapes.broken = broken
    with pytest.raises(ProtocolFailure):
        await pen.add(t, (B,), replace_mode="last")
    assert [event for event in shapes.events if event[0] == "delete"] == []
    assert t.ink_added == (2 if broken == "geometry" else 1)
    with pytest.raises(ValueError):
        await pen.add(t, (B,), replace_mode="last")
    assert shapes.events == [("add", 11), ("add", 12)]


@pytest.mark.parametrize("failure", ["ignored", "denied"])
async def test_failed_delete_is_not_counted_or_reported_as_success(page, failure):
    t, shapes = page
    await pen.add(t, (A,))
    t.text = "撤销上一批"
    shapes.deletion = failure
    with pytest.raises(ProtocolFailure):
        await pen.add(t, (), replace_mode="last")
    assert t.ink_erased == 0 and t.ink_batches == 1 and shapes.Count == 2
    assert len(pen._OWNED_BATCHES[pen._owned_key(t.page_identity)]) == 1


async def test_abort_during_full_clear_stops_before_next_object(page):
    t, shapes = page
    await pen.add(t, (A, B))
    t.text = "请删除当前幻灯片上所有图形"
    shapes.after_delete = lambda: setattr(t.runtime, "worker_stopped", lambda *_: True)
    with pytest.raises(ProtocolFailure):
        await pen.add(t, (), replace_mode="page")
    assert shapes.Count == 2 and t.ink_erased == 1 and t.ink_batches == 2
    assert [e for e in shapes.events if e[0] == "delete"] == [("delete", 12)]
