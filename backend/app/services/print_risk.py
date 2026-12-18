"""打印前风险检查（T4-4，数字孪生）。

借鉴 unofficial-bambu-mcp 的 ``check_print_risks`` 思路：对模型网格与
切片元数据做**启发式**风险检查，不做切片级仿真。全部规则只回答
「值不值得在打印前留意」，不回答「能不能打成功」——所有输出文案都必须
体现这一语义（详见 :data:`RISK_NOTE`）。

检查项一览（阈值默认值，均可被环境变量覆盖）：

- ``bed_contact``  贴床面积：底面（z≈min_z）三角投影面积 / 包围盒占地面积，
   ``< 2%`` warning、``< 10%`` info（``BED_CONTACT_*_RATIO``）；
- ``brim``         贴床占比低时建议加 brim / raft（info，与上一条联动）；
- ``thin_wall``    法向近乎相反的「对向面」之间的最小垂直间距
   ``< 2×线宽``（默认线宽 0.42mm）命中；``< 1×线宽`` warning（``RISK_LINE_WIDTH``）；
- ``tall_narrow``  包围盒高 / 最小底边 ``> 8`` warning（``RISK_TALL_RATIO``）；
- ``build_volume`` 对象包围盒放不进构建体积（默认 256×256×256，可 env 覆盖）；
- ``bed_temperature`` 耗材类型 × G-code 头部热床温度粗校验（PLA/PETG/ABS 等经验区间）；
- ``filament_chamber`` ABS/ASA/PC/PA/TPU 等材料的腔体 / 速度提示（info/warning）；
- ``slicer_warning``  透传 slice_info 中切片器自带的警告。

鲁棒性约定：任何单项检查内部出错都降级为一条 ``severity=error`` 的检查项
（``geometry_error`` / ``check_error``），**不让单个检查拖垮整个报告**；
无法判定的项返回 ``ok`` 并在 ``detail.reason`` 写明「启发式未命中」。
"""

from __future__ import annotations

import bisect
import math
import os
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.threemf import parse
from app.threemf.models import MeshData, ModelObject, Plate, ThreeMFProject

#: 输出结构版本；升级字段时递增
RISK_SCHEMA_VERSION = 1

#: 全局说明文案：前端必须原样展示（「仅供参考的启发式提示」语义）
RISK_NOTE = (
    "以下提示由网格几何与切片元数据的启发式规则生成，仅供参考，"
    "不能替代切片仿真或实机验证；未命中规则不代表没有风险。"
)

# ---- severity 约定 ------------------------------------------------------------
SEV_OK = "ok"
SEV_INFO = "info"
SEV_WARNING = "warning"
SEV_ERROR = "error"

# ---- 阈值默认值（环境变量可覆盖） ----------------------------------------------

#: 喷嘴线宽默认值（薄壁判断基准，mm）
LINE_WIDTH_MM = float(os.environ.get("RISK_LINE_WIDTH", "0.42") or 0.42)
#: 高 / 最小底边超过该比值报 warning
TALL_NARROW_RATIO = float(os.environ.get("RISK_TALL_RATIO", "8") or 8)
#: 贴床面积占比：< 2% warning
BED_CONTACT_WARNING_RATIO = float(os.environ.get("BED_CONTACT_WARNING_RATIO", "0.02") or 0.02)
#: 贴床面积占比：< 10% info（建议加 brim）
BED_CONTACT_INFO_RATIO = float(os.environ.get("BED_CONTACT_INFO_RATIO", "0.10") or 0.10)
#: 薄壁比较对数上限（防止超大 mesh 把 O(邻接对) 比较拖到分钟级）
THIN_WALL_MAX_PAIRS = int(os.environ.get("RISK_THIN_WALL_MAX_PAIRS", "200000") or 200000)
#: 构建体积默认值（Bambu A1 / P1 / X1 系列通用的 256 系列；A1 mini 需 env 覆盖）
BUILD_VOLUME_XYZ = (
    float(os.environ.get("RISK_BUILD_VOLUME_X", "256") or 256),
    float(os.environ.get("RISK_BUILD_VOLUME_Y", "256") or 256),
    float(os.environ.get("RISK_BUILD_VOLUME_Z", "256") or 256),
)
#: G-code 头部扫描量（M140/M190 在 start code，通常 < 64KB）
_GCODE_HEAD_LIMIT = 256 * 1024


@dataclass(frozen=True)
class RiskCheck:
    """一条检查结果。``detail`` 放数值细节，供 UI 折叠明细与联调排查。"""

    code: str
    severity: str
    title: str
    message: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "title": self.title,
            "message": self.message,
            "detail": self.detail,
        }


