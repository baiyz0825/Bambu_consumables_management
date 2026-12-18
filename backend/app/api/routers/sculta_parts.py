"""Sculta 参数化可打印件 API（T7-3）。

端点：

- ``GET /sculta/parts``：运行状态与参数定义（供前端表单渲染）；
- ``POST /sculta/parts/generate``：按内置模板 + 校验后的数值参数生成 STL，
  以 ``model/stl`` 二进制响应返回。

错误映射：未知零件 404；非法参数 422；CLI 缺失 503；并发已满 409；
超时 504；CLI 失败或产物无效 502。
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field

from app.services import sculta_parts
from app.services.sculta_parts import ScultaPartError

router = APIRouter(prefix="/sculta", tags=["sculta"])

_ERROR_STATUS = {
    "part_not_found": 404,
    "invalid_params": 422,
    "cli_not_found": 503,
    "busy": 409,
    "timeout": 504,
    "failed": 502,
    "output_missing": 502,
    "output_invalid": 502,
}


class GenerateScultaPartIn(BaseModel):
    part_id: str = Field(min_length=1, max_length=64)
    params: dict[str, Any] = Field(default_factory=dict)
    timeout_s: float | None = Field(default=None, gt=0, le=120)


@router.get("/parts")
async def list_sculta_parts() -> dict[str, Any]:
    """返回 Sculta CLI 可用性、运行边界与可参数化零件定义。"""
    return await asyncio.to_thread(sculta_parts.catalog_payload)


@router.post("/parts/generate", response_model=None)
async def generate_sculta_part(body: GenerateScultaPartIn) -> Response:
    """按内置模板生成 STL 并直接返回附件字节（不覆盖静态产物）。"""
    try:
        result = await asyncio.to_thread(
            sculta_parts.generate_part,
            body.part_id,
            body.params,
            timeout_s=body.timeout_s,
        )
    except ScultaPartError as exc:
        raise HTTPException(
            status_code=_ERROR_STATUS.get(exc.reason, 500), detail=exc.message
        ) from exc

    headers = {
        "Content-Disposition": f'attachment; filename="{result["filename"]}"',
        "X-Sculta-Part": result["part_id"],
        "X-Sculta-Triangles": str(result["triangles"]),
        "X-Sculta-Size": str(result["size"]),
        "X-Sculta-Elapsed": f'{float(result["elapsed_s"]):.3f}',
    }
    return Response(content=result["data"], media_type="model/stl", headers=headers)
