"""Synthetic Realtime error frames only. No audio device, credentials or network."""

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from galfdesk.runtime import ProtocolFailure, describe
from galfdesk.seed import QuotaExceeded, Seed, Transient, Wire

PRIVATE = "do-not-log-customer-data"


async def receive(**fields):
    socket = SimpleNamespace(recv=AsyncMock(return_value=json.dumps({"type": "error", **fields})))
    await Wire(socket).receive()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fields", "scope"),
    [
        (
            {"error": {"code": 45000292, "message": "quota exceeded for types: duration_lifetime"}},
            "duration_lifetime",
        ),
        (
            {
                "error": {
                    "code": "45000292",
                    "message": f"Quota exceeded for types: DURATION_LIFETIME; {PRIVATE}",
                }
            },
            "duration_lifetime",
        ),
        ({"status_code": 45000292, "message": "quota exceeded for types: concurrency"}, "concurrency"),
        ({"code": "45000292", "error": "quota exceeded for types: qpm"}, "qpm"),
        ({"error": {"status_code": "45000292", "message": "quota exceeded for types: tpm"}}, "tpm"),
        ({"error": {"code": "45000292", "message": f"quota exceeded for types: {PRIVATE}"}}, "unknown"),
        ({"error": {"code": 45000292, "message": {"secret": PRIVATE}}}, "unknown"),
        ({"error": {"status_code": 500, "code": 45000292}}, "unknown"),
        ({"code": 45000292}, "unknown"),
    ],
)
async def test_terminal_quota_classification(fields, scope):
    with pytest.raises(QuotaExceeded) as caught:
        await receive(**fields)
    exc = caught.value
    assert isinstance(exc, ProtocolFailure) and not isinstance(exc, Transient)
    assert exc.code == "45000292" and exc.scope == scope
    assert PRIVATE not in repr(exc) + repr(vars(exc)) + describe(exc)
    assert "权限" not in describe(exc)
    assert "45000292" in describe(exc)
    if scope == "duration_lifetime":
        assert "总时长" in describe(exc) and "已用尽" in describe(exc)
    if scope == "unknown":
        assert "配额" in describe(exc) and "总时长" not in describe(exc)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [500, "503", "52000022", 55000001])
async def test_server_errors_remain_transient(code):
    with pytest.raises(Transient) as caught:
        await receive(error={"status_code": code, "message": PRIVATE})
    assert str(code) in describe(caught.value)
    assert PRIVATE not in describe(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["40000010", "45000003", PRIVATE, None, {}, True])
async def test_other_errors_do_not_claim_authorization_or_quota(code):
    with pytest.raises(ProtocolFailure) as caught:
        await receive(
            error={"code": code, "message": f"quota exceeded for types: duration_lifetime {PRIVATE}"}
        )
    assert type(caught.value) is ProtocolFailure
    assert all(
        marker not in describe(caught.value)
        for marker in (PRIVATE, "权限", "配额", "duration_lifetime")
    )


@pytest.mark.asyncio
async def test_quota_never_reconnects_or_resends():
    frame = {
        "type": "error",
        "error": {"code": "45000292", "message": "quota exceeded for types: duration_lifetime"},
    }
    socket = SimpleNamespace(recv=AsyncMock(return_value=json.dumps(frame)), send=AsyncMock())
    connections = []

    @asynccontextmanager
    async def connect():
        connections.append(True)
        yield socket

    turn = SimpleNamespace(
        check=Mock(), event=Mock(), snapshot={}, text="", model_options={}, seen=set()
    )
    with pytest.raises(QuotaExceeded):
        await Seed(peer=SimpleNamespace(connect=connect)).run(turn, None)
    assert connections == [True]
    socket.recv.assert_awaited_once()
    socket.send.assert_awaited_once()
    assert json.loads(socket.send.await_args.args[0])["type"] == "session.create"
    assert all(c.args[0] != "retry" for c in turn.event.call_args_list)


@pytest.mark.asyncio
async def test_normal_response_is_unchanged():
    frame = {"type": "response.done", "response": {"status": "completed"}}
    conn = SimpleNamespace(recv=AsyncMock(return_value=json.dumps(frame)))
    assert await Wire(conn).receive() == frame
