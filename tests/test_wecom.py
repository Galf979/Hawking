"""No live app, contacts, messages, microphone, or cloud API in these tests."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from galfdesk import background, wecom
from galfdesk.fast import match_command
from galfdesk.runtime import ProtocolFailure
from galfdesk.window_vision import WindowVision


@pytest.mark.parametrize(
    "command",
    [
        "企业微信左侧通讯录",
        "在企业微信里点击左侧的通讯录",
        "点击企业微信左侧通讯录。",
        "点击企业微信左侧的通信录",
        "帮我打开企业微信的通讯录",
        "打开企微的通讯录",
        "在企业微信里点一下左岸的通讯录",
        "打开 WeCom 的通讯录",
        "切换到 WXWork 的通讯录",
    ],
)
def test_direct(command):
    intent = match_command(command)
    assert intent and (intent.operation, intent.argument) == ("wecom_tab", "通讯录")


@pytest.mark.parametrize(
    "command",
    [
        "不要打开企业微信的通讯录",
        "企业微信的通讯录怎么打开？",
        "打开个人微信的通讯录",
        "给企业微信通讯录发消息",
        "在企业微信打开通讯录然后选中某人",
        "打开企业微信的通讯录吗",
        "我刚刚点击企业微信通讯录",
        "删除企业微信通讯录",
        "切换到另外一个窗口",
        "打开企业微信",
        "打开微信的通讯录",
        "企业微信消息",
    ],
)
def test_no_implicit_send_or_wrong_app(command):
    assert wecom.request(command, current=True) is None


def test_needs_context():
    assert not wecom.request("点击通讯录")
    assert wecom.request("点击通讯录", current=True) == "通讯录"
    assert not wecom.request("通讯录", current=True)


def test_match_public_labels_only_with_unambiguous_rail(monkeypatch):
    # Synthetic patterns instead of relying on Chinese fonts on CI.
    rng = np.random.default_rng(41)
    shapes = {label: rng.choice([0, 255], (12, 24)).astype("uint8") for label in wecom.LABELS}
    monkeypatch.setattr(wecom, "_glyph", lambda t, s: shapes[t])
    im = np.full((720, 72, 3), 227, dtype=np.uint8)
    for idx, label in enumerate(("消息", "工作台", "文档", "通讯录", "待办")):
        tile = im[22 + idx * 70 : 34 + idx * 70, 25:49]
        tile[shapes[label] > 0] = (250, 115, 20) if idx == 1 else (90, 90, 90)
    items = wecom.detect(im, 1.25, (30, 200))
    assert wecom.locate(items, "通讯录")["y"] == 438
    assert wecom.locate(items, "工作台")["selected"]
    assert wecom.locate(items, "消息")["selected"] is False
    assert not wecom.detect(im[:120], 1.25, (0, 0))
    im[22:34, 25:49][shapes["消息"] > 0] = (250, 115, 20)
    assert not wecom.detect(im, 1.25, (0, 0))


def make_turn():
    runtime = NS(pointer=Mock(return_value=0), inject=AsyncMock(), io=NS(click_navigation=Mock()))
    return NS(
        identity=Mock(return_value=4),
        target={"hwnd": 4, "pid": 10},
        runtime=runtime,
        check=Mock(),
        hit=lambda xy: xy,
        event=Mock(),
        confirm=AsyncMock(),
        sent_tabs=set(),
        first_action=None,
    )


def scan(selected=False, *, x=38):
    items = [dict(name="通讯录", selected=selected, x=x, y=123)]
    return items, (2, 30, 70, 700), 1.25


@pytest.mark.asyncio
async def test_verify_no_repeat_on_selected(monkeypatch):
    turn = make_turn()
    monkeypatch.setattr(wecom, "read", AsyncMock(side_effect=[scan(), scan(), scan(True), scan(True)]))
    assert "已切换" in await wecom.choose(turn, "通讯录")
    assert "已在" in await wecom.choose(turn, "通讯录")
    turn.runtime.inject.assert_awaited_once()


@pytest.mark.asyncio
async def test_changed_geometry_rejected_before_delivery(monkeypatch):
    turn = make_turn()
    monkeypatch.setattr(wecom, "read", AsyncMock(side_effect=[scan(), scan(x=47)]))
    with pytest.raises(ValueError, match="位置"):
        await wecom.choose(turn, "通讯录")
    turn.runtime.inject.assert_not_awaited()


@pytest.mark.asyncio
async def test_uncertain_delivery_no_repeat(monkeypatch):
    turn = make_turn()
    monkeypatch.setattr(wecom, "read", AsyncMock(return_value=scan()))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    with pytest.raises(ProtocolFailure, match="未核实"):
        await wecom.choose(turn, "通讯录")
    with pytest.raises(ValueError, match="未重复"):
        await wecom.choose(turn, "通讯录")
    turn.runtime.inject.assert_awaited_once()


@pytest.mark.asyncio
async def test_interruption_before_dispatch(monkeypatch):
    turn = make_turn()
    monkeypatch.setattr(wecom, "read", AsyncMock(return_value=scan()))
    turn.check.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await wecom.choose(turn, "通讯录")
    turn.runtime.inject.assert_not_awaited()


@pytest.mark.asyncio
async def test_crop_rejects_moved_or_outside_without_desktop():
    vis = WindowVision(NS())
    vis.rect = (100, 200, 800, 600)
    vis._read = AsyncMock(return_value=np.zeros((100, 60, 3), np.uint8))
    vis._check = Mock(return_value=0)
    with pytest.raises(ProtocolFailure):
        await vis.crop((0, 210, 60, 100))
    vis._read.assert_not_awaited()
    assert (await vis.crop((100, 220, 60, 100))).shape == (100, 60, 3)
    vis._check.side_effect = [0, 1]
    with pytest.raises(ProtocolFailure):
        await vis.crop((100, 220, 60, 100))


@pytest.mark.parametrize(
    "action,word",
    [("scroll", "滚动"), ("drag", "拖动"), ("click", "点击"), ("right", "右键"), ("double", "双击")],
)
def test_unsupported_errors_match_operation(action, word):
    assert word in str(background.UnsupportedAction(action))
    assert "绘图区" not in str(background.UnsupportedAction(action))
