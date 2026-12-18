"""只读 3MF 解析模块的异常体系。

设计对齐 :mod:`app.plate_merger.errors`：

1. 所有可预期失败都抛 :class:`ThreeMFParseError`（或其子类）；
2. 异常必须携带「哪个成员 / 哪个文件、什么原因」，便于日志检索；
3. 只描述失败，不决定调用方是否降级。
"""

from __future__ import annotations

from typing import Any


class ThreeMFParseError(Exception):
    """3MF 解析失败。

    :param message: 面向人的错误描述。
    :param detail: 结构化上下文（``path`` 源文件、``member`` 包内成员、
        ``reason`` 底层原因），用于日志与排查。
    """

    message: str = "3MF 解析失败"

    def __init__(self, message: str | None = None, *, detail: dict[str, Any] | None = None) -> None:
        self.message = message or self.message
        self.detail: dict[str, Any] = detail or {}
        super().__init__(self.message)

    def __str__(self) -> str:
        if not self.detail:
            return self.message
        pairs = ", ".join(f"{key}={value}" for key, value in self.detail.items())
        return f"{self.message} ({pairs})"


class MissingMemberError(ThreeMFParseError):
    """3MF 包缺少关键成员（如 ``3D/3dmodel.model``）。"""

    message = "3MF 包缺少关键成员"


class MalformedContentError(ThreeMFParseError):
    """3MF 包内成员存在但内容损坏（ZIP 坏、XML 坏、JSON 坏等）。"""

    message = "3MF 包内成员内容损坏"
