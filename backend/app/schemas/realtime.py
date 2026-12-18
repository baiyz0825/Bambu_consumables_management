"""实时接口统一状态 schema（T1-3：实时接口新鲜度与统一返回结构）。

从 ``normalized_events.data_json``（collector ``normalize.normalize_event_from_payload``
的输出）映射出统一打印机状态 payload，供数字孪生 / 前端直读：
缺失字段一律为 ``None``，旧接口字段（realtime SSE 原有键）全部保留，向后兼容。

新鲜度三件套（所有实时接口统一携带）：
- ``read_at``：事件入库（received/created）时间，ISO 8601 UTC；
  DB 经 ``UTCDateTime`` 读出后始终是 tz-aware UTC（SQLite 存 naive-UTC，
  读出补 ``timezone.utc``；PostgreSQL 为 ``TIMESTAMPTZ``）。
- ``age_s``：``now - read_at``，浮点秒；
- ``stale``：``age_s > settings.stale_threshold_s``（默认 10s，环境变量
  ``STALE_THRESHOLD_S`` 覆盖）。无事件时 ``read_at/age_s`` 为 ``None``、
  ``stale`` 恒为 ``True``。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel

from app.core.config import settings

# ---------------------------------------------------------------------------
# 新鲜度
# ---------------------------------------------------------------------------


def compute_freshness(
    read_at: datetime | None,
    *,
    now: datetime | None = None,
    stale_threshold_s: float | None = None,
) -> tuple[str | None, float | None, bool]:
    """计算 (read_at ISO 字符串, age_s, stale)。

    - ``read_at`` naive 视为 UTC（SQLite 存储口径）；
    - ``stale_threshold_s`` 缺省取 ``settings.stale_threshold_s``；
    - 无事件（``read_at=None``）时返回 ``(None, None, True)``。
    """
    if read_at is None:
        return (None, None, True)

    now_dt = now if now is not None else datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    if read_at.tzinfo is None:
        read_at = read_at.replace(tzinfo=timezone.utc)

    threshold = (
        stale_threshold_s if stale_threshold_s is not None else settings.stale_threshold_s
    )
    age = (now_dt - read_at).total_seconds()
    return (read_at.isoformat(), round(float(age), 3), bool(age > threshold))


# ---------------------------------------------------------------------------
# 统一状态 payload
# ---------------------------------------------------------------------------


class LayerInfo(BaseModel):
    current: int | None = None
    total: int | None = None


class TempsInfo(BaseModel):
    nozzle: float | None = None
    nozzle_target: float | None = None
    bed: float | None = None
    bed_target: float | None = None
    chamber: float | None = None


class FansInfo(BaseModel):
    cooling: int | None = None
    big_fan1: int | None = None
    big_fan2: int | None = None
    heatbreak: int | None = None


class ErrorsInfo(BaseModel):
    print_error: int | None = None
    fail_reason: str | None = None


class JobInfo(BaseModel):
    gcode_file: str | None = None
    subtask_name: str | None = None
    task_id: int | str | None = None
    subtask_id: int | str | None = None
    gcode_start_time: int | None = None


class PrinterRealtimeStatus(BaseModel):
    """统一打印机实时状态（由 normalized event ``data_json`` 映射）。"""

    state: str | None = None
    job: JobInfo
    progress_percent: int | None = None
    remaining_minutes: float | None = None
    layer: LayerInfo
    temps: TempsInfo
    fans: FansInfo
    lights: dict[str, str]
    ams_trays: list[dict[str, Any]]
    active_slot: int | None = None
    skipped_objects: Any = None
    hms: list[dict[str, Any]]
    errors: ErrorsInfo
    gcode_file: str | None = None
    subtask_name: str | None = None
    stage: str | None = None
    stage_raw: Any = None
    stage_source: str | None = None
    # 新鲜度三件套
    read_at: str | None = None
    age_s: float | None = None
    stale: bool = True


def _to_float(v: object) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        fv = float(v)
        return fv if fv == fv else None  # NaN guard
    return None


def _to_int(v: object) -> int | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return None


def build_realtime_status(
    data: dict | None,
    *,
    read_at: datetime | None,
    now: datetime | None = None,
    stale_threshold_s: float | None = None,
) -> PrinterRealtimeStatus:
    """把 ``normalized_events.data_json`` 映射为统一状态 payload。

    Args:
        data: 归一化事件 ``data_json``；缺失/非 dict 时全部字段为 null。
        read_at: 事件入库时间（``created_at``，缺省回落 ``occurred_at``）。
        now: 当前时间（默认真实 UTC now，测试可注入）。
        stale_threshold_s: 新鲜度阈值（默认 ``settings.stale_threshold_s``）。
    """
    d = data if isinstance(data, dict) else {}
    read_at_iso, age_s, stale = compute_freshness(
        read_at, now=now, stale_threshold_s=stale_threshold_s
    )

    progress = _to_int(d.get("mc_percent"))
    if progress is None:
        progress = _to_int(d.get("progress"))

    return PrinterRealtimeStatus(
        state=d.get("gcode_state") if isinstance(d.get("gcode_state"), str) else None,
        job=JobInfo(
            gcode_file=d.get("gcode_file") if isinstance(d.get("gcode_file"), str) else None,
            subtask_name=d.get("subtask_name") if isinstance(d.get("subtask_name"), str) else None,
            task_id=d.get("task_id"),
            subtask_id=d.get("subtask_id"),
            gcode_start_time=_to_int(d.get("gcode_start_time")),
        ),
        progress_percent=progress,
        # mc_remaining_time 单位约等于分钟（见 docs/真机遥测字段.md）
        remaining_minutes=_to_float(d.get("mc_remaining_time")),
        layer=LayerInfo(
            current=_to_int(d.get("layer_num")),
            total=_to_int(d.get("total_layer_num")),
        ),
        temps=TempsInfo(
            nozzle=_to_float(d.get("nozzle_temper")),
            nozzle_target=_to_float(d.get("nozzle_target_temper")),
            bed=_to_float(d.get("bed_temper")),
            bed_target=_to_float(d.get("bed_target_temper")),
            chamber=_to_float(d.get("chamber_temper")),
        ),
        fans=FansInfo(
            cooling=_to_int(d.get("cooling_fan_speed")),
            big_fan1=_to_int(d.get("big_fan1_speed")),
            big_fan2=_to_int(d.get("big_fan2_speed")),
            heatbreak=_to_int(d.get("heatbreak_fan_speed")),
        ),
        lights={k: v for k, v in (d.get("lights") or {}).items()}
        if isinstance(d.get("lights"), dict)
        else {},
        ams_trays=[t for t in d.get("ams_trays") or [] if isinstance(t, dict)]
        if isinstance(d.get("ams_trays"), list)
        else [],
        active_slot=_to_int(d.get("tray_now")),
        skipped_objects=d.get("s_obj"),
        hms=[h for h in d.get("hms") or [] if isinstance(h, dict)]
        if isinstance(d.get("hms"), list)
        else [],
        errors=ErrorsInfo(
            # print_error 已按 32 位整数口径归一化；此处兜底转 int
            print_error=_to_int(d.get("print_error")),
            fail_reason=d.get("fail_reason") if isinstance(d.get("fail_reason"), str) else None,
        ),
        gcode_file=d.get("gcode_file") if isinstance(d.get("gcode_file"), str) else None,
        subtask_name=d.get("subtask_name") if isinstance(d.get("subtask_name"), str) else None,
        stage=d.get("stage") if isinstance(d.get("stage"), str) else None,
        stage_raw=d.get("stage_raw"),
        stage_source=d.get("stage_source") if isinstance(d.get("stage_source"), str) else None,
        read_at=read_at_iso,
        age_s=age_s,
        stale=stale,
    )