def _check_error(code: str, exc: Exception) -> RiskCheck:
    """单项检查失败的兜底结果：error 项而非异常（计算失败不抛断）。"""
    return RiskCheck(
        code=code,
        severity=SEV_ERROR,
        title="检查未完成",
        message="该检查项计算失败，结果缺失；建议人工确认或稍后重试。",
        detail={"reason": f"{type(exc).__name__}: {exc}"},
    )


# --------------------------------------------------------------------------- 纯几何

def tall_narrow_ratio(height: float, min_side: float) -> float | None:
    """高 / 最小底边比值；底边非法（<= 0）返回 ``None``（启发式未命中）。"""
    if min_side is None or height is None or min_side <= 0 or height <= 0:
        return None
    return height / min_side


def bed_contact_ratio(contact_area: float, footprint_area: float) -> float | None:
    """贴床面积 / 占地面积；占地面积非法（<= 0）返回 ``None``。"""
    if footprint_area is None or footprint_area <= 0:
        return None
    return max(0.0, contact_area) / footprint_area


def _triangle_normal(p1, p2, p3) -> tuple[float, float, float] | None:
    """三角形单位法向量；退化（零面积）返回 ``None``。"""
    ux, uy, uz = p2[0] - p1[0], p2[1] - p1[1], p2[2] - p1[2]
    vx, vy, vz = p3[0] - p1[0], p3[1] - p1[1], p3[2] - p1[2]
    nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
    length = math.sqrt(nx * nx + ny * ny + nz * nz)
    if length < 1e-12:
        return None
    return (nx / length, ny / length, nz / length)


def thin_wall_min_gap(
    vertices: tuple[tuple[float, float, float], ...],
    triangles: tuple[tuple[int, int, int], ...],
    line_width: float = LINE_WIDTH_MM,
) -> tuple[float | None, bool]:
    """启发式薄壁检测：法向近乎相反的「对向面」之间的最小垂直间距。

    实现：把单位法向量量化到 0.1 精度的方向桶，桶与其反向桶配对；
    同一配对内对向面必然近乎平行，把面心投影到法向量上后，最小间距
    就是两组投影值的一维最近邻问题（二分查找，O(n log n)，不逐对比较）。
    这覆盖了真实模型里最常见的薄壁形态（薄板 / 窄肋 / 近自相交壁面），
    也避免了「共享顶点的对向面必然共面」导致的漏检。

    :returns: ``(最小间距 mm, 是否因比较对数达到上限而可能漏检)``；
        没有找到任何对向面返回 ``(None, False)`` —— 即「启发式未命中」。
    """
    if not vertices or not triangles:
        return None, False

    # 桶：量化法向 → [(面心在法向上的投影值, ...)]；同桶法向近乎平行
    buckets: dict[tuple[float, float, float], list[float]] = {}
    for a, b, c in triangles:
        if a >= len(vertices) or b >= len(vertices) or c >= len(vertices):
            continue
        p1, p2, p3 = vertices[a], vertices[b], vertices[c]
        normal = _triangle_normal(p1, p2, p3)
        if normal is None:
            continue
        key = (round(normal[0], 1), round(normal[1], 1), round(normal[2], 1))
        centroid = ((p1[0] + p2[0] + p3[0]) / 3.0, (p1[1] + p2[1] + p3[1]) / 3.0, (p1[2] + p2[2] + p3[2]) / 3.0)
        buckets.setdefault(key, []).append(
            normal[0] * centroid[0] + normal[1] * centroid[1] + normal[2] * centroid[2]
        )

    min_gap: float | None = None
    comparisons = 0
    for key, values in buckets.items():
        opposite = (-key[0], -key[1], -key[2])
        other = buckets.get(opposite)
        if not other:
            continue
        other_sorted = sorted(other)
        for a_value in values:
            pos = bisect.bisect_left(other_sorted, a_value)
            for index in (pos - 1, pos):
                if index < 0 or index >= len(other_sorted):
                    continue
                comparisons += 1
                if comparisons > THIN_WALL_MAX_PAIRS:
                    return min_gap, True
                gap = abs(a_value - other_sorted[index])
                if gap <= 1e-6:
                    continue  # 共面 / 重叠的退化面，不是薄壁
                if min_gap is None or gap < min_gap:
                    min_gap = gap
    return min_gap, False


def bbox_of(
    vertices: tuple[tuple[float, float, float], ...] | list[tuple[float, float, float]],
) -> tuple[float, float, float, float, float, float] | None:
    """顶点集合的包围盒 ``(xmin, xmax, ymin, ymax, zmin, zmax)``；空集合返回 None。"""
    if not vertices:
        return None
    xs = [v[0] for v in vertices]
    ys = [v[1] for v in vertices]
    zs = [v[2] for v in vertices]
    return (min(xs), max(xs), min(ys), max(ys), min(zs), max(zs))


