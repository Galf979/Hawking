"""In-memory HTTPX mock transport only. No proxy discovery, user certificates or credentials."""

import asyncio
import json
import ssl
import threading
from types import SimpleNamespace as NS

import httpx
import pytest
import pytest_asyncio

from galfdesk import ark_transport as ark


class Stream(httpx.AsyncByteStream):
    def __init__(self, *chunks, wait=False):
        self.chunks = chunks
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = asyncio.Event()
        if not wait:
            self.release.set()

    async def __aiter__(self):
        self.started.set()
        await self.release.wait()
        for chunk in self.chunks:
            yield chunk

    async def aclose(self):
        self.closed.set()


@pytest_asyncio.fixture
async def mock(monkeypatch):
    client_class = httpx.AsyncClient
    state = NS(clients=[], requests=[], options=[], respond=None)

    async def handle(request):
        state.requests.append(request)
        if state.respond:
            return state.respond(request)
        return httpx.Response(200, json={"ok": True}, headers={"Set-Cookie": "opaque=synthetic"})

    def create(**kwargs):
        state.options.append(kwargs)
        client = client_class(transport=httpx.MockTransport(handle), trust_env=False, **kwargs)
        state.clients.append(client)
        return client

    monkeypatch.setattr(ark.httpx, "AsyncClient", create)
    monkeypatch.setattr(
        ark.ssl, "create_default_context", lambda: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    )
    yield state
    await ark.close()
    await asyncio.sleep(0)
    assert all(client.is_closed for client in state.clients)


def post(key="demo-A", seconds=1.0):
    return ark.post_json(ark.URL, key, {"query": "测试"}, seconds)


@pytest.mark.asyncio
async def test_reuse_without_shared_auth_cookies_or_disabled_tls(mock):
    assert await post() == await post("demo-B") == {"ok": True}
    assert len(mock.clients) == 1
    options = mock.options[0]
    assert options["verify"].check_hostname and options["verify"].verify_mode == ssl.CERT_REQUIRED
    assert options["limits"].max_connections == 6
    assert 0 < options["limits"].max_keepalive_connections <= 6
    assert not options["follow_redirects"]
    client = mock.clients[0]
    assert "Authorization" not in client.headers and not client.cookies
    for req, token in zip(mock.requests, ["demo-A", "demo-B"], strict=True):
        assert req.method == "POST" and str(req.url) == ark.URL
        assert req.headers["Authorization"] == "Bearer " + token
        assert req.headers["Content-Type"] == "application/json" and "Cookie" not in req.headers
        assert json.loads(req.content) == {"query": "测试"}
    await ark.close()
    await ark.close()
    assert client.is_closed


@pytest.mark.asyncio
async def test_invalid_request_does_not_initialize_a_pool(mock):
    for url in (ark.URL + "/", ark.URL + "?redirect=1", "https://example.invalid/"):
        with pytest.raises(ValueError):
            await ark.post_json(url, "demo", {}, 1)
    for key in ("", "a\r\nb", "a b", None):
        with pytest.raises(ValueError):
            await post(key)
    for seconds in (0, -1, float("inf"), float("nan"), True, None):
        with pytest.raises(ValueError):
            await post(seconds=seconds)
    assert not mock.clients and not mock.requests


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [301, 307, 401, 429, 503])
async def test_status_no_redirect_retry_or_error_echo(mock, code):
    mock.respond = lambda req: httpx.Response(
        code, headers={"location": "https://example.invalid/"}, json={"error": "private-response"}
    )
    with pytest.raises(ark.HTTPStatusError) as failure:
        await post()
    error = failure.value
    assert len(mock.requests) == 1
    assert error.code == error.status_code == code
    assert "demo-A" not in repr(error) and "private-response" not in repr(error)
    assert not hasattr(error, "request") and not hasattr(error, "response")


