"""合盘工具 API（consumables-management 的生产模块）。

分层说明：

- **算法层** 在 ``app.plate_merger``：纯标准库、零外部依赖、可独立 CLI 与单测；
- **适配层** 即本文件：只做参数转换、路径校验与错误映射，不含业务逻辑。

安全约束：

1. 输入只接受已存在且后缀为 ``.3mf`` 的文件；
2. 输出固定写入临时目录，下载接口只接受纯文件名，杜绝路径穿越；
3. 本组端点不直接操作打印机（下发单独端点，凭据由调用方提供）。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.core.lru import LRUCache, env_float, env_int
from app.db.models.merged_artifact import MergedArtifact
from app.db.models.normalized_event import NormalizedEvent
from app.db.models.printer import Printer

from app.plate_merger import (
    AudioMode,
    MergeOptions,
    MergeRequest,
    PlateDisplay,
    PlateMergerError,
    PrinterTarget,
    StartEndPolicy,
    ThreeMfPackage,
    build_plan,
    build_tool_file,
    dispatch,
    estimate_duration_s,
    fingerprint_diff,
    get_preset,
    list_presets,
    merge as merge_packages,
    parse_slice_info,
    plan_plates,
    probe,
    render_swap_code,
    validate_params,
)
from app.plate_merger.layers import LayerIndex, compute_layer_times, plate_starts
from app.plate_merger.models import PlateInfo
from app.plate_merger.planner import PlateJob
from app.plate_merger.presets import EDITABLE_FIELDS, resolve_preset
from app.services.print_risk import RISK_SCHEMA_VERSION, build_risk_payload
from app.services import printer_files as pf  # T4-2：从打印机 FTPS 拉取作业 3MF
from app.services import slicer as slicer_service  # T4-5：Bambu Studio CLI 切片
from app.services.usage_service import (
    SOURCE_EXACT,
    SOURCE_ESTIMATED,
    estimated_usage_fallback,
    exact_plate_usage,
    usage_source_for_filaments,
)
from app.threemf import ThreeMFParseError, parse as parse_3mf_project, parse_gcode_header

router = APIRouter(prefix="/plate-merger", tags=["plate-merger"])

#: 数据根目录：设了 ``PLATE_MERGER_DATA_DIR`` 就收进去（Docker 里挂卷持久化）；
#: 未设置时保持 /tmp 下的历史位置，本地开发与旧部署零破坏
_PM_DATA_DIR = os.environ.get("PLATE_MERGER_DATA_DIR")
#: 生成产物统一落在这里，下载接口只允许读取该目录
_OUTPUT_DIR = Path(_PM_DATA_DIR, "outputs") if _PM_DATA_DIR else Path(tempfile.gettempdir()) / "plate-merger"
#: 上传的原始 3MF；API 只允许从这里读取输入，杜绝任意路径读取
_UPLOAD_DIR = Path(_PM_DATA_DIR, "uploads") if _PM_DATA_DIR else Path(tempfile.gettempdir()) / "plate-merger-uploads"
#: 内置换盘测试模板（最小合法壳，前端无需上传即可生成测试文件）
_TEMPLATE_FILE = Path(__file__).resolve().parents[2] / "resources" / "swap-test-template.gcode.3mf"
#: 单文件上限（3MF 常见 10~200MB）
_MAX_UPLOAD_BYTES = 512 * 1024 * 1024

# ---------------------------------------------------------------- 产物种类（T2-5）
#: 产物种类：kind=merged 是合盘管线产物（历史记录的隐含值）；
#: kind=source_3mf 是普通单盘切片 3MF（不经合盘，原样登记供数字孪生预览）。
#: 种类记在 ``options_json.kind``，不新增列（遵循「无迁移、读侧推断」惯例）。
KIND_MERGED = "merged"
KIND_SOURCE_3MF = "source_3mf"


def _artifact_kind(artifact: MergedArtifact) -> str:
    """产物种类；旧记录没有该字段，按合盘产物处理。"""
    options = artifact.options_json if isinstance(artifact.options_json, dict) else {}
    return options.get("kind") or KIND_MERGED


def _artifact_path(artifact: MergedArtifact) -> Path:
    """产物文件实际位置：source_3mf 存上传目录，合盘产物存输出目录。

    layers / geometry 等读取端点都经此定位，kind 之间无额外分支。
    兜底（T4-5b）：``file_path`` 指向的文件存在且不在 kind 约定目录时
    直接用它 —— 切片产物登记为 source_3mf 但落在输出目录。
    """
    base = _UPLOAD_DIR if _artifact_kind(artifact) == KIND_SOURCE_3MF else _OUTPUT_DIR
    path = base / artifact.file_name
    if not path.is_file() and artifact.file_path:
        alt = Path(artifact.file_path)
        if alt.is_file():
            return alt
    return path


def _slicer_available() -> bool:
    """Bambu Studio CLI 是否可用（T4-5c；只做路径定位，无副作用）。"""
    try:
        slicer_service.find_cli()
    except slicer_service.SlicerError:
        return False
    return True


def _require_3mf(path_str: str) -> Path:
    """校验输入路径：必须位于上传目录内，且为 ``.3mf``。

    API 不接受任意路径，避免通过 ``path`` 参数读取主机上的任意文件；
    CLI 与单测直接调用 ``app.plate_merger``，不受此限制。
    """
    path = Path(path_str).expanduser().resolve()
    if path.parent != _UPLOAD_DIR.resolve():
        raise HTTPException(
            status_code=400,
            detail="路径非法：请先调用 /plate-merger/upload 上传文件",
        )
    if not path.is_file():
        raise HTTPException(status_code=400, detail=f"文件不存在：{path.name}")
    if path.suffix.lower() != ".3mf":
        raise HTTPException(status_code=400, detail="只接受 .3mf 文件")
    return path


def _fail(exc: Exception) -> HTTPException:
    """把领域异常映射为 422。"""
    return HTTPException(status_code=422, detail=f"{getattr(exc, 'code', 'error')}: {exc}")


class ItemIn(BaseModel):
    """一条输入盘。"""

    path: str
    plate: int = Field(default=1, ge=1)


class AnalyzeIn(BaseModel):
    """统计请求。"""

    items: list[ItemIn]


class MergeIn(BaseModel):
    """合盘请求。"""

    items: list[ItemIn]
    preset: str = "builtin:a1-conservative"
    policy: str = "slim"
    plate_display: str = "off"
    pre_sound: str = "off"
    post_sound: str = "jingle"
    cooldown: int | None = None
    wait_s: int = Field(default=0, ge=0)
    output_name: str | None = None
    #: 覆盖预设中的可调参数（字段见 GET /presets/{id}/params 的 editable）
    swap_overrides: dict[str, float | int | bool] | None = None
    #: 自定义乐谱行（pre_sound / post_sound 取 custom 时必填）
    pre_custom_notes: list[str] | None = None
    post_custom_notes: list[str] | None = None


class ProbeIn(BaseModel):
    """指纹请求。"""

    path: str


class DiffIn(BaseModel):
    """指纹对比请求。"""

    base: str
    current: str


class TestFileIn(BaseModel):
    """测试文件请求。

    ``template`` 省略时使用内置最小模板（`app/resources/swap-test-template.gcode.3mf`），
    前端无需先上传文件即可生成换盘测试。
    """

    template: str | None = None
    cycles: int = Field(default=1, ge=1, le=50)
    preset: str = "builtin:a1-conservative"
    #: 每次换盘后的静默等待秒数（之后播放提示音）
    wait_s: int = Field(default=5, ge=0, le=300)
    #: 占位耗材来源：指定打印机时，从它最新上报的 AMS/外挂槽读耗材类型
    printer_id: str | None = None
    #: 手动指定占位耗材类型（优先于 printer_id），如 ``PLA``
    filament_type: str | None = None


class PlanItemIn(BaseModel):
    """排产件。"""

    name: str
    minutes: int = Field(gt=0)
    filament: list[str] = Field(default_factory=list)


class PlanIn(BaseModel):
    """排产请求。"""

    jobs: list[PlanItemIn]
    max_minutes: int | None = Field(default=None, gt=0)
    max_plates: int = Field(default=9, ge=1)


class DispatchIn(BaseModel):
    """下发请求。"""

    path: str
    host: str
    access_code: str
    serial: str
    use_ams: bool = False
    ams_mapping: str = ""
    wait_s: float = Field(default=15.0, ge=1.0, le=120.0)
    #: 可选：关联的合盘产物记录，下发成功后更新其状态
    artifact_id: str | None = None


def _load_plate_infos(items: list[ItemIn]) -> list[PlateInfo]:
    """读取各盘的耗材信息（仅元数据，不读 G-code 正文）。"""
    infos: list[PlateInfo] = []
    for position, item in enumerate(items, start=1):
        path = _require_3mf(item.path)
        with ThreeMfPackage.open(path) as package:
            slice_info = parse_slice_info(package.read_text("Metadata/slice_info.config"))
            plate = slice_info.plate(item.plate)
            if plate is None:
                raise HTTPException(status_code=400, detail=f"{path.name} 缺少第 {item.plate} 盘")
            infos.append(
                PlateInfo(
                    index=position,
                    gcode_member=f"Metadata/plate_{item.plate}.gcode",
                    prediction_s=plate.prediction_s,
                    weight_g=plate.weight_g,
                    filaments=plate.filaments,
                    client_version=slice_info.header.client_version,
                )
            )
    return infos


def _extract_exact_usages(items: list[ItemIn]) -> dict[int, dict]:
    """逐盘提取源 3MF 的精确切片用量（阻塞，调用方放线程池）。

    :returns: 全局盘序（1-based）→ :func:`exact_plate_usage` 结果；
        取不到精确数据的盘不出现在字典中（调用方回退 estimated）。
    """
    usage: dict[int, dict] = {}
    for position, item in enumerate(items, start=1):
        snapshot = exact_plate_usage(item.path, item.plate)
        if snapshot is not None:
            usage[position] = snapshot
    return usage


@router.post("/upload")
async def upload(file: UploadFile = File(...)) -> dict:
    """上传 3MF 到服务端，返回后续接口（analyze / merge / probe）可用的 path。"""
    original = Path(file.filename or "").name
    if not original.lower().endswith(".3mf"):
        raise HTTPException(status_code=400, detail="只接受 .3mf 文件")

    _UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = re.sub(r"[^\w.\-]", "_", original)
    target = _UPLOAD_DIR / f"{uuid4().hex[:8]}-{safe_name}"

    size = 0
    try:
        with target.open("wb") as handle:
            while chunk := await file.read(1 << 20):
                size += len(chunk)
                if size > _MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="文件超过 512MB 上限")
                handle.write(chunk)
    except HTTPException:
        target.unlink(missing_ok=True)
        raise
    finally:
        await file.close()

    return {"path": str(target), "name": original, "size": size}


def _artifact_to_dict(artifact: MergedArtifact) -> dict:
    """artifact ORM → API 字典。"""
    kind = _artifact_kind(artifact)
    path = _artifact_path(artifact)
    return {
        "id": str(artifact.id),
        "file_name": artifact.file_name,
        "file_path": artifact.file_path,
        "file_size": artifact.file_size,
        "md5": artifact.md5,
        # T2-5：产物种类（merged=合盘产物 / source_3mf=普通单盘 3MF）
        "kind": kind,
        "plate_count": artifact.plate_count,
        "total_time_s": artifact.total_time_s,
        "total_weight_g": artifact.total_weight_g,
        "filaments": artifact.filaments_json,
        "sources": artifact.sources_json,
        "options": artifact.options_json,
        # T2-3：用量来源（exact=切片元数据 / estimated=文件名估算兜底）
        "usage_source": usage_source_for_filaments(artifact.filaments_json),
        "status": artifact.status,
        "printer_id": str(artifact.printer_id) if artifact.printer_id else None,
        "job_id": str(artifact.job_id) if artifact.job_id else None,
        "dispatched_at": artifact.dispatched_at.isoformat() if artifact.dispatched_at else None,
        "created_at": artifact.created_at.isoformat() if artifact.created_at else None,
        "exists": path.is_file(),
        # 下载端点只读输出目录：source_3mf 不提供下载直链（文件在上传目录）
        "download_url": (
            f"/plate-merger/download/{artifact.file_name}" if kind == KIND_MERGED else None
        ),
        # T4-5c：本机 Bambu Studio CLI 可用 → 前端「切片」按钮可用态
        "sliceable": _slicer_available(),
    }


@router.get("/artifacts")
async def list_artifacts(
    limit: int = 100,
    printer_id: str | None = None,
    kind: str | None = None,
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """产物记录（含耗材清单与下发状态），按创建时间倒序。

    ``printer_id`` 用于设备详情页自动匹配「当前这台机器在打哪个产物」；
    ``kind``（T2-5）可只看某种产物（``merged`` / ``source_3mf``），
    缺省返回全部。种类存于 ``options_json``，跨库 JSON 过滤不可移植，
    故取回后在读侧过滤。
    """
    stmt = select(MergedArtifact)
    if printer_id:
        try:
            stmt = stmt.where(MergedArtifact.printer_id == UUID(printer_id))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="printer_id 格式错误") from exc
    stmt = stmt.order_by(MergedArtifact.created_at.desc())
    if not kind:
        stmt = stmt.limit(limit)

    rows = (await db.execute(stmt)).scalars().all()
    if kind:
        rows = [item for item in rows if _artifact_kind(item) == kind][:limit]
    return [_artifact_to_dict(item) for item in rows]


#: 层索引缓存（T3-7a / T7-5）：按文件名 + mtime_ns + size 缓存（单份约 0.5MB），
#: 同名产物被覆盖重算后自然失效，避免返回上一次解析的陈旧层索引。
# 有界 LRU（T2-2 是裸 dict 定容 3，这里统一为可配容量、真 LRU——被多台
# 打印机轮询时旧的「先进先出」会把热条目挤掉）；``LAYER_CACHE_SIZE``
# 可覆盖容量，设为 0 完全禁用缓存（每次请求都重新解析 3MF）。
_LAYER_CACHE = LRUCache(env_int("LAYER_CACHE_SIZE", 32))
#: 层索引 payload 的结构版本；升级输出结构时必须递增，
#: 并同步反映到缓存键，避免重启前新旧结构混存
_LAYER_SCHEMA_VERSION = 2


def _build_layer_payload(path: Path) -> dict:
    """解析产物里的 G-code 并生成层索引（阻塞，调用方负责放线程池）。

    输出结构（``schema_version = 2``，向后兼容）：

    - ``layers``：每行 ``[z, x_min, x_max, y_min, y_max]``，与 v1 完全一致；
    - ``layer_meta``：与 ``layers`` 对齐的增强信息（换盘 / 耗材 / 动作 / 耗时），
      旧消费者不读它也不受影响；
    - ``plate_changes`` / ``plate_start_layers`` / ``plate_count``：合盘换盘边界；
    - ``layer_actions``：层内动作的扁平列表（含 ``layer_index``）。
    """
    with ThreeMfPackage.open(path) as package:
        members = sorted(
            name
            for name in package.names
            if name.startswith("Metadata/plate_") and name.endswith(".gcode")
        )
        if not members:
            raise ValueError("产物中未找到 G-code")
        member = members[0]
        gcode = package.read_text_lossy(member)
        header = _read_gcode_header(package, member)

    index, events = LayerIndex.build_with_events(gcode)
    layer_count = index.len

    # 换盘段含推盘 / 擦嘴的大位移（Y 可达 264+），会把某层 bbox 撑到床外。
    # 这类层沿用上一层的 bbox：既保证层号与 layer_num 对齐，又不让喷嘴飞出模型。
    # 只有 Z 没有走线的空层（has_xy 为 False）同样沿用上一层，而不是把 0 当作
    # 真实 bbox —— 否则空层会把顶层 bbox 拖到原点。
    lo, hi = -64.0, 320.0
    rows: list[list[float]] = []
    previous: tuple[float, float, float, float] | None = None
    fallback = 0
    for item in index.layers:
        box = (item.x_min, item.x_max, item.y_min, item.y_max)
        if not item.has_xy:
            if previous is not None:
                box = previous
        elif all(lo <= value <= hi for value in box):
            previous = box
        else:
            fallback += 1
            if previous is not None:
                box = previous
        rows.append([round(item.z_mm, 3), *(round(value, 2) for value in box)])

    # 顶层 bbox 用修正后的层重算，避免把越界层的 1316 透出去
    bbox = (
        (
            min(row[1] for row in rows),
            max(row[2] for row in rows),
            min(row[3] for row in rows),
            max(row[4] for row in rows),
        )
        if rows
        else None
    )

    # ---- 换盘边界（标记来源见 layers.py 的 _SWAP_START_TOKEN 注释）
    starts = plate_starts(events, layer_count)
    plate_start_layers = [start for start, _ in starts]
    plate_count = len(starts) if layer_count else 0
    plate_changes: list[dict] = []
    for position, (start, label) in enumerate(starts):
        if position == 0 and start == 1:
            continue  # 首盘起点是文件开头，不是一次「换盘」
        plate_changes.append(
            {
                "layer_index": start,
                "plate_index": label if label is not None else position + 1,
                "z": round(index.layers[start - 1].z_mm, 3) if start <= layer_count else None,
            }
        )

    # ---- 层内动作
    actions_by_layer: dict[int, list[dict]] = {}
    layer_actions: list[dict] = []
    for record in events.actions:
        if record.layer < 1 or record.layer > layer_count:
            continue  # 首层之前（start code / 擦嘴）不归属任何层
        entry: dict = {"type": record.type, "extruder": record.extruder, "color": record.color}
        if record.gcode is not None:
            entry["gcode"] = record.gcode
        actions_by_layer.setdefault(record.layer, []).append(entry)
        layer_actions.append({"layer_index": record.layer, **entry})

    # ---- 每层有效耗材（最近一次 T<n> 换料，含首层之前的前置指令）
    filament_at: list[int | None] = [None] * layer_count
    cursor = 0
    current_filament: int | None = None
    tool_changes = events.tool_changes
    for n in range(1, layer_count + 1):
        while cursor < len(tool_changes) and tool_changes[cursor][0] <= n:
            current_filament = tool_changes[cursor][1]
            cursor += 1
        filament_at[n - 1] = current_filament

    # ---- 层耗时
    total_s = header.total_estimated_time_seconds if header else None
    if len(starts) > 1:
        # 合盘产物保留的是首盘的 G-code 头部，total estimated time 只覆盖首盘；
        # 此时 M73 剩余时间已被全局重映射、覆盖全文件，比头部总量更可信
        total_s = None
    times, time_estimated = compute_layer_times(layer_count, events.m73_remaining_min, total_s)
    cum_times: list[float | None] = []
    running = 0.0
    for value in times:
        if value is None:
            cum_times.append(None)
        else:
            running += value
            cum_times.append(round(running, 2))

    change_set = {start for start, _ in starts}
    layer_meta: list[dict] = []
    for n in range(1, layer_count + 1):
        layer_meta.append(
            {
                "is_plate_change": n in change_set,
                "filament_index": filament_at[n - 1],
                "actions": actions_by_layer.get(n, []),
                "time_estimated": time_estimated,
                "time_s": times[n - 1],
                "cum_time_s": cum_times[n - 1],
            }
        )

    return {
        "schema_version": _LAYER_SCHEMA_VERSION,
        "count": len(rows),
        "bbox": list(bbox) if bbox else None,
        "out_of_bounds": fallback,
        "layers": rows,
        "plate_index": _member_plate_number(member),
        "plate_count": plate_count,
        "plate_start_layers": plate_start_layers,
        "plate_changes": plate_changes,
        "layer_actions": layer_actions,
        "layer_meta": layer_meta,
    }


def _read_gcode_header(package: ThreeMfPackage, member: str):
    """读取盘 G-code 头部（T2-1 的统一解析器）；失败容忍为 ``None``。

    耗时信息只是层索引的附加数据，头部缺失或损坏不应让整个 payload 失败。
    """
    try:
        return parse_gcode_header(package.archive, 1, member=member)
    except Exception:  # noqa: BLE001 - 头部解析失败只损失耗时精度
        return None


def _member_plate_number(member: str) -> int | None:
    """从成员名 ``Metadata/plate_N.gcode`` 取盘号；不符合约定返回 ``None``。"""
    match = re.search(r"plate_(\d+)\.gcode$", member, re.IGNORECASE)
    return int(match.group(1)) if match else None


def _slice_layer_payload(payload: dict, from_layer: int | None, to_layer: int | None) -> dict:
    """对层索引 payload 做 ``[from_layer, to_layer]`` 闭区间切片（T3-7a）。

    缓存里始终存**全量** payload，切片在每次请求时现算（纯列表切片，
    开销可忽略），保证不同请求的切片互不污染。

    语义（层号为 1-based，与 ``layer_index`` / ``layer_num`` 同口径）：

    - 两个参数都缺省 → 原样返回全量 payload（向后兼容，键完全一致）；
    - 越界自动收敛：``from_layer`` 超过总层数、``to_layer`` 超过总层数
      都钳制到合法区间，不报错；
    - ``layers`` / ``layer_meta`` 同步切片；``layer_actions`` 按
      ``layer_index`` 过滤；``bbox`` 按切片后的行重算；换盘边界等全局
      小字段保持全量（消费端用全局层号对照）。
    """
    if from_layer is None and to_layer is None:
        return payload

    rows = payload["layers"]
    total = len(rows)
    start = 0 if from_layer is None else max(0, min(from_layer - 1, total))
    end = total if to_layer is None else max(0, min(to_layer, total))
    if start >= end:
        start = end = 0  # 空区间（含 from > to 的钳制结果）→ 空切片

    layers = rows[start:end]
    meta = payload["layer_meta"][start:end]
    actions = [
        action
        for action in payload["layer_actions"]
        if start < action.get("layer_index", 0) <= end
    ]

    bbox = (
        (
            min(row[1] for row in layers),
            max(row[2] for row in layers),
            min(row[3] for row in layers),
            max(row[4] for row in layers),
        )
        if layers
        else None
    )

    return {
        "schema_version": payload["schema_version"],
        "count": len(layers),
        "total_count": total,
        "from_layer": from_layer,
        "to_layer": to_layer,
        "bbox": list(bbox) if bbox else None,
        "out_of_bounds": payload["out_of_bounds"],
        "layers": layers,
        "plate_index": payload["plate_index"],
        "plate_count": payload["plate_count"],
        "plate_start_layers": payload["plate_start_layers"],
        "plate_changes": payload["plate_changes"],
        "layer_actions": actions,
        "layer_meta": meta,
    }


@router.get("/artifacts/{artifact_id}/layers")
async def get_artifact_layers(
    artifact_id: UUID,
    from_layer: int | None = Query(default=None, ge=1),
    to_layer: int | None = Query(default=None, ge=1),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """返回产物的逐层 Z 与 XY 包围盒，供数字孪生推算喷嘴位置。

    每行固定为 ``[z, x_min, x_max, y_min, y_max]``。用数组而非对象，
    是为了把 1 万层的体积压到约 500KB（对象格式会翻倍）。

    ``schema_version = 2`` 起附带增强字段：``layer_meta``（换盘 / 耗材 /
    层内动作 / 逐层耗时，与 ``layers`` 对齐）、``plate_changes`` /
    ``plate_start_layers`` / ``plate_count``（合盘换盘边界）、
    ``layer_actions``（层内动作扁平列表）。旧字段与 v1 完全一致。

    T3-7a 分页切片：``?from_layer=4000&to_layer=4100`` 只返回该闭区间
    （1-based 层号），大产物在窄屏 / 低带宽场景可分片拉取；缺省时返回
    全量，旧客户端行为不变。
    """
    artifact = await db.get(MergedArtifact, artifact_id)
    if artifact is None:
        raise HTTPException(status_code=404, detail="产物不存在")

    # T2-5：source_3mf 存上传目录、合盘产物存输出目录，经 _artifact_path 统一定位
    path = _artifact_path(artifact)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="产物文件已不存在")
    try:
        file_stat = path.stat()
    except OSError as exc:
        raise HTTPException(status_code=404, detail="产物文件已不存在") from exc

    # 缓存键带上结构版本 + mtime_ns + size：结构升级或同名覆盖（重新合盘 /
    # 重新登记）后自然失效，不会新旧混存
    cache_key = (
        f"v{_LAYER_SCHEMA_VERSION}:{artifact.file_name}:"
        f"{file_stat.st_mtime_ns}:{file_stat.st_size}"
    )
    cached = _LAYER_CACHE.get(cache_key)
    if cached is None:
        try:
            cached = await asyncio.to_thread(_build_layer_payload, path)
        except Exception as exc:  # noqa: BLE001 - 解析失败原因需要原样透出
            raise HTTPException(status_code=422, detail=f"解析 G-code 失败：{exc}") from exc

        _LAYER_CACHE.put(cache_key, cached)

    return {"file_name": artifact.file_name, **_slice_layer_payload(cached, from_layer, to_layer)}


#: 风险检查缓存（T4-4b）：短 TTL 兜底「同名产物文件被覆盖重算」的窗口，
#: 容量 / TTL 可由环境变量覆盖；设为 0 完全禁用（每次重新解析 3MF）。
_RISK_CACHE = LRUCache(
    env_int("RISK_CACHE_SIZE", 8),
    ttl_s=env_float("RISK_CACHE_TTL_S", 60.0),
)


def _build_artifact_risk_payload(path: Path) -> dict:
    """产物 → 风险检查报告（阻塞，调用方负责放线程池）。"""
    return build_risk_payload(path)


@router.get("/artifacts/{artifact_id}/checks")
async def get_artifact_checks(artifact_id: UUID, db: AsyncSession = Depends(get_db)) -> dict:
    """返回产物的打印前风险检查（T4-4，启发式，仅供参考）。

    对产物 3MF 的网格几何与切片元数据做启发式检查（贴床面积 / 薄壁 /
    高窄比 / 构建体积 / 耗材×热床温度 / 切片器警告），按盘分组返回。
    KIND_MERGED 产物按其盘数逐盘返回；source_3mf 通常为单盘。
    结果为启发式提示而非切片仿真结论，前端必须保留 ``note`` 的免责语义。
    """
    artifact = await db.get(MergedArtifact, artifact_id)
    if artifact is None:
        raise HTTPException(status_code=404, detail="产物不存在")

    path = _artifact_path(artifact)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="产物文件已不存在")

    # 缓存键带 mtime_ns：同名覆盖（重新合盘 / 重新登记）后自然失效
    cache_key = f"v{RISK_SCHEMA_VERSION}:{artifact.file_name}:{path.stat().st_mtime_ns}"
    cached = _RISK_CACHE.get(cache_key)
    if cached is None:
        try:
            cached = await asyncio.to_thread(_build_artifact_risk_payload, path)
        except Exception as exc:  # noqa: BLE001 - 解析失败原因需要原样透出
            raise HTTPException(status_code=422, detail=f"3MF 解析失败：{exc}") from exc
        _RISK_CACHE.put(cache_key, cached)

    return {
        "artifact_id": str(artifact_id),
        "kind": _artifact_kind(artifact),
        **cached,
    }


def _md5_of(path: Path) -> str:
    """流式计算文件 MD5（大文件不能整体读进内存）。"""
    digest = hashlib.md5()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _analyze_source_3mf(path: Path) -> tuple[dict, dict]:
    """校验普通单盘 3MF 并提取登记元数据（阻塞，调用方放线程池）。

    :returns: ``(层索引 payload, 登记元数据)``；元数据含 ``plate_index`` /
        ``total_time_s`` / ``total_weight_g`` / ``filaments`` / ``md5``。

    :raises ValueError: 不是合法 Bambu 3MF（缺模型树 / 缺盘 G-code），
        由调用方统一映射为 422。
    """
    # 1) 合法 Bambu 3MF：模型树可解析（geometry 端点同样依赖它）
    try:
        project = parse_3mf_project(path)
    except ThreeMFParseError as exc:
        raise ValueError(str(exc)) from exc

    # 2) 层索引：必须有盘 G-code（普通 3MF 的 plate_changes 为空、plate_count=1）
    payload = _build_layer_payload(path)

    plate_index = payload.get("plate_index") or 1
    plate = next((p for p in project.plates if p.index == plate_index), None)
    slice_info = plate.slice_info if plate else None
    header = plate.gcode_header if plate else None

    # 精确切片用量（slice_info 口径，与合盘产物 filaments_json 结构对齐）
    filaments = [
        {
            "slot": usage.filament_id,
            "type": usage.type,
            "color": usage.color,
            "total_used_g": usage.used_g,
            "total_used_m": usage.used_m,
            "plates": [plate_index],
            "usage_source": SOURCE_EXACT,
        }
        for usage in (slice_info.filaments if slice_info else ())
    ]
    meta = {
        "plate_index": plate_index,
        # 时长 / 重量：G-code 头部优先，缺了退 slice_info；都没有就如实留空
        "total_time_s": (
            header.total_estimated_time_seconds
            if header and header.total_estimated_time_seconds is not None
            else (slice_info.prediction_seconds if slice_info else None)
        ),
        "total_weight_g": (
            slice_info.weight_g
            if slice_info and slice_info.weight_g is not None
            else (header.total_filament_weight_g if header else None)
        ),
        "filaments": filaments,
        "md5": _md5_of(path),
    }
    return payload, meta


async def _persist_source_3mf(
    db: AsyncSession,
    *,
    target: Path,
    original: str,
    size: int,
    payload: dict,
    meta: dict,
    extra_options: dict[str, Any] | None = None,
) -> MergedArtifact:
    """source_3mf 登记的落库部分（T2-5 与 T4-2 from-printer 共用）。

    同名记录允许覆盖：重新登记时重置下发状态并使层索引缓存失效。
    """
    file_name = target.name
    now = datetime.now(timezone.utc)

    artifact = (
        await db.execute(select(MergedArtifact).where(MergedArtifact.file_name == file_name))
    ).scalar_one_or_none()
    if artifact is None:
        artifact = MergedArtifact(file_name=file_name, file_path=str(target), created_at=now)
        db.add(artifact)

    artifact.file_path = str(target)
    artifact.file_size = size
    artifact.md5 = meta["md5"]
    artifact.plate_count = payload.get("plate_count") or 1
    artifact.total_time_s = meta["total_time_s"]
    artifact.total_weight_g = meta["total_weight_g"]
    artifact.filaments_json = meta["filaments"]
    artifact.sources_json = [
        {
            "name": original,
            "plate": meta["plate_index"],
            "time_s": meta["total_time_s"],
            "weight_g": meta["total_weight_g"],
        }
    ]
    options: dict[str, Any] = {
        "kind": KIND_SOURCE_3MF,
        # 登记时解析到的层数快照（产物管理页展示用，避免列表页现解析）
        "layer_count": payload.get("count") or 0,
    }
    if extra_options:
        options.update(extra_options)
    artifact.options_json = options
    artifact.status = "draft"
    artifact.printer_id = None
    artifact.job_id = None
    artifact.dispatched_at = None
    artifact.updated_at = now

    await db.commit()
    # 层索引缓存无需失效：文件名带 uuid 前缀，同名记录不会对应不同文件内容
    return artifact


def _source_3mf_response(payload: dict, artifact: MergedArtifact) -> dict:
    """登记结果的统一响应体（含层数快照与层索引/几何入口）。"""
    return {
        **_artifact_to_dict(artifact),
        "layer_count": payload.get("count") or 0,
        "layers_url": f"/plate-merger/artifacts/{artifact.id}/layers",
        "geometry_url": f"/plate-merger/artifacts/{artifact.id}/geometry",
    }


@router.post("/artifacts")
async def register_source_3mf(
    file: UploadFile = File(...), db: AsyncSession = Depends(get_db)
) -> dict:
    """登记普通单盘切片 3MF（kind=source_3mf）为产物，侂数字孪生预览（T2-5）。

    与合盘产物的差别：文件不经合盘管线，原样保存在上传目录（``file_path``
    指向上传文件），产物记录复用 ``merged_artifacts`` 表，种类记在
    ``options_json.kind``（不新增列，读侧推断）。登记时立即解析层索引，
    校验这是含盘 G-code 的合法 Bambu 3MF；不是 3MF / 缺模型树 /
    缺盘 G-code 一律 422。层索引、几何随 ``GET .../layers`` /
    ``GET .../geometry`` 走同一通路（普通 3MF 的 ``plate_changes`` 为空、
    ``plate_count = 1``）。

    T4-2 已实现：从打印机拉取走 ``POST /artifacts/from-printer``，
    调用同一登记逻辑（``_persist_source_3mf`` + ``_analyze_source_3mf``）。
    """
    original = Path(file.filename or "").name
    if not original.lower().endswith(".3mf"):
        raise HTTPException(status_code=400, detail="只接受 .3mf 文件")

    _UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = re.sub(r"[^\w.\-]", "_", original)
    target = _UPLOAD_DIR / f"{uuid4().hex[:8]}-{safe_name}"

    size = 0
    try:
        with target.open("wb") as handle:
            while chunk := await file.read(1 << 20):
                size += len(chunk)
                if size > _MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="文件超过 512MB 上限")
                handle.write(chunk)
    except HTTPException:
        target.unlink(missing_ok=True)
        raise
    finally:
        await file.close()

    # 解析失败（非 3MF / 损坏 / 无盘 G-code）→ 删除残留文件并返回 422
    try:
        payload, meta = await asyncio.to_thread(_analyze_source_3mf, target)
    except HTTPException:
        target.unlink(missing_ok=True)
        raise
    except Exception as exc:  # noqa: BLE001 - 解析失败原因需要原样透出
        target.unlink(missing_ok=True)
        raise HTTPException(status_code=422, detail=f"3MF 解析失败：{exc}") from exc

    artifact = await _persist_source_3mf(
        db, target=target, original=original, size=size, payload=payload, meta=meta
    )
    return _source_3mf_response(payload, artifact)


class FromPrinterIn(BaseModel):
    """从打印机登记作业文件（T4-2c）的请求体。

    ``path`` 缺省时自动取打印机 ``cache/`` 目录下最新的 ``.3mf``
    （A1 系列的当前作业文件在 cache/）。
    """

    printer_id: UUID = Field(description="打印机 ID")
    path: str | None = Field(
        default=None,
        description="打印机上的 3MF 路径（白名单内相对路径）；缺省自动取 cache/ 下最新 .3mf",
    )


def _latest_cache_3mf(printer: Printer) -> str:
    """在打印机 ``cache/`` 里找最新的 ``.3mf``（阻塞侧）。

    :raises HTTPException: 打印机上没有 .3mf → 404；FTPS 失败 → 502（在
        端点层统一映射）。
    """
    with pf.PrinterFilesClient(printer) as client:
        entries = client.list_dir("cache")
    candidates = [
        e
        for e in entries
        if e.get("type") != "dir" and str(e.get("name", "")).lower().endswith(".3mf")
    ]
    if not candidates:
        raise pf.PrinterFilesError("not_found", "打印机 cache 目录下没有 .3mf 文件")
    newest = max(candidates, key=lambda e: (e.get("mtime") or 0, e.get("size") or 0))
    return f"cache/{newest['name']}"


def _from_printer_file_name(printer_id: UUID, rel: str) -> str:
    """同一 ``printer_id + printer_path`` 的稳定产物名（T7-2 幂等键）。"""
    original = rel.rsplit("/", 1)[-1]
    safe_name = re.sub(r"[^\w.\-]", "_", original)
    digest = hashlib.sha256(f"{printer_id}:{rel}".encode("utf-8")).hexdigest()[:12]
    return f"{digest}-{safe_name}"


def _printer_source_matches(
    artifact: MergedArtifact,
    *,
    printer_id: UUID,
    rel: str,
    remote_stat: dict[str, Any],
) -> bool:
    """判断既有产物是否仍对应打印机上同一路径、同一版本的文件。"""
    if not Path(artifact.file_path).is_file():
        return False
    options = artifact.options_json if isinstance(artifact.options_json, dict) else {}
    source = options.get("source") if isinstance(options.get("source"), dict) else {}
    if source.get("printer_id") != str(printer_id) or source.get("printer_path") != rel:
        return False

    stored_size = source.get("size")
    remote_size = remote_stat.get("size")
    if not isinstance(stored_size, int) or not isinstance(remote_size, int):
        return False
    if stored_size != remote_size:
        return False

    stored_mtime = source.get("mtime")
    remote_mtime = remote_stat.get("mtime")
    if remote_mtime is not None and stored_mtime is not None:
        try:
            return abs(float(stored_mtime) - float(remote_mtime)) < 1e-6
        except (TypeError, ValueError):
            return False
    # 设备不支持 MDTM/MLSD 修改时间时，同路径 + 同大小作为 best-effort 幂等依据
    return True


def _download_printer_3mf(
    printer: Printer,
    rel: str,
    target: Path,
    existing: MergedArtifact | None = None,
) -> tuple[int, dict[str, Any], bool]:
    """FTPS 下载打印机上的 3MF 到临时文件（阻塞侧）。

    同一连接里先取远端元数据；若 ``existing`` 对应同一路径且大小/修改时间
    未变则直接复用并返回 ``(0, stat, True)``，不下载。

    :returns: ``(下载字节数, 远端 stat, 是否复用)``；失败时由端点层清理
        ``target``。
    """
    with pf.printer_file_lock(str(printer.id)):
        with pf.PrinterFilesClient(printer) as client:
            remote_stat = client.stat_file(rel)
            if existing is not None and _printer_source_matches(
                existing, printer_id=printer.id, rel=rel, remote_stat=remote_stat
            ):
                return 0, remote_stat, True
            with target.open("wb") as handle:
                client.download(rel, dest=handle)
    return target.stat().st_size, remote_stat, False


@router.post("/artifacts/from-printer")
async def register_from_printer(
    payload: FromPrinterIn, db: AsyncSession = Depends(get_db)
) -> dict:
    """从打印机拉取作业 3MF 并登记为 source_3mf（T4-2c，FTP 联动）。

    只读下载 + 登记的**非破坏性**操作，不走两阶段确认；但路径同样受
    FTPS 白名单约束（cache / model / timelapse），下载大小受
    ``FILE_DOWNLOAD_MAX_MB`` 限制（超限 413）。请求体 ``path`` 缺省时自动
    取 ``cache/`` 下最新的 ``.3mf``。损坏的 3MF → 422（残留文件清理）；
    凭据（LAN Access Code）不进日志。
    """
    printer = await db.get(Printer, payload.printer_id)
    if not printer:
        raise HTTPException(status_code=404, detail="printer not found")

    if payload.path:
        try:
            rel = pf.normalize_rel_path(payload.path)
        except pf.PrinterFilesError as exc:
            raise HTTPException(status_code=400, detail=exc.message) from exc
        if not rel.lower().endswith(".3mf"):
            raise HTTPException(status_code=400, detail="只接受 .3mf 文件")
    else:
        try:
            rel = await asyncio.to_thread(_latest_cache_3mf, printer)
        except pf.PrinterFilesError as exc:
            raise HTTPException(
                status_code=404 if exc.reason == "not_found" else 502, detail=exc.message
            ) from exc

    original = rel.rsplit("/", 1)[-1]
    _UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    file_name = _from_printer_file_name(printer.id, rel)
    target = _UPLOAD_DIR / file_name
    existing = (
        await db.execute(select(MergedArtifact).where(MergedArtifact.file_name == file_name))
    ).scalar_one_or_none()
    temp_target = _UPLOAD_DIR / f".{uuid4().hex}.tmp"

    # 下载（FTPS 失败 → 502/404/413，见 _map）；失败不留残留文件
    try:
        size, remote_stat, reused = await asyncio.to_thread(
            _download_printer_3mf, printer, rel, temp_target, existing
        )
    except pf.PrinterFilesError as exc:
        temp_target.unlink(missing_ok=True)
        status = {"path": 400, "not_found": 404, "size": 413}.get(exc.reason, 502)
        raise HTTPException(status_code=status, detail=exc.message) from exc
    except Exception:  # noqa: BLE001 - 兜底清理
        temp_target.unlink(missing_ok=True)
        raise

    if reused and existing is not None:
        options = existing.options_json if isinstance(existing.options_json, dict) else {}
        result = _source_3mf_response(
            {"count": int(options.get("layer_count") or 0)}, existing
        )
        result["printer_path"] = rel
        result["reused"] = True
        return result

    # 解析失败（非 3MF / 损坏 / 无盘 G-code）→ 删除残留文件并返回 422
    try:
        analyzed = await asyncio.to_thread(_analyze_source_3mf, temp_target)
    except Exception as exc:  # noqa: BLE001 - 解析失败原因需要原样透出
        temp_target.unlink(missing_ok=True)
        raise HTTPException(status_code=422, detail=f"3MF 解析失败：{exc}") from exc
    payload_layers, meta = analyzed
    temp_target.replace(target)

    artifact = await _persist_source_3mf(
        db,
        target=target,
        original=original,
        size=size,
        payload=payload_layers,
        meta=meta,
        extra_options={
            "source": {
                "type": "printer",
                "printer_id": str(printer.id),
                "printer_path": rel,
                "size": int(size),
                "mtime": remote_stat.get("mtime"),
                "md5": meta["md5"],
            }
        },
    )
    result = _source_3mf_response(payload_layers, artifact)
    result["printer_path"] = rel
    result["reused"] = False
    return result


# --------------------------------------------------------------- 切片集成（T4-5b）
@router.get("/slicer/status")
def get_slicer_status() -> dict:
    """Bambu Studio CLI 可用性（T4-5b，无副作用）。

    返回 ``{available, path, version, message}``；``available=false`` 时
    ``message`` 为中文安装提示（``BAMBU_STUDIO_CLI`` / 常见安装路径 / PATH）。
    版本探测失败不影响 ``available=true``（version 为 None）。
    """
    return slicer_service.slicer_status()


@router.post("/artifacts/{artifact_id}/slice")
async def slice_artifact(
    artifact_id: UUID,
    plate: int | None = Query(default=None, ge=1, description="盘号（1-based），缺省第 1 盘"),
    register: bool = Query(default=False, description="切片成功后把输出 3MF 登记为新产物"),
    timeout_s: int | None = Query(default=None, ge=1, le=3600, description="覆盖切片超时秒数"),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """对已登记产物用本机 Bambu Studio CLI 切指定盘（T4-5b）。

    输出 ``.gcode.3mf`` 落在产物输出目录，用 T2-1 解析出切片摘要返回
    （预计耗时 / 克重 / 层数 / 换料次数 / 耗材 / 警告）。长任务同步等待。

    错误映射：CLI 未找到 → 503（中文安装提示）；切片失败 / 超时 → 502
    （含 CLI stderr 摘要，截断）；已有切片任务进行中 → 409（进程内全局
    锁，同一时刻只允许 1 个切片任务；多进程部署不互斥）。

    ``register=true``：切片成功后把输出 3MF 也登记为新 artifact
    （kind=source_3mf，复用 ``_persist_source_3mf``）；登记失败不影响
    切片结果本身（``registered=false`` + 原因）。
    """
    artifact = await db.get(MergedArtifact, artifact_id)
    if artifact is None:
        raise HTTPException(status_code=404, detail="产物不存在")
    path = _artifact_path(artifact)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="产物文件已不存在")

    plate_index = plate or 1
    if not slicer_service.SLICER_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="已有切片任务进行中，请稍后再试")
    try:
        try:
            result = await asyncio.to_thread(
                slicer_service.slice_file,
                path,
                plate_index,
                out_dir=_OUTPUT_DIR,
                timeout_s=float(timeout_s) if timeout_s else None,
            )
        except slicer_service.SlicerError as exc:
            # cli_not_found → 503；其余（failed / timeout / output_missing /
            # parse_failed / input_missing）→ 502，detail 带 CLI stderr 摘要
            status = 503 if exc.reason == "cli_not_found" else 502
            raise HTTPException(status_code=status, detail=exc.message) from exc
    finally:
        slicer_service.SLICER_LOCK.release()

    output = Path(result["output_path"])
    response: dict = {
        "artifact_id": str(artifact_id),
        "file_name": artifact.file_name,
        "kind": _artifact_kind(artifact),
        "plate": result["plate_index"],
        "elapsed_s": result["elapsed_s"],
        "slicer_version": result["slicer_version"],
        "output": output.name,
        "output_size": output.stat().st_size,
        "plate_summary": result["plate"],
        "stdout": result["stdout"],
        "stderr": result["stderr"],
        "registered": False,
    }

    if register:
        try:
            payload_layers, meta = await asyncio.to_thread(_analyze_source_3mf, output)
        except Exception as exc:  # noqa: BLE001 - 登记失败不回滚已成功的切片
            response["registered"] = False
            response["register_error"] = f"切片产物解析失败：{exc}"
        else:
            sliced = await _persist_source_3mf(
                db, target=output, original=artifact.file_name, size=output.stat().st_size,
                payload=payload_layers, meta=meta,
            )
            # 记录来源：这份 source_3mf 是对另一个产物的切片输出
            sliced.options_json = {**sliced.options_json, "sliced_from": str(artifact_id)}
            sliced.updated_at = datetime.now(timezone.utc)
            await db.commit()
            response["registered"] = True
            response["registered_artifact"] = _source_3mf_response(payload_layers, sliced)

    return response


@router.get("/outputs")
async def list_outputs(db: AsyncSession = Depends(get_db)) -> list[dict]:
    """列出磁盘上的产物文件；有对应记录时附带 ``artifact`` 元数据。"""
    if not _OUTPUT_DIR.is_dir():
        return []

    rows = (await db.execute(select(MergedArtifact))).scalars().all()
    by_name = {item.file_name: item for item in rows}

    entries: list[dict] = []
    for path in _OUTPUT_DIR.iterdir():
        if not path.is_file() or path.suffix.lower() != ".3mf":
            continue
        stat = path.stat()
        entry: dict = {"name": path.name, "size": stat.st_size, "mtime": stat.st_mtime}
        artifact = by_name.get(path.name)
        if artifact is not None:
            entry["artifact"] = _artifact_to_dict(artifact)
        entries.append(entry)

    entries.sort(key=lambda item: item["mtime"], reverse=True)
    for item in entries:
        item["download_url"] = f"/plate-merger/download/{item['name']}"
    return entries


@router.delete("/outputs/{name}")
def delete_output(name: str) -> dict:
    """删除一个产物文件。"""
    if name in {"", ".", ".."} or "/" in name or "\\" in name:
        raise HTTPException(status_code=400, detail="非法文件名")

    target = _OUTPUT_DIR / name
    if not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    target.unlink()
    return {"deleted": name}


@router.get("/presets")
def get_presets() -> list[dict]:
    """列出内置换盘码预设。"""
    return [
        {
            "id": preset.preset_id,
            "name": preset.name,
            "machine": preset.machine,
            "approach_mode": preset.approach_mode.value,
            "y_limit": preset.y_limit,
        }
        for preset in list_presets()
    ]


@router.post("/presets/{preset_id}/render")
def render_preset(preset_id: str) -> dict:
    """渲染换盘码，返回 G-code 与时长估算。"""
    try:
        preset = get_preset(preset_id)
    except PlateMergerError as exc:
        raise _fail(exc) from exc

    issues = validate_params(preset)
    if issues:
        raise HTTPException(status_code=422, detail={"issues": issues})
    return {"gcode": render_swap_code(preset), "duration_s": estimate_duration_s(preset)}


@router.get("/presets/{preset_id}/params")
def preset_params(preset_id: str) -> dict:
    """返回预设的可编辑参数与当前值，供前端渲染参数面板。

    只暴露「数值与开关」——动作顺序由渲染器固定、不开放编辑，
    因为顺序本身即机械语义，改错会撞机。
    """
    try:
        preset = get_preset(preset_id)
    except PlateMergerError as exc:
        raise _fail(exc) from exc

    editable = []
    for key, label in EDITABLE_FIELDS.items():
        value = getattr(preset, key)
        if isinstance(value, bool):
            kind = "bool"
        elif isinstance(value, float):
            kind = "float"
        else:
            kind = "int"
        editable.append({"key": key, "label": label, "value": value, "type": kind})

    return {
        "preset_id": preset.preset_id,
        "name": preset.name,
        "machine": preset.machine,
        "approach_mode": preset.approach_mode.value,
        "y_limit": preset.y_limit,
        "editable": editable,
        "note": "换盘动作顺序不可编辑；这些参数只影响停留时间、行程与推盘方式。",
    }


@router.post("/analyze")
def analyze(payload: AnalyzeIn) -> dict:
    """统计盘数、时长与耗材（不生成文件）。"""
    infos = _load_plate_infos(payload.items)
    plan = build_plan(infos)
    return {
        "plates": [
            {
                "index": info.index,
                "prediction_s": info.prediction_s,
                "weight_g": info.weight_g,
                "client_version": info.client_version,
                # T2-3：analyze 的盘信息一律来自源 3MF 的 slice_info（精确口径）
                "usage_source": SOURCE_EXACT,
                "filaments": [
                    {
                        "slot": ref.slot,
                        "type": ref.type,
                        "color": ref.color,
                        "used_g": ref.used_g,
                        "used_m": ref.used_m,
                        "tray_info_idx": ref.tray_info_idx,
                        "usage_source": SOURCE_EXACT,
                    }
                    for ref in info.filaments
                ],
            }
            for info in infos
        ],
        "totals": {
            "plates": len(infos),
            "time_s": sum(info.prediction_s or 0 for info in infos),
            "weight_g": round(sum(info.weight_g or 0.0 for info in infos), 2),
        },
        "filaments": [
            {
                "slot": item.slot,
                "type": item.type,
                "color": item.color,
                "total_used_g": item.total_used_g,
                "total_used_m": item.total_used_m,
                "plates": list(item.plate_indexes),
                "usage_source": SOURCE_EXACT,
            }
            for item in plan.filaments
        ],
        "warnings": [{"code": w.code, "message": w.message} for w in plan.warnings],
    }


@router.post("/merge")
async def merge_endpoint(payload: MergeIn, db: AsyncSession = Depends(get_db)) -> dict:
    """执行合盘，产物写入临时目录，并登记到 ``merged_artifacts``。

    登记是「产物 → 下发 → 任务 → 扣料」链路的起点：没有这条记录，
    系统只知道磁盘上多了个文件，不知道它是一次生产。
    """
    # 先读元数据：既用于全局槽位统计，也用于写产物记录
    infos = _load_plate_infos(payload.items)

    try:
        requests = [
            MergeRequest(source=_require_3mf(item.path), plate_index=item.plate)
            for item in payload.items
        ]
        options = MergeOptions(
            swap_params=resolve_preset(payload.preset, payload.swap_overrides),
            start_end_policy=StartEndPolicy(payload.policy),
            plate_display=PlateDisplay(payload.plate_display),
            pre_change_sound=AudioMode(payload.pre_sound),
            post_change_sound=AudioMode(payload.post_sound),
            pre_custom_notes=tuple(payload.pre_custom_notes) if payload.pre_custom_notes else None,
            post_custom_notes=tuple(payload.post_custom_notes) if payload.post_custom_notes else None,
            hotbed_cooldown_c=payload.cooldown,
            wait_after_swap_s=payload.wait_s,
            output_name=payload.output_name,
        )
        _OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        output = _OUTPUT_DIR / (payload.output_name or "merged.gcode.3mf")
        # 合盘是 CPU 密集操作：放线程池，避免阻塞事件循环
        result = await asyncio.to_thread(merge_packages, requests, options=options, output=output)
    except PlateMergerError as exc:
        raise _fail(exc) from exc

    plan = build_plan(infos)
    filaments = [
        {
            "slot": item.slot,
            "type": item.type,
            "color": item.color,
            "total_used_g": item.total_used_g,
            "total_used_m": item.total_used_m,
            "plates": list(item.plate_indexes),
        }
        for item in plan.filaments
    ]
    sources = [
        {
            "name": Path(item.path).name,
            "plate": item.plate,
            "time_s": info.prediction_s,
            "weight_g": info.weight_g,
        }
        for item, info in zip(payload.items, infos)
    ]

    # T2-3：用 T2-1 解析器提取各源盘的精确切片用量（per-filament used_g/used_m、
    # weight、prediction、pause_count、G-code 头部总量），持久化到产物记录；
    # 无 slice_info / 解析失败时如实标记 estimated（数字不在合盘侧臆造）。
    usage_by_position = await asyncio.to_thread(
        _extract_exact_usages, payload.items
    )
    exact_positions: set[int] = set()
    for position, entry in enumerate(sources, start=1):
        usage = usage_by_position.get(position)
        if usage is None:
            fallback = estimated_usage_fallback(
                name=entry["name"], plate_index=entry["plate"]
            )
            entry.update(
                {
                    "usage_source": SOURCE_ESTIMATED,
                    "pause_count": None,
                    "filaments": fallback["filaments"],
                    "gcode_totals": None,
                }
            )
            continue
        exact_positions.add(position)
        entry.update(
            {
                "usage_source": SOURCE_EXACT,
                "pause_count": usage["pause_count"],
                "filaments": usage["filaments"],
                "gcode_totals": usage["gcode_totals"],
            }
        )

    # 全局槽位的来源：其引用的所有盘都有精确数据才算 exact
    for entry in filaments:
        plates = entry.get("plates") or []
        entry["usage_source"] = (
            SOURCE_EXACT
            if plates and all(int(p) in exact_positions for p in plates)
            else SOURCE_ESTIMATED
        )

    file_name = result.output_path.name
    now = datetime.now(timezone.utc)

    # 同名产物允许覆盖：复用记录并重置下发状态
    artifact = (
        await db.execute(select(MergedArtifact).where(MergedArtifact.file_name == file_name))
    ).scalar_one_or_none()
    if artifact is None:
        artifact = MergedArtifact(file_name=file_name, file_path=str(result.output_path), created_at=now)
        db.add(artifact)

    artifact.file_path = str(result.output_path)
    artifact.file_size = result.output_path.stat().st_size
    artifact.md5 = result.md5
    artifact.plate_count = result.plate_count
    artifact.total_time_s = result.total_time_s
    artifact.total_weight_g = result.total_weight_g
    artifact.filaments_json = filaments
    artifact.sources_json = sources
    artifact.options_json = {
        "preset": payload.preset,
        "policy": payload.policy,
        "plate_display": payload.plate_display,
        "pre_sound": payload.pre_sound,
        "post_sound": payload.post_sound,
        "cooldown": payload.cooldown,
        "wait_s": payload.wait_s,
    }
    artifact.status = "draft"
    artifact.printer_id = None
    artifact.job_id = None
    artifact.dispatched_at = None
    artifact.updated_at = now

    await db.commit()

    return {
        "artifact_id": str(artifact.id),
        "output": file_name,
        "plate_count": result.plate_count,
        "gcode_bytes": result.gcode_bytes,
        "total_time_s": result.total_time_s,
        "total_weight_g": result.total_weight_g,
        # T2-3：全部源盘都有精确切片数据 → exact，否则 estimated
        "usage_source": (
            SOURCE_EXACT if payload.items and len(exact_positions) == len(payload.items) else SOURCE_ESTIMATED
        ),
        "md5": result.md5,
        # T4-5c：本机 CLI 可用 → 前端可对产物继续切片
        "sliceable": _slicer_available(),
        "warnings": [{"code": w.code, "message": w.message} for w in result.warnings],
    }


@router.get("/download/{name}")
def download(name: str) -> FileResponse:
    """下载合盘产物；只接受纯文件名。"""
    if name in {"", ".", ".."} or "/" in name or "\\" in name:
        raise HTTPException(status_code=400, detail="非法文件名")

    target = _OUTPUT_DIR / name
    if not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return FileResponse(target, filename=name, media_type="application/octet-stream")


@router.post("/probe")
def probe_endpoint(payload: ProbeIn) -> dict:
    """探测切片产物的结构指纹。"""
    return probe(_require_3mf(payload.path)).to_dict()


@router.post("/probe/diff")
def probe_diff(payload: DiffIn) -> dict:
    """比较两份切片的指纹差异。"""
    changes = fingerprint_diff(probe(_require_3mf(payload.base)), probe(_require_3mf(payload.current)))
    return {"changes": list(changes)}


async def _placeholder_from_printer(
    db: AsyncSession, printer_id: str
) -> tuple[tuple[str, str] | None, str | None]:
    """从打印机最新上报里取当前槽位耗材，返回 ``((类型, 颜色), 失败原因)``。

    槽位选择：优先 ``tray_now`` 指向的槽；它无效（255/外挂/空）时退到
    第一个有类型定义的槽。取不到就返回原因，由调用方降级为空占位。
    """
    try:
        pid = UUID(printer_id)
    except (ValueError, TypeError):
        return None, "打印机 ID 无效"

    row = (
        await db.execute(
            select(NormalizedEvent)
            .where(NormalizedEvent.printer_id == pid)
            .order_by(NormalizedEvent.occurred_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        return None, "该打印机暂无上报数据"

    data = row.data_json or {}
    trays = [t for t in (data.get("ams_trays") or []) if isinstance(t, dict)]
    if not trays:
        return None, "上报中没有耗材信息（可能未装 AMS）"

    tray_now = data.get("tray_now")
    chosen = None
    if isinstance(tray_now, int) and 0 <= tray_now < len(trays):
        chosen = trays[tray_now]
    if chosen is None or not chosen.get("type"):
        chosen = next((t for t in trays if t.get("type")), None)
    if chosen is None:
        return None, "上报的槽位都没有耗材类型"

    filament_type = str(chosen.get("type") or "").upper()
    raw_color = str(chosen.get("color") or "").strip().replace("#", "")
    color = f"#{raw_color[:6]}" if len(raw_color) >= 6 else ""
    return (filament_type, color), None


@router.post("/test-file")
async def test_file_endpoint(
    payload: TestFileIn, db: AsyncSession = Depends(get_db)
) -> dict:
    """生成不加热、不耗料的换盘测试文件（每次换盘后等待 → 播放滴滴滴）。

    占位耗材：手动指定 > 打印机当前槽位 > 空占位（Studio 会提示耗材不一致，
    但可直接继续，测试文件本身不加热不出料）。
    """
    placeholder: tuple[str, str] | None = None
    source = "none"
    note: str | None = None

    if payload.filament_type:
        placeholder = (payload.filament_type.strip().upper(), "")
        source = "manual"
    elif payload.printer_id:
        placeholder, note = await _placeholder_from_printer(db, payload.printer_id)
        source = "printer" if placeholder else "none"

    try:
        options = MergeOptions(
            swap_params=get_preset(payload.preset),
            post_change_sound=AudioMode.SHORT,
            wait_after_swap_s=payload.wait_s,
            plate_display=PlateDisplay.M117,
        )
        _OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        if payload.template:
            template = _require_3mf(payload.template)
        else:
            template = _TEMPLATE_FILE
        path = build_tool_file(
            template,
            cycles=payload.cycles,
            options=options,
            output=_OUTPUT_DIR / f"swap-test-{payload.cycles}p.gcode.3mf",
            placeholder_filament=placeholder,
        )
    except PlateMergerError as exc:
        raise _fail(exc) from exc

    return {
        "output": path.name,
        "cycles": payload.cycles,
        "size": path.stat().st_size,
        "placeholder_source": source,
        "placeholder": {"type": placeholder[0], "color": placeholder[1]} if placeholder else None,
        "note": note,
    }


@router.post("/plan")
def plan_endpoint(payload: PlanIn) -> dict:
    """自动分盘排产。"""
    jobs = [
        PlateJob(
            name=item.name,
            minutes=item.minutes,
            filament=tuple((item.filament + ["", "", ""])[:3]),
        )
        for item in payload.jobs
    ]
    try:
        result = plan_plates(jobs, max_minutes=payload.max_minutes, max_plates=payload.max_plates)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return {
        "plates": [
            {
                "index": plate.index,
                "minutes": plate.minutes,
                "count": plate.count,
                "filament": list(plate.filament) if plate.filament else None,
                "jobs": [{"name": job.name, "minutes": job.minutes} for job in plate.jobs],
            }
            for plate in result.plates
        ],
        "total_minutes": result.total_minutes,
        "warnings": [{"code": w.code, "message": w.message} for w in result.warnings],
    }


async def _mark_dispatched(db: AsyncSession, payload: DispatchIn, path: Path) -> None:
    """下发成功后更新产物记录；失败不影响下发结果返回。"""
    try:
        artifact = None
        if payload.artifact_id:
            try:
                artifact = await db.get(MergedArtifact, UUID(payload.artifact_id))
            except (ValueError, TypeError):
                artifact = None
        if artifact is None:
            artifact = (
                await db.execute(
                    select(MergedArtifact).where(MergedArtifact.file_name == path.name)
                )
            ).scalar_one_or_none()
        if artifact is None:
            return

        printer = (
            await db.execute(select(Printer).where(Printer.serial == payload.serial))
        ).scalar_one_or_none()

        now = datetime.now(timezone.utc)
        artifact.status = "dispatched"
        artifact.printer_id = printer.id if printer else None
        artifact.dispatched_at = now
        artifact.updated_at = now
        await db.commit()
    except Exception:
        # 记录失败不能影响「已经成功下发」这个事实
        await db.rollback()


@router.post("/dispatch")
async def dispatch_endpoint(payload: DispatchIn, db: AsyncSession = Depends(get_db)) -> dict:
    """下发打印（需要可选依赖 ``paho-mqtt``）。"""
    path = _require_3mf(payload.path)
    try:
        target = PrinterTarget(
            host=payload.host,
            access_code=payload.access_code,
            serial=payload.serial,
        )
        result = await asyncio.to_thread(
            dispatch,
            path,
            target,
            use_ams=payload.use_ams,
            ams_mapping=payload.ams_mapping,
            wait_s=payload.wait_s,
        )
    except PlateMergerError as exc:
        raise _fail(exc) from exc

    if result.accepted:
        await _mark_dispatched(db, payload, path)

    return {"accepted": result.accepted, "detail": result.detail, "remote_name": result.remote_name}