def bed_contact_stats(
    vertices: tuple[tuple[float, float, float], ...],
    triangles: tuple[tuple[int, int, int], ...],
) -> tuple[float, float, int] | None:
    """底面接触面积统计。

    :returns: ``(贴床面积 mm², 包围盒占地面积 mm², 底面三角形数)``；
        无顶点 / 无三角形返回 ``None``。

    底面三角形：三个顶点 z 均 ≈ min_z（容差 = max(0.1, 1% 高度)）；
    贴床面积 = 这些三角形的 XY 投影面积之和。占地面积用包围盒，
    因为顶/底面投影会双重计入，而包围盒是「可摆放区域」的直观口径。
    """
    if not vertices or not triangles:
        return None
    zs = [v[2] for v in vertices]
    min_z, max_z = min(zs), max(zs)
    height = max_z - min_z
    eps = max(0.1, height * 0.01)
    box = bbox_of(vertices)
    assert box is not None
    footprint = max(0.0, box[1] - box[0]) * max(0.0, box[3] - box[2])
    contact = 0.0
    bottom_count = 0
    for a, b, c in triangles:
        if a >= len(vertices) or b >= len(vertices) or c >= len(vertices):
            continue
        p1, p2, p3 = vertices[a], vertices[b], vertices[c]
        if abs(p1[2] - min_z) > eps or abs(p2[2] - min_z) > eps or abs(p3[2] - min_z) > eps:
            continue
        bottom_count += 1
        contact += abs((p2[0] - p1[0]) * (p3[1] - p1[1]) - (p3[0] - p1[0]) * (p2[1] - p1[1])) / 2.0
    return contact, footprint, bottom_count


def build_volume_violations(
    box: tuple[float, float, float, float, float, float],
    volume: tuple[float, float, float] = BUILD_VOLUME_XYZ,
) -> dict[str, Any] | None:
    """判断包围盒是否放得进构建体积；放不进返回违规描述，放得进返回 ``None``。

    Bambu 3MF 的床面坐标系有「原点在角点」与「原点在床中心」两种写法
    （不同机型 / 版本），无法从文件本身确定 —— 这里对两种坐标系都尝试，
    都放不进才报违规，并在 detail 里如实列出包围盒与两种坐标框架，
    避免坐标系假设错误造成误报。
    """
    width = box[1] - box[0]
    depth = box[3] - box[2]
    height = box[5] - box[4]
    vol_x, vol_y, vol_z = volume

    problems: list[str] = []
    if width > vol_x + 1 or depth > vol_y + 1:
        problems.append(f"对象尺寸 {width:.0f}×{depth:.0f}mm 超过构建面积 {vol_x:.0f}×{vol_y:.0f}mm")
    if height > vol_z + 1:
        problems.append(f"对象高度 {height:.0f}mm 超过构建高度 {vol_z:.0f}mm")

    corner_fits = (
        box[0] >= -1 and box[1] <= vol_x + 1 and box[2] >= -1 and box[3] <= vol_y + 1
    )
    centered_fits = (
        box[0] >= -vol_x / 2 - 1
        and box[1] <= vol_x / 2 + 1
        and box[2] >= -vol_y / 2 - 1
        and box[3] <= vol_y / 2 + 1
    )
    z_fits = box[4] >= -2 and box[5] <= vol_z + 1
    if not z_fits:
        problems.append(f"Z 范围 [{box[4]:.0f}, {box[5]:.0f}]mm 超出 [0, {vol_z:.0f}]")
    if not problems and not corner_fits and not centered_fits:
        problems.append("对象位置在角点与床中心两种坐标框架下都超出构建面积")

    if not problems:
        return None
    return {
        "bbox": [round(v, 1) for v in box],
        "build_volume": [vol_x, vol_y, vol_z],
        "fits_corner_frame": corner_fits,
        "fits_centered_frame": centered_fits,
        "problems": problems,
    }


# --------------------------------------------------------------------------- 网格烘焙

def _apply_transform(matrix: tuple[float, ...], x: float, y: float, z: float) -> tuple[float, float, float]:
    """3MF 4x3 行优先变换（与 geometry 端点同一约定：p' = p · M）。"""
    m00, m01, m02, m10, m11, m12, m20, m21, m22, tx, ty, tz = matrix
    return (
        m00 * x + m10 * y + m20 * z + tx,
        m01 * x + m11 * y + m21 * z + ty,
        m02 * x + m12 * y + m22 * z + tz,
    )


_IDENTITY: tuple[float, ...] = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0)


