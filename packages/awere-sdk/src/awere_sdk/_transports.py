"""The httpx and httpx2 transports over a component's mediated fetch (S9 9.6).

They live above the component API because their public signatures name the
context protocols; the fetch types they adapt are in `_network`.
"""

from __future__ import annotations

import importlib
from typing import Any, Protocol

from awere_sdk._component import Context, TaskContext
from awere_sdk._errors import AuthorError, NetworkError
from awere_sdk._network import Fetched, Fetching, Headers


class _Fetches(Protocol):
    def fetch(
        self,
        method: str,
        url: str,
        /,
        *,
        headers: Headers | None = None,
        body: bytes | str | None = None,
    ) -> Fetching: ...


class _SyncFetches(Protocol):
    def fetch(
        self,
        method: str,
        url: str,
        /,
        *,
        headers: Headers | None = None,
        body: bytes | str | None = None,
    ) -> Fetched: ...


def httpx_sync_transport(ctx: Context) -> Any:
    """Adapt the component context to an httpx client.

    A request that receives an AWERE condition raises `httpx.ProxyError`
    with the underlying `NetworkError` as its cause.

    Args:
        ctx: A blocking component context.

    Returns:
        A transport for `httpx.Client`.

    Raises:
        AuthorError: If the component environment is missing `httpx`.
    """
    return _httpx_sync_transport(ctx, "httpx")


def httpx_transport(ctx: TaskContext) -> Any:
    """Adapt the component context to an httpx client.

    A request that receives an AWERE condition raises `httpx.ProxyError`
    with the underlying `NetworkError` as its cause.

    Args:
        ctx: A coroutine task context.

    Returns:
        A transport for `httpx.AsyncClient`.

    Raises:
        AuthorError: If the component environment is missing `httpx`.
    """
    return _httpx_transport(ctx, "httpx")


def httpx2_sync_transport(ctx: Context) -> Any:
    """Adapt the component context to an httpx2 client.

    A request that receives an AWERE condition raises `httpx2.ProxyError`
    with the underlying `NetworkError` as its cause.

    Args:
        ctx: A blocking component context.

    Returns:
        A transport for `httpx2.Client`.

    Raises:
        AuthorError: If the component environment is missing `httpx2`.
    """
    return _httpx_sync_transport(ctx, "httpx2")


def httpx2_transport(ctx: TaskContext) -> Any:
    """Adapt the component context to an httpx2 client.

    A request that receives an AWERE condition raises `httpx2.ProxyError`
    with the underlying `NetworkError` as its cause.

    Args:
        ctx: A coroutine task context.

    Returns:
        A transport for `httpx2.AsyncClient`.

    Raises:
        AuthorError: If the component environment is missing `httpx2`.
    """
    return _httpx_transport(ctx, "httpx2")


def _http_client(module: str, adapter: str) -> Any:
    try:
        return importlib.import_module(module)
    except ImportError:
        raise AuthorError(
            f"sdk.{adapter} needs {module}, which the SDK does not install: add it to"
            " the component's image"
        ) from None


def _httpx_sync_transport(ctx: _SyncFetches, module: str) -> Any:
    http = _http_client(module, f"{module}_sync_transport")

    class Transport(http.BaseTransport):
        def handle_request(self, request: Any) -> Any:
            content = request.read()
            headers = [
                (k.decode("latin-1"), v.decode("latin-1"))
                for k, v in request.headers.raw
                if k.lower() not in (b"host", b"content-length", b"transfer-encoding")
            ]
            try:
                got = ctx.fetch(
                    request.method,
                    str(request.url),
                    headers=headers,
                    body=content or None,
                )
            except NetworkError as error:
                raise http.ProxyError(str(error), request=request) from error
            # http.client has read the body whole: no transfer coding is left.
            kept: Any = [
                (k, v) for k, v in got.headers if k.lower() != "transfer-encoding"
            ]
            return http.Response(
                got.status, headers=kept, content=got.body, request=request
            )

    return Transport()


def _httpx_transport(ctx: _Fetches, module: str) -> Any:
    http = _http_client(module, f"{module}_transport")

    class Transport(http.AsyncBaseTransport):
        async def handle_async_request(self, request: Any) -> Any:
            content = await request.aread()
            headers = [
                (k.decode("latin-1"), v.decode("latin-1"))
                for k, v in request.headers.raw
                if k.lower() not in (b"host", b"content-length", b"transfer-encoding")
            ]
            try:
                got = await ctx.fetch(
                    request.method,
                    str(request.url),
                    headers=headers,
                    body=content or None,
                )
            except NetworkError as error:
                raise http.ProxyError(str(error), request=request) from error
            # http.client has read the body whole: no transfer coding is left.
            kept: Any = [
                (k, v) for k, v in got.headers if k.lower() != "transfer-encoding"
            ]
            return http.Response(
                got.status, headers=kept, content=got.body, request=request
            )

    return Transport()