@pytest.mark.asyncio
async def test_cancellation_only_closes_cancelled_response(mock):
    blocked = Stream(b"{}", wait=True)
    other = Stream(b'{"other":true}', wait=True)
    mock.respond = lambda req: httpx.Response(
        200, stream=blocked if req.headers["authorization"].endswith("A") else other
    )
    first = asyncio.create_task(post())
    second = asyncio.create_task(post("demo-B"))
    await asyncio.wait_for(asyncio.gather(blocked.started.wait(), other.started.wait()), 1)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(first, 0.3)
    assert blocked.closed.is_set()
    assert not other.closed.is_set() and not mock.clients[0].is_closed
    other.release.set()
    assert await second == {"other": True}
    assert len(mock.clients) == 1


@pytest.mark.asyncio
async def test_cancelled_waiter_does_not_cancel_shared_client_setup(mock, monkeypatch):
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    create = ark._new_client

    def delayed_setup():
        loop.call_soon_threadsafe(started.set)
        assert release.wait(2)
        return create()

    monkeypatch.setattr(ark, "_new_client", delayed_setup)
    cancelled = asyncio.create_task(post())
    try:
        await asyncio.wait_for(started.wait(), 1)
        other = asyncio.create_task(post("demo-B"))
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(cancelled, 0.3)
    finally:
        release.set()
    assert await other == {"ok": True}
    assert len(mock.clients) == len(mock.requests) == 1
    assert mock.requests[0].headers["authorization"] == "Bearer demo-B"


@pytest.mark.asyncio
async def test_close_drains_active_request_and_new_requests_can_continue(mock):
    stream = Stream(b'{"pending": true}', wait=True)
    mock.respond = lambda _: httpx.Response(200, stream=stream)
    pending = asyncio.create_task(post())
    await asyncio.wait_for(stream.started.wait(), 1)
    await asyncio.wait_for(ark.close(), 0.4)
    assert not mock.clients[0].is_closed
    mock.respond = None
    assert await post() == {"ok": True}
    assert len(mock.clients) == 2
    stream.release.set()
    assert await pending == {"pending": True}
    await asyncio.sleep(0)
    assert mock.clients[0].is_closed and not mock.clients[1].is_closed


@pytest.mark.asyncio
async def test_total_deadline_releases_stream_and_next_request_can_reuse_client(mock):
    await post()
    stream = Stream(b"{}", wait=True)
    mock.respond = lambda _: httpx.Response(200, stream=stream)
    with pytest.raises(TimeoutError):
        await post(seconds=0.04)
    assert stream.closed.is_set()
    mock.respond = None
    assert await post() == {"ok": True}
    assert len(mock.requests) == 3 and len(mock.clients) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cause,expected", [(httpx.ConnectTimeout, TimeoutError), (httpx.ReadError, OSError)]
)
async def test_transport_errors_omit_original_request(mock, cause, expected):
    def fail(request):
        raise cause("private-response", request=request)

    mock.respond = fail
    with pytest.raises(expected) as failure:
        await post()
    assert type(failure.value) is expected
    assert "private-response" not in repr(failure.value) and failure.value.__context__ is None
    assert len(mock.requests) == 1


@pytest.mark.asyncio
async def test_response_limit_is_enforced_when_streamed_or_declared(mock, monkeypatch):
    monkeypatch.setattr(ark, "_MAX_RESPONSE", 16)
    for headers, chunks in [
        ({"content-length": "100"}, (b"{}",)),
        ({}, (b'{"text":"', b"12345678", b'"}')),
        ({"content-encoding": "gzip"}, (b"{}",)),
        ({}, (b"[1]",)),
        ({}, (b"private-response",)),
    ]:
        stream = Stream(*chunks)
        mock.respond = lambda _, s=stream, h=headers: httpx.Response(200, stream=s, headers=h)
        with pytest.raises(ValueError) as failure:
            await post()
        assert stream.closed.is_set()
        assert "private-response" not in repr(failure.value) and failure.value.__context__ is None


@pytest.mark.asyncio
async def test_event_loops_do_not_share_connections(mock):
    async def separate():
        try:
            return await post()
        finally:
            await ark.close()

    assert await post() == await asyncio.to_thread(asyncio.run, separate())
    assert len(mock.clients) == 2 and mock.clients[1].is_closed and not mock.clients[0].is_closed