def bake_object_vertices(
    project: ThreeMFProject,
    obj: ModelObject,
    build_transform: tuple[float, ...] | None,
) -> tuple[tuple[float, float, float], ...]:
    """把一个顶层对象的全部网格烘焙到床面坐标（component 变换 + build 变换）。"""
    exact_parts: dict[tuple[str, int | None], Any] = {}
    by_id_parts: dict[int | None, Any] = {}
    for part in project.parts:
        if part.mesh is None:
            continue
        if part.source_member:
            exact_parts[(part.source_member.lower(), part.object_id)] = part
        by_id_parts.setdefault(part.object_id, part)

    build = build_transform if build_transform and len(build_transform) == 12 else _IDENTITY
    out: list[tuple[float, float, float]] = []
    groups: list[tuple[MeshData, tuple[float, ...] | None]] = []
    if obj.mesh is not None:
        groups.append((obj.mesh, None))
    for comp in obj.components:
        part = exact_parts.get((comp.path.lower(), comp.object_id))
        if part is None:
            part = by_id_parts.get(comp.object_id)
        if part is not None and part.mesh is not None:
            groups.append((part.mesh, comp.transform if comp.transform and len(comp.transform) == 12 else None))

    for mesh, comp_transform in groups:
        for x, y, z in mesh.vertices:
            if comp_transform is not None:
                x, y, z = _apply_transform(comp_transform, x, y, z)
            out.append(_apply_transform(build, x, y, z))
    return tuple(out)


def _object_display_name(obj: ModelObject | None, object_id: int) -> str:
    if obj is not None and obj.name:
        return obj.name
    return f"object {object_id}"


# --------------------------------------------------------------------------- 元数据检查

#: 耗材类型 → (severity, 提示文案)。命中前缀即生效（如 "PETG-CF" 命中 PETG）。
_FILAMENT_HINTS: dict[str, tuple[str, str]] = {
    "ABS": (
        SEV_INFO,
        "ABS 收缩率高，建议使用封闭腔体并避免外部气流直吹，否则容易翘边、开裂（启发式提示，仅供参考）。",
    ),
    "ASA": (
        SEV_INFO,
        "ASA 与 ABS 类似收缩率高，建议使用封闭腔体并避免外部气流直吹（启发式提示，仅供参考）。",
    ),
    "PC": (
        SEV_WARNING,
        "PC 打印温度高且易翘曲，请确认打印机喷嘴 / 热床上限足够，并尽量使用封闭腔体。",
    ),
    "PA": (
        SEV_INFO,
        "尼龙（PA）极易吸湿，打印前建议充分烘干耗材，并注意层间结合强度。",
    ),
    "TPU": (
        SEV_INFO,
        "柔性耗材（TPU）建议降低打印速度、使用直驱挤出，并避免长距离回抽。",
    ),
    "PLA": None,
    "PETG": None,
}

#: 耗材类型 → 经验首层热床温度区间 (℃)；超出区间 ±5℃ 才提示，避免边缘误报
_BED_TEMPERATURE_RANGE: dict[str, tuple[float, float]] = {
    "PLA": (45.0, 70.0),
    "PETG": (65.0, 95.0),
    "ABS": (80.0, 120.0),
    "ASA": (80.0, 120.0),
    "TPU": (25.0, 60.0),
    "PC": (85.0, 120.0),
    "PA": (75.0, 120.0),
}


def _match_filament_key(filament_type: str | None) -> str | None:
    """耗材类型 → 提示表键名；前缀匹配（"PETG-CF" 命中 "PETG"）。"""
    raw = (filament_type or "").strip().upper()
    if not raw:
        return None
    for key in _FILAMENT_HINTS:
        if raw.startswith(key):
            return key
    return None


def filament_chamber_hints(types: list[str | None]) -> list[RiskCheck]:
    """按耗材类型给腔体 / 速度建议；常规耗材（PLA/PETG）返回一条 ok。"""
    checks: list[RiskCheck] = []
    matched = False
    for fil_type in types:
        key = _match_filament_key(fil_type)
        if key is None:
            continue
        hint = _FILAMENT_HINTS.get(key)
        if hint is None:
            continue
        matched = True
        severity, message = hint
        checks.append(
            RiskCheck(
                code=f"filament_{key.lower()}",
                severity=severity,
                title=f"{key} 耗材使用提示",
                message=message,
                detail={"filament_type": fil_type},
            )
        )
    if not matched and any((t or "").strip() for t in types):
        checks.append(
            RiskCheck(
                code="filament_general",
                severity=SEV_OK,
                title="耗材使用提示",
                message="未命中特殊耗材的腔体 / 速度提示（启发式未命中）。",
                detail={"filament_types": [t for t in types if t]},
            )
        )
    return checks


