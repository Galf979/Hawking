"""Cancellable, single-attempt JSON POSTs to Ark. One connection pool per asyncio loop."""

import asyncio
import json
import math
import ssl
import threading
from dataclasses import dataclass
from http.cookiejar import CookieJar, DefaultCookiePolicy
from weakref import WeakKeyDictionary

import httpx

from .vision import URL

_MAX_RESPONSE = 500_000
_pools = WeakKeyDictionary()
_lock = threading.Lock()
_closing = set()


class HTTPStatusError(OSError):
    """Do not expose a Response, Request, authorization header or server error body."""

    def __init__(self, status_code: int):
        self.status_code = self.code = status_code
        super().__init__(f"方舟服务返回 HTTP {status_code}")


def _new_client():
    # Use the same system trust roots and hostname verification as urllib.
    # Client construction can load the Windows certificate store, so do it off-loop.
    return httpx.AsyncClient(
        verify=ssl.create_default_context(),
        follow_redirects=False,
        limits=httpx.Limits(max_connections=6, max_keepalive_connections=4, keepalive_expiry=30),
        cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=())),
    )


@dataclass
class _Pool:
    ready: asyncio.Future
    users: int = 0
    retired: bool = False


def _acquire():
    loop = asyncio.get_running_loop()
    with _lock:
        pool = _pools.get(loop)
        if pool is None or (pool.ready.done() and (pool.ready.cancelled() or pool.ready.exception())):
            pool = _Pool(loop.run_in_executor(None, _new_client))
            _pools[loop] = pool
        pool.users += 1
        return pool


async def _dispose(pool):
    try:
        client = await pool.ready
        await client.aclose()
    except Exception:
        # Failed setup/cleanup must never replace the last caller's result.
        pass


def _retire(pool):
    task = asyncio.create_task(_dispose(pool), name="ark-pool-close")
    _closing.add(task)
    task.add_done_callback(_closing.discard)
    return task


async def close():
    """Detach this loop's pool. Active responses drain without losing their connections."""
    with _lock:
        pool = _pools.pop(asyncio.get_running_loop(), None)
    if pool:
        pool.retired = True
        if not pool.users:
            await asyncio.shield(_retire(pool))


def warm():
    """Load local TLS roots off the UI loop. No socket or credentials until a request."""
    pool = _acquire()
    pool.users -= 1
    pool.ready.add_done_callback(lambda f: None if f.cancelled() else f.exception())


async def _exchange(client, key, body, seconds):
    headers = {
        "Authorization": "Bearer " + key,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Accept-Encoding": "identity",
    }
    timeout = httpx.Timeout(seconds, connect=min(seconds, 5), pool=min(seconds, 2))
    async with client.stream(
        "POST", URL, json=body, headers=headers, follow_redirects=False, timeout=timeout
    ) as response:
        if not response.is_success:
            raise HTTPStatusError(response.status_code)
        # Reject compressed bodies before decoding so the cap also applies to expansion.
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise ValueError
        size = response.headers.get("content-length")
        if size is not None and (not size.isdecimal() or int(size) > _MAX_RESPONSE):
            raise ValueError
        raw = bytearray()
        async for chunk in response.aiter_bytes():
            if len(raw) + len(chunk) > _MAX_RESPONSE:
                raise ValueError
            raw.extend(chunk)
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise ValueError
    return result


async def post_json(url, key, body, seconds) -> dict:
    """One request with a total deadline. Cancellation only propagates to this HTTP exchange."""
    from .provider_scope import qwen_only

    if qwen_only.get():
        raise ValueError("千问会话不能使用方舟。")
    from . import model_route

    if model_route.selected():
        from .decision_flow import model as planned

        # The task's own model, or the one its planner chose for this call: a review under
        # the realtime profile asks the stronger model. Refusing that one made every review
        # fail before sending, reported to the model as its own malformed reply.
        if not isinstance(body, dict) or body.get("model") not in (model_route.selected(), planned()):
            raise ValueError("辅助模型与当前任务不一致，未发出请求。")
    if (
        type(url) is not str
        or url != URL
        or not isinstance(key, str)
        or not 1 <= len(key) <= 4096
        or not key.isascii()
        or not key.isprintable()
        or " " in key
        or not isinstance(body, dict)
        or type(seconds) not in (int, float)
        or not 0 < seconds <= 120
        or not math.isfinite(seconds)
    ):
        raise ValueError("方舟请求参数无效")
    pool = _acquire()
    try:
        async with asyncio.timeout(seconds):
            # Only setup is shared. Never shield the post or stream consumption.
            client = await asyncio.shield(pool.ready)
            return await _exchange(client, key, body, seconds)
    except HTTPStatusError:
        raise
    except (httpx.TimeoutException, TimeoutError):
        error = TimeoutError("方舟请求超时")
    except (httpx.HTTPError, httpx.InvalidURL, OSError):
        error = OSError("方舟连接失败")
    except (ValueError, TypeError, RecursionError, OverflowError):
        error = ValueError("方舟请求或响应格式无效")
    finally:
        pool.users -= 1
        if pool.retired and not pool.users:
            _retire(pool)
    # Keep HTTPX's request-bearing exceptions and JSON document out of the error chain.
    raise error
