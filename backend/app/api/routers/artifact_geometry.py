"""合盘产物的真实打印件几何（T3-2，数字孪生）。

只读解析产物 3MF 的模型树（:mod:`app.threemf`，T2-1 产物），返回：

- 每个 ``<build><item>``（= 一件摆上盘的模型）的网格顶点 / 三角形与放置变换；
- 全局耗材槽位颜色（``project_settings`` 派生），前端据此给打印件上色。

与 layers 端点（``plate_merger.py``，只读参考不改动）的分工：

- layers 给「逐层 Z + 层内 bbox」：驱动喷嘴位姿与层号；
- geometry 给「真实网格」：前端用 clipping plane 把已完成层保留、
  未打印层裁掉，实现逐层生长的视觉效果。

约定与注意事项：

1. **顶点已烘焙 component 变换**：Bambu 顶层 object 通过 ``<component
   p:path>`` 引用子模型几何，component 自带 4x3 行优先变换。这里先把
   component 变换乘进顶点，再原样返回 build item 的 ``transform``，
   前端只需应用一次 build 变换即可落到盘面坐标。
2. **filament_index 为 0-based**：3MF 的 ``extruder`` 是 1-based 槽位，
   与 layers v2 的 ``layer_meta.filament_index`` 口径（0-based）对齐。
3. **max_triangles 上限**：超大 mesh 会把 JSON 响应撑到几十 MB；达到
   上限后按对象顺序截断（保留部分三角形的对象仍然合法，索引不越界），
   并在 ``truncated`` 标出。包围盒按已纳入对象计算，截断场景下是近似值。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.api.routers import plate_merger as plate_merger_router
from app.core.lru import LRUCache, env_float, env_int
from app.db.models.merged_artifact import MergedArtifact
from app.threemf import parse
from app.threemf.models import MeshData

router = APIRouter(prefix="/plate-merger", tags=["plate-merger"])

#: 输出结构版本；升级字段时递增，便于前端按版本兼容
GEOMETRY_SCHEMA_VERSION = 1

#: 三角形数量默认上限（一个 ~20 万三角形模型的 JSON 约 6~10MB，可接受）
DEFAULT_MAX_TRIANGLES = 200_000

# ---- 几何缓存（T3-7a）---------------------------------------------------------
# 短 TTL 的有界 LRU：多台打印机打同一产物 / 页面重挂载时避免反复解析 3MF。
# **内存取舍**：单个条目（200k 三角形）的 JSON 约 6~10MB，默认容量 2 →
# 驻留上限约 20MB；``GEOMETRY_CACHE_SIZE=0`` 可完全禁用（退回 T3-2 的
# 「无缓存」行为），``GEOMETRY_CACHE_SIZE`` / ``GEOMETRY_CACHE_TTL_S``
# 可分别覆盖容量与 TTL。
# 正确性：缓存键带文件 mtime_ns——同名产物被重新合盘覆盖后键自然变化，
# 不会把旧几何发给新文件；TTL 只作为文件系统 mtime 之外的二级兜底。
_GEOMETRY_CACHE = LRUCache(
    env_int("GEOMETRY_CACHE_SIZE", 2),
    ttl_s=env_float("GEOMETRY_CACHE_TTL_S", 60.0),
)

#: 单位变换（4x3 行优先，先线性后平移）：build item 未提供 transform 时使用
_IDENTITY_TRANSFORM: tuple[float, ...] = (
    1.0, 0.0, 0.0,
    0.0, 1.0, 0.0,
    0.0, 0.0, 1.0,
    0.0, 0.0, 0.0,
)


def _apply_transform(matrix: tuple[float, ...], x: float, y: float, z: float) -> tuple[float, float, float]:
    """用 3MF 4x3 行优先变换矩阵变换一个点。

    3MF 约定（见 :mod:`app.threemf.models` 的 ``BuildItem.transform``）：
    12 个数「先线性后平移」—— 前 9 个是 3x3 线性部分（行优先），
    后 3 个是平移 (tx, ty, tz)；即 ``p' = p · M``（行向量）展开为：

        x' = m00*x + m10*y + m20*z + tx
    """
    m00, m01, m02, m10, m11, m12, m20, m21, m22, tx, ty, tz = matrix
    return (
        m00 * x + m10 * y + m20 * z + tx,
        m01 * x + m11 * y + m21 * z + ty,
        m02 * x + m12 * y + m22 * z + tz,
    )


def _bake_mesh(
    mesh: MeshData,
    component_transform: tuple[float, ...] | None,
    *,
    vertex_offset: int,
    triangles_out: list[int],
    vertices_out: list[float],
    remaining: int,
) -> int:
    """把一个部件网格烘焙进对象输出；返回新写入的三角形数。

    - 顶点先乘 component 变换（烘焙），再以 3 个浮点追加到 ``vertices_out``；
    - 三角形索引加上 ``vertex_offset`` 后追加到 ``triangles_out``；
    - ``remaining`` 是本次调用允许写入的三角形预算，超出即停（截断）。
    """
    matrix = component_transform if component_transform and len(component_transform) == 12 else None
    written = 0
    for x, y, z in mesh.vertices:
        if matrix is not None:
            x, y, z = _apply_transform(matrix, x, y, z)
        vertices_out.extend((round(x, 2), round(y, 2), round(z, 2)))
    for v1, v2, v3 in mesh.triangles:
        if written >= remaining:
            break
        triangles_out.extend((v1 + vertex_offset, v2 + vertex_offset, v3 + vertex_offset))
        written += 1
    return written


def _build_geometry_payload(path: Path, max_triangles: int) -> dict[str, Any]:
    """解析产物 3MF 并生成几何 payload（阻塞，调用方负责放线程池）。

    :raises Exception: 3MF 文件损坏 / 缺关键成员（原样上抛给端点转 422）。
    """
    project = parse(path)

    # 部件索引：精确键 (成员名小写, 子模型 object id)，object id 兜底键。
    # 主模型内嵌 mesh 的对象也进了 project.parts，object id 一致即可命中。
    exact_parts: dict[tuple[str, int | None], Any] = {}
    by_id_parts: dict[int, Any] = {}
    for part in project.parts:
        if part.mesh is None:
            continue
        if part.source_member:
            exact_parts[(part.source_member.lower(), part.object_id)] = part
        by_id_parts.setdefault(part.object_id, part)
    objects_by_id = {obj.object_id: obj for obj in project.objects}

    filaments = [
        {"slot": item.slot, "color": item.colour}
        for item in project.filaments
    ]

    objects: list[dict[str, Any]] = []
    triangles_used = 0
    truncated = False
    bounds: list[float] | None = None

    for item in project.build_items:
        if triangles_used >= max_triangles:
            truncated = True
            break
        obj = objects_by_id.get(item.object_id)
        if obj is None:
            continue

        # 收集该对象引用的全部网格（自带的 + component 指向的部件）
        groups: list[tuple[MeshData, int | None, tuple[float, ...] | None]] = []
        if obj.mesh is not None:
            groups.append((obj.mesh, obj.extruder, None))
        for comp in obj.components:
            part = exact_parts.get((comp.path.lower(), comp.object_id))
            if part is None:
                part = by_id_parts.get(comp.object_id)
            if part is not None and part.mesh is not None:
                groups.append((part.mesh, part.extruder, comp.transform))
        if not groups:
            continue

        vertices_out: list[float] = []
        triangles_out: list[int] = []
        vertex_offset = 0
        for mesh, _extruder, comp_transform in groups:
            written = _bake_mesh(
                mesh,
                comp_transform,
                vertex_offset=vertex_offset,
                triangles_out=triangles_out,
                vertices_out=vertices_out,
                remaining=max_triangles - triangles_used,
            )
            if written < len(mesh.triangles):
                truncated = True  # 预算内没写完（对象内截断）
            triangles_used += written
            vertex_offset += len(mesh.vertices)

        # 耗材槽位：对象级 extruder 优先，其次部件级（1-based → 0-based）
        extruder = obj.extruder
        if extruder is None:
            for _mesh, part_extruder, _ct in groups:
                if part_extruder is not None:
                    extruder = part_extruder
                    break
        filament_index = extruder - 1 if extruder is not None else None

        transform = item.transform if item.transform and len(item.transform) == 12 else _IDENTITY_TRANSFORM
        objects.append(
            {
                "object_id": item.object_id,
                "name": obj.name,
                "filament_index": filament_index,
                "transform": [round(value, 6) for value in transform],
                "vertices": vertices_out,
                "triangles": triangles_out,
            }
        )

        # 包围盒（盘面坐标）：对象顶点再乘 build 变换后累计
        for index in range(0, len(vertices_out), 3):
            x, y, z = _apply_transform(
                transform, vertices_out[index], vertices_out[index + 1], vertices_out[index + 2]
            )
            if bounds is None:
                bounds = [x, y, z, x, y, z]
            else:
                bounds[0] = min(bounds[0], x)
                bounds[1] = min(bounds[1], y)
                bounds[2] = min(bounds[2], z)
                bounds[3] = max(bounds[3], x)
                bounds[4] = max(bounds[4], y)
                bounds[5] = max(bounds[5], z)

    if bounds is not None:
        bounds = [round(value, 2) for value in bounds]

    return {
        "schema_version": GEOMETRY_SCHEMA_VERSION,
        "bounds": bounds,
        "truncated": truncated,
        "filaments": filaments,
        "objects": objects,
    }


@router.get("/artifacts/{artifact_id}/geometry")
async def get_artifact_geometry(
    artifact_id: UUID,
    max_triangles: int = Query(default=DEFAULT_MAX_TRIANGLES, ge=100, le=2_000_000),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """返回产物的真实打印件几何（顶点 / 三角形 / 放置变换 / 耗材颜色）。

    ``max_triangles`` 限制全文件三角形总量（默认 200000），超出按对象
    顺序截断并置 ``truncated = true``。解析失败返回 422，产物/文件缺失
    返回 404。
    """
    artifact = await db.get(MergedArtifact, artifact_id)
    if artifact is None:
        raise HTTPException(status_code=404, detail="产物不存在")

    # 产物文件定位与 layers 端点同源（plate_merger._artifact_path）；
    # T2-5：source_3mf 在上传目录、合盘产物在输出目录，kind 之间无额外分支。
    # 动态取属性以便测试 / 部署环境对数据目录做 monkeypatch 时保持一致
    path = plate_merger_router._artifact_path(artifact)  # noqa: SLF001 - 同源只读引用
    if not path.is_file():
        raise HTTPException(status_code=404, detail="产物文件已不存在")

    # 缓存键：结构版本 + 文件名 + mtime_ns + max_triangles。
    # mtime_ns 使同名覆盖（重新合盘）立即失效；max_triangles 不同 =
    # 不同 payload（截断结果不同），必须分开缓存。
    cache_key = (
        f"v{GEOMETRY_SCHEMA_VERSION}:{artifact.file_name}:"
        f"{path.stat().st_mtime_ns}:{max_triangles}"
    )
    cached = _GEOMETRY_CACHE.get(cache_key)
    if cached is None:
        try:
            cached = await asyncio.to_thread(_build_geometry_payload, path, max_triangles)
        except Exception as exc:  # noqa: BLE001 - 解析失败原因需要原样透出
            raise HTTPException(status_code=422, detail=f"解析 3MF 失败：{exc}") from exc
        _GEOMETRY_CACHE.put(cache_key, cached)

    return {"artifact_id": str(artifact_id), **cached}