def bed_temperature_check(types: list[str | None], bed_temp: float | None) -> RiskCheck | None:
    """耗材 × 热床温度粗校验；没有热床温度时返回 ok（启发式未命中）。"""
    if bed_temp is None:
        return RiskCheck(
            code="bed_temperature",
            severity=SEV_OK,
            title="耗材与热床温度匹配",
            message="未能在 G-code 头部找到热床温度，无法粗校验（启发式未命中）。",
            detail={},
        )
    for fil_type in types:
        key = _match_filament_key(fil_type)
        if key is None:
            continue
        lo, hi = _BED_TEMPERATURE_RANGE.get(key, (0.0, 10**6))
        if bed_temp > hi + 5:
            return RiskCheck(
                code="bed_temperature",
                severity=SEV_WARNING,
                title="热床温度偏高",
                message=f"{key} 通常首层热床约 {lo:.0f}~{hi:.0f}℃，当前 {bed_temp:.0f}℃ 偏高，容易底部过软或粘板过紧。",
                detail={"filament_type": fil_type, "bed_temp_c": bed_temp, "range_c": [lo, hi]},
            )
        if bed_temp < lo - 5:
            return RiskCheck(
                code="bed_temperature",
                severity=SEV_INFO,
                title="热床温度偏低",
                message=f"{key} 通常首层热床约 {lo:.0f}~{hi:.0f}℃，当前 {bed_temp:.0f}℃ 偏低，首层附着力可能不足。",
                detail={"filament_type": fil_type, "bed_temp_c": bed_temp, "range_c": [lo, hi]},
            )
    return RiskCheck(
        code="bed_temperature",
        severity=SEV_OK,
        title="耗材与热床温度匹配",
        message=f"热床 {bed_temp:.0f}℃ 在已识别耗材的经验区间内（粗校验，仅供参考）。",
        detail={"bed_temp_c": bed_temp},
    )


def slicer_warning_checks(plate: Plate) -> list[RiskCheck]:
    """透传 slice_info 自带的切片警告（级别按原始字符串粗映射）。"""
    checks: list[RiskCheck] = []
    slice_info = plate.slice_info
    if slice_info is None:
        return checks
    for index, warning in enumerate(slice_info.warnings):
        level = (warning.level or "").strip().lower()
        if "error" in level:
            severity = SEV_WARNING
        elif level in {"1", "warn", "warning"} or warning.error_code:
            severity = SEV_WARNING
        else:
            severity = SEV_INFO
        checks.append(
            RiskCheck(
                code=f"slicer_warning_{index}",
                severity=severity,
                title="切片器警告",
                message=warning.msg or "切片器产生了一条警告，建议在切片器中查看详情。",
                detail={"level": warning.level, "error_code": warning.error_code},
            )
        )
    return checks


# --------------------------------------------------------------------------- 盘级聚合

def _plate_used_filament_types(project: ThreeMFProject, plate: Plate) -> list[str | None]:
    """该盘实际使用的耗材类型：slice_info.filaments 优先，退回全局 filaments。"""
    slice_info = plate.slice_info
    if slice_info is not None and slice_info.filaments:
        return [usage.type for usage in slice_info.filaments]
    if project.filaments:
        return [item.type for item in project.filaments]
    return []


