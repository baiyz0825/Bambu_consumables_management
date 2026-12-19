"""SSE 安全的 gzip 中间件。

Starlette 0.41 的 ``GZipMiddleware`` 会对 ``text/event-stream`` 同样启用
gzip：浏览器带着 ``Accept-Encoding: gzip`` 打开 EventSource 时，首个事件
会被 gzip 缓冲住，表现为连接已建立但实时数据长时间不推送（页面只能等
兜底轮询）。

这里沿用 Starlette 的 gzip 逻辑，只把 ``text/event-stream``（以及已自行
设置 ``Content-Encoding`` 的响应）改为逐帧直通；普通 JSON / 二进制大响应
继续压缩。
"""

from __future__ import annotations

from starlette.datastructures import Headers
from starlette.middleware.gzip import GZipMiddleware, GZipResponder
from starlette.types import ASGIApp, Message, Receive, Scope, Send

EXCLUDED_CONTENT_TYPES = ("text/event-stream",)


class SSESafeGZipResponder(GZipResponder):
    """在首个响应体到达前识别 SSE，并跳过 gzip 缓冲。"""

    def __init__(self, app: ASGIApp, minimum_size: int, compresslevel: int = 9) -> None:
        super().__init__(app, minimum_size, compresslevel=compresslevel)
        self.passthrough = False

    async def send_with_gzip(self, message: Message) -> None:
        if message["type"] == "http.response.start":
            headers = Headers(raw=message["headers"])
            content_type = headers.get("content-type", "").lower()
            if content_type.startswith(EXCLUDED_CONTENT_TYPES) or "content-encoding" in headers:
                self.passthrough = True

        if self.passthrough:
            if message["type"] == "http.response.start":
                self.initial_message = message
            elif message["type"] == "http.response.body":
                if not self.started:
                    self.started = True
                    await self.send(self.initial_message)
                await self.send(message)
            else:
                await self.send(message)
            return

        await super().send_with_gzip(message)


class SSESafeGZipMiddleware(GZipMiddleware):
    """只压缩可安全缓冲的响应；SSE 逐帧透传。"""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            if "gzip" in headers.get("Accept-Encoding", ""):
                responder = SSESafeGZipResponder(
                    self.app,
                    self.minimum_size,
                    compresslevel=self.compresslevel,
                )
                await responder(scope, receive, send)
                return
        await self.app(scope, receive, send)
