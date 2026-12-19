"""SSE 安全 gzip 中间件的流式行为测试。"""

from __future__ import annotations

import asyncio
import gzip
import io

from app.core.gzip import SSESafeGZipMiddleware


def _scope(headers: list[tuple[bytes, bytes]]) -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/stream",
        "raw_path": b"/stream",
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("test", 1234),
        "server": ("test", 80),
    }


async def _noop_receive() -> dict:
    return {"type": "http.request", "body": b"", "more_body": False}


def test_sse_stream_passes_through_without_gzip_buffering() -> None:
    async def scenario() -> None:
        release_second = asyncio.Event()
        first_body_received = asyncio.Event()
        sent: list[dict] = []

        async def app(scope, receive, send) -> None:
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"text/event-stream; charset=utf-8")],
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": b"event: printer\ndata: {\"layer\": 1}\n\n",
                    "more_body": True,
                }
            )
            await release_second.wait()
            await send(
                {"type": "http.response.body", "body": b"data: tail\n\n", "more_body": False}
            )

        async def send(message: dict) -> None:
            sent.append(message)
            if message["type"] == "http.response.body":
                first_body_received.set()

        middleware = SSESafeGZipMiddleware(app, minimum_size=1, compresslevel=6)
        task = asyncio.create_task(
            middleware(
                _scope([(b"accept-encoding", b"gzip, deflate, br")]),
                _noop_receive,
                send,
            )
        )
        try:
            # 若被 gzip 缓冲，首块 body 不会在流结束前到达 send，这里会超时。
            await asyncio.wait_for(first_body_received.wait(), timeout=1.0)
        finally:
            release_second.set()
        await task

        start = next(m for m in sent if m["type"] == "http.response.start")
        header_names = {k.lower() for k, _ in start["headers"]}
        assert b"content-encoding" not in header_names
        bodies = b"".join(
            m.get("body", b"") for m in sent if m["type"] == "http.response.body"
        )
        assert bodies == b'event: printer\ndata: {"layer": 1}\n\ndata: tail\n\n'

    asyncio.run(scenario())


def test_large_json_still_gzipped_with_accept_encoding() -> None:
    async def scenario() -> None:
        payload = b'{"items":"' + b"x" * 4096 + b'"}'
        sent: list[dict] = []

        async def app(scope, receive, send) -> None:
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(payload)).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": payload, "more_body": False})

        async def send(message: dict) -> None:
            sent.append(message)

        middleware = SSESafeGZipMiddleware(app, minimum_size=1024, compresslevel=6)
        await middleware(_scope([(b"accept-encoding", b"gzip")]), _noop_receive, send)

        start = next(m for m in sent if m["type"] == "http.response.start")
        headers = {k.lower(): v for k, v in start["headers"]}
        assert headers[b"content-encoding"] == b"gzip"

        body = b"".join(
            m.get("body", b"") for m in sent if m["type"] == "http.response.body"
        )
        assert len(body) < len(payload)
        with gzip.GzipFile(fileobj=io.BytesIO(body)) as gz:
            assert gz.read() == payload

    asyncio.run(scenario())