def analyze_plate(
    project: ThreeMFProject,
    plate: Plate,
    build_volume: tuple[float, float, float] = BUILD_VOLUME_XYZ,
    bed_temp: float | None = None,
    object_ids: tuple[int, ...] | None = None,
) -> dict[str, Any]:
    """对一个盘跑全部启发式检查；单项失败降级为 error 检查项，绝不抛断。"""
    checks: list[RiskCheck] = []

    # ---- 元数据类检查（不依赖网格，任何盘都能跑） -----------------------------
    try:
        used_types = _plate_used_filament_types(project, plate)
        checks.extend(filament_chamber_hints(used_types))
        bed_check = bed_temperature_check(used_types, bed_temp)
        if bed_check is not None:
            checks.append(bed_check)
        checks.extend(slicer_warning_checks(plate))
    except Exception as exc:  # noqa: BLE001 - 单项失败不拖垮整个报告
        checks.append(_check_error("metadata_check", exc))

    # ---- 几何类检查（依赖对象归属；归属不明的盘跳过并如实说明） ---------------
    ids = object_ids if object_ids is not None else plate.object_ids
    if not ids:
        checks.append(
            RiskCheck(
                code="geometry",
                severity=SEV_OK,
                title="网格几何检查",
                message="无法把模型对象归属到该盘（build item 数与盘数不一致），跳过几何类检查（启发式未命中）。",
                detail={"reason": "object_attribution_unknown"},
            )
        )
    else:
        objects_by_id = {obj.object_id: obj for obj in project.objects}
        items: list[dict[str, Any]] = []
        for object_id in ids:
            obj = objects_by_id.get(object_id)
            if obj is None:
                items.append({"name": _object_display_name(None, object_id), "error": "object_not_found"})
                continue
            name = _object_display_name(obj, object_id)
            try:
                vertices = bake_object_vertices(project, obj, _build_transform_for(project, object_id))
                triangles = _object_triangles(project, obj)
                entry: dict[str, Any] = {"name": name, "vertex_count": len(vertices)}
                stats = bed_contact_stats(vertices, triangles)
                if stats is not None:
                    contact, footprint, bottom_count = stats
                    ratio = bed_contact_ratio(contact, footprint)
                    entry["bed_contact"] = {
                        "contact_area_mm2": round(contact, 1),
                        "footprint_area_mm2": round(footprint, 1),
                        "ratio": round(ratio, 4) if ratio is not None else None,
                        "bottom_triangles": bottom_count,
                    }
                gap, truncated = thin_wall_min_gap(vertices, triangles)
                if gap is not None or truncated:
                    entry["thin_wall"] = {
                        "min_gap_mm": round(gap, 3) if gap is not None else None,
                        "truncated": truncated,
                    }
                box = bbox_of(vertices)
                if box is not None:
                    height = box[5] - box[4]
                    min_side = min(box[1] - box[0], box[3] - box[2])
                    ratio = tall_narrow_ratio(height, min_side)
                    entry["bbox"] = [round(v, 1) for v in box]
                    entry["tall_narrow_ratio"] = round(ratio, 2) if ratio is not None else None
                    violation = build_volume_violations(box, build_volume)
                    if violation is not None:
                        entry["build_volume_violation"] = violation
                items.append(entry)
            except Exception as exc:  # noqa: BLE001 - 单对象失败不拖垮整盘
                items.append({"name": name, "error": f"{type(exc).__name__}: {exc}"})

        checks.extend(_geometry_checks(items, line_width=LINE_WIDTH_MM))

    return {
        "plate_index": plate.index,
        "plate_name": plate.name,
        "object_ids": list(ids),
        "checks": [check.to_dict() for check in checks],
    }


def _build_transform_for(project: ThreeMFProject, object_id: int) -> tuple[float, ...] | None:
    """取引用该 object 的 build item 变换；找不到返回 None（按恒等处理）。"""
    for item in project.build_items:
        if item.object_id == object_id:
            return item.transform
    return None


def _object_triangles(project: ThreeMFProject, obj: ModelObject) -> tuple[tuple[int, int, int], ...]:
    """对象引用的全部三角形（与 bake_object_vertices 的烘焙顺序一致）。"""
    exact_parts: dict[tuple[str, int | None], Any] = {}
    by_id_parts: dict[int | None, Any] = {}
    for part in project.parts:
        if part.mesh is None:
            continue
        if part.source_member:
            exact_parts[(part.source_member.lower(), part.object_id)] = part
        by_id_parts.setdefault(part.object_id, part)

    triangles: list[tuple[int, int, int]] = []
    if obj.mesh is not None:
        triangles.extend(obj.mesh.triangles)
    for comp in obj.components:
        part = exact_parts.get((comp.path.lower(), comp.object_id))
        if part is None:
            part = by_id_parts.get(comp.object_id)
        if part is not None and part.mesh is not None:
            triangles.extend(part.mesh.triangles)
    return tuple(triangles)


def _geometry_checks(items: list[dict[str, Any]], *, line_width: float) -> list[RiskCheck]:
    """把逐对象几何指标聚合成盘级检查项（取最差对象，明细全量放入 detail）。"""
    checks: list[RiskCheck] = []

    # ---- 贴床面积 + brim 建议
    contact_entries = [item for item in items if isinstance(item.get("bed_contact"), dict)]
    ratios = [
        (item["name"], item["bed_contact"]["ratio"])
        for item in contact_entries
        if item["bed_contact"]["ratio"] is not None
    ]
    if ratios:
        worst_name, worst_ratio = min(ratios, key=lambda pair: pair[1])
        if worst_ratio < BED_CONTACT_WARNING_RATIO:
            checks.append(
                RiskCheck(
                    code="bed_contact",
                    severity=SEV_WARNING,
                    title="贴床面积占比过小",
                    message=(
                        f"对象「{worst_name}」的底面接触面积只占其投影的 {worst_ratio * 100:.1f}%，"
                        "重心高、容易在打印中途倾倒；建议调整摆放方向或增加支撑。"
                    ),
                    detail={"worst_object": worst_name, "objects": contact_entries},
                )
            )
            checks.append(
                RiskCheck(
                    code="brim",
                    severity=SEV_INFO,
                    title="建议加 brim / raft",
                    message=(
                        f"「{worst_name}」贴床占比偏低，建议在切片时加 brim 或 raft 提高首层附着力（仅供参考）。"
                    ),
                    detail={"worst_object": worst_name},
                )
            )
        elif worst_ratio < BED_CONTACT_INFO_RATIO:
            checks.append(
                RiskCheck(
                    code="bed_contact",
                    severity=SEV_INFO,
                    title="贴床面积占比偏低",
                    message=(
                        f"对象「{worst_name}」的底面接触面积占其投影的 {worst_ratio * 100:.1f}%，"
                        "不算宽裕；如出现翘边可考虑加 brim。"
                    ),
                    detail={"worst_object": worst_name, "objects": contact_entries},
                )
            )
        else:
            checks.append(
                RiskCheck(
                    code="bed_contact",
                    severity=SEV_OK,
                    title="贴床面积",
                    message=f"已检查 {len(contact_entries)} 个对象的贴床面积占比，未命中过小阈值（启发式未命中）。",
                    detail={"objects": contact_entries},
                )
            )

    # ---- 薄壁
    gaps = [
        (item["name"], item["thin_wall"]["min_gap_mm"])
        for item in items
        if isinstance(item.get("thin_wall"), dict) and item["thin_wall"]["min_gap_mm"] is not None
    ]
    truncated = any(
        item.get("thin_wall", {}).get("truncated") for item in items if isinstance(item.get("thin_wall"), dict)
    )
    detail_thin: dict[str, Any] = {"line_width_mm": line_width, "objects": [i for i in items if "thin_wall" in i]}
    if truncated:
        detail_thin["truncated"] = True
    if gaps:
        worst_name, worst_gap = min(gaps, key=lambda pair: pair[1])
        if worst_gap < line_width:
            checks.append(
                RiskCheck(
                    code="thin_wall",
                    severity=SEV_WARNING,
                    title="疑似过薄壁面",
                    message=(
                        f"对象「{worst_name}」存在间距约 {worst_gap:.2f}mm 的对向壁面，小于一条线宽 "
                        f"({line_width:.2f}mm)，切片后可能产生悬空或无效壁；建议加厚或合并该区域。"
                    ),
                    detail=detail_thin,
                )
            )
        elif worst_gap < line_width * 2:
            checks.append(
                RiskCheck(
                    code="thin_wall",
                    severity=SEV_INFO,
                    title="疑似薄壁区域",
                    message=(
                        f"对象「{worst_name}」存在间距约 {worst_gap:.2f}mm 的对向壁面（不到两条线宽），"
                        "切片后壁厚可能只有一两根线条，强度有限，请按需确认。"
                    ),
                    detail=detail_thin,
                )
            )
        else:
            checks.append(
                RiskCheck(
                    code="thin_wall",
                    severity=SEV_OK,
                    title="薄壁检查",
                    message=f"检测到最窄对向壁面约 {worst_gap:.2f}mm，未命中薄壁阈值（启发式未命中）。",
                    detail=detail_thin,
                )
            )
    else:
        checks.append(
            RiskCheck(
                code="thin_wall",
                severity=SEV_OK,
                title="薄壁检查",
                message="未发现法向相反且间距小于两条线宽的壁面（启发式未命中）。" + ("（比较对数达到上限，可能漏检）" if truncated else ""),
                detail=detail_thin,
            )
        )

    # ---- 高窄比
    tall = [
        (item["name"], item["tall_narrow_ratio"])
        for item in items
        if item.get("tall_narrow_ratio") is not None
    ]
    if tall:
        worst_name, worst_ratio = max(tall, key=lambda pair: pair[1])
        if worst_ratio > TALL_NARROW_RATIO:
            checks.append(
                RiskCheck(
                    code="tall_narrow",
                    severity=SEV_WARNING,
                    title="高窄结构",
                    message=(
                        f"对象「{worst_name}」高 / 最小底边 ≈ {worst_ratio:.1f}:1（阈值 {TALL_NARROW_RATIO:.0f}:1），"
                        "重心偏高，打印中后段容易晃动甚至倒塌；建议加支撑、降低速度或调整朝向。"
                    ),
                    detail={"worst_object": worst_name, "threshold": TALL_NARROW_RATIO,
                            "objects": [i for i in items if "tall_narrow_ratio" in i]},
                )
            )
        else:
            checks.append(
                RiskCheck(
                    code="tall_narrow",
                    severity=SEV_OK,
                    title="高窄比",
                    message=f"最高窄比约 {worst_ratio:.1f}:1，未命中高窄阈值（启发式未命中）。",
                    detail={"threshold": TALL_NARROW_RATIO},
                )
            )

    # ---- 构建体积越界
    violations = [
        (item["name"], item["build_volume_violation"])
        for item in items
        if isinstance(item.get("build_volume_violation"), dict)
    ]
    if violations:
        names = "、".join(name for name, _ in violations)
        problems = violations[0][1]["problems"]
        checks.append(
            RiskCheck(
                code="build_volume",
                severity=SEV_WARNING,
                title="对象超出构建体积",
                message=(
                    f"对象 {names} 超出构建体积（{problems[0]}）；请重新摆放或缩小后重新切片。"
                ),
                detail={"violations": {name: info for name, info in violations}},
            )
        )
    else:
        checks.append(
            RiskCheck(
                code="build_volume",
                severity=SEV_OK,
                title="构建体积",
                message="所有对象均能放进构建体积（两种床面坐标框架下验证）。",
                detail={},
            )
        )

    # ---- 单对象计算失败兜底
    errors = [item for item in items if "error" in item]
    if errors:
        checks.append(
            RiskCheck(
                code="geometry_error",
                severity=SEV_ERROR,
                title="部分对象几何检查未完成",
                message="部分对象的网格检查失败，结果不完整；建议人工确认这些对象。",
                detail={"objects": errors},
            )
        )
    return checks


# --------------------------------------------------------------------------- 热床温度

_BED_GCODE_RE = re.compile(r"\bM1(?:40|90)\s+S(-?\d+(?:\.\d+)?)", re.IGNORECASE)
_PLATE_GCODE_RE = re.compile(r"(?i)^Metadata/plate_(\d+)\.gcode$")


def scan_bed_temperatures(path: Path) -> dict[int, float]:
    """从各盘 G-code 头部（start code）抓取首个 M190 / M140 目标温度。

    读不到 / 文件异常时返回空 dict —— 温度校验降级为「启发式未命中」。
    """
    result: dict[int, float] = {}
    try:
        with zipfile.ZipFile(path) as archive:
            for name in archive.namelist():
                match = _PLATE_GCODE_RE.match(name)
                if not match:
                    continue
                head = archive.read(name)[:_GCODE_HEAD_LIMIT].decode("utf-8", errors="replace")
                # M190（等待到位）优先于 M140（仅设定）
                temps = [float(v) for v in _BED_GCODE_RE.findall(head)]
                if temps:
                    result[int(match.group(1))] = temps[-1]
    except (OSError, zipfile.BadZipFile, RuntimeError):
        return {}
    return result


# --------------------------------------------------------------------------- 入口

def build_risk_payload(path: Path | str) -> dict[str, Any]:
    """对一份 3MF 产物生成完整风险检查报告（阻塞，调用方放线程池）。

    :raises app.threemf.ThreeMFParseError: 文件无法解析（调用方映射 422）；
        单项检查失败不抛断，降级为 ``severity=error`` 检查项。
    """
    project = parse(path)
    bed_temps = scan_bed_temperatures(Path(path))

    plates_payload: list[dict[str, Any]] = []
    if project.plates:
        plate_list: list[tuple[int, str | None, tuple[int, ...]]] = [
            (plate.index, plate.name, plate.object_ids) for plate in project.plates
        ]
    else:
        # 无 model_settings 的裸工程：把全部 build item 当作单盘处理
        plate_list = [(1, None, tuple(item.object_id for item in project.build_items if item.object_id >= 0))]
    for plate_index, plate_name, ids in plate_list:
        plate = next((p for p in project.plates if p.index == plate_index), None)
        plate_stub = Plate(index=plate_index, name=plate_name, object_ids=ids) if plate is None else plate
        try:
            entry = analyze_plate(
                project,
                plate_stub,
                bed_temp=bed_temps.get(plate_index),
                object_ids=ids,
            )
        except Exception as exc:  # noqa: BLE001 - 整盘失败也降级为 error 项
            entry = {
                "plate_index": plate_index,
                "plate_name": plate_name,
                "object_ids": list(ids),
                "checks": [_check_error("plate_check", exc).to_dict()],
            }
        plates_payload.append(entry)

    summary: dict[str, int] = {SEV_OK: 0, SEV_INFO: 0, SEV_WARNING: 0, SEV_ERROR: 0}
    for plate_entry in plates_payload:
        for check in plate_entry["checks"]:
            summary[check["severity"]] = summary.get(check["severity"], 0) + 1

    return {
        "schema_version": RISK_SCHEMA_VERSION,
        "file_name": Path(path).name,
        "note": RISK_NOTE,
        "build_volume": list(BUILD_VOLUME_XYZ),
        "plate_count": len(plates_payload),
        "plates": plates_payload,
        "summary": summary,
    }
