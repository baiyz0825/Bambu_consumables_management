"""当前打印任务 ↔ 合盘产物绑定（T2-4）。

把打印机实时状态里的 ``gcode_file`` / ``subtask_name`` 精确绑定到
``merged_artifacts`` 记录，供数字孪生选对层索引与真实几何
（替代前端"按打印机拉最近 5 个产物"的猜测）。

匹配规则（置信度从高到低，取全场最高分）：

1. ``gcode_file`` == 产物 ``file_name``（下发合盘产物时打印机会原样上报）；
2. ``gcode_file`` == 产物来源文件名（直接打印某个源 3MF 的场景）；
3. ``subtask_name`` == 产物 ``file_name`` / 来源文件名（Bambu 上报的
   subtask 名通常是模型 / 文件名）；
4. 兜底：去扩展名 + 大小写宽松相等（``Benchy.gcode.3mf`` vs
   ``benchy.3mf``）。

盘号辅助：``gcode_file`` / ``subtask_name`` 里若带 ``plate N`` 提示
（如 ``benchy_plate2.3mf``、``name (plate 2)``），且命中的来源条目
``sources[i].plate == N``，加 0.1 置信度（合盘单盘产物聚合多来源盘，
用于在同名文件的多份产物之间消歧）。

平分裁决：本机 ``printer_id`` 下发的产物 > 创建时间较新的产物。

纯函数、输入输出均为普通 dict，不依赖 ORM / FastAPI，便于单测。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

# 匹配依据与对应置信度档位
BASIS_GCODE_FILE = "gcode_file"
BASIS_SUBTASK_NAME = "subtask_name"
BASIS_FALLBACK = "fallback"

#: gcode_file 精确命中产物 file_name（下发合盘产物的常规路径）
CONFIDENCE_GCODE_FILE_EXACT = 1.0
#: gcode_file 精确命中产物来源文件名（直接打印源文件）
CONFIDENCE_GCODE_FILE_SOURCE = 0.9
#: subtask_name 精确命中产物 file_name / 来源文件名
CONFIDENCE_SUBTASK_EXACT = 0.8
#: 去扩展名 + 大小写宽松相等（gcode 侧 / subtask 侧略有差异）
CONFIDENCE_FALLBACK_GCODE = 0.6
CONFIDENCE_FALLBACK_SUBTASK = 0.55
#: 盘号提示与来源条目 plate 一致时的加成
CONFIDENCE_PLATE_BONUS = 0.1

#: 文件名里的盘号提示，如 ``plate2`` / ``plate_2`` / ``plate 2``
_PLATE_HINT_RE = re.compile(r"plate[\s_-]*(\d+)", re.IGNORECASE)


def _is_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _strip_all_extensions(name: str) -> str:
    """``benchy.gcode.3mf`` → ``benchy``（连续剥掉所有扩展名）。"""
    stem = name.strip()
    while "." in stem:
        stem = stem.rsplit(".", 1)[0]
    return stem.strip()


def _plate_hint(text: str | None) -> int | None:
    """从文件名 / 任务名里提取盘号提示（无提示返回 None）。"""
    if not text:
        return None
    match = _PLATE_HINT_RE.search(text)
    if match is None:
        return None
    try:
        return int(match.group(1))
    except ValueError:  # pragma: no cover - regex 只匹配数字
        return None


def _match_stem(text: str | None) -> str:
    """宽松比较用的词干：去盘号提示、去扩展名、小写。

    ``Benchy_plate2.gcode.3mf`` → ``benchy``（盘号提示剥掉，
    以便 ``benchy.3mf`` 的产物来源名能对上）。
    """
    if not text:
        return ""
    cleaned = _PLATE_HINT_RE.sub(" ", text)
    stem = _strip_all_extensions(cleaned).lower()
    return stem.strip(" _-()")


def _candidate_names(artifact: dict) -> list[tuple[str, int | None]]:
    """产物可匹配的名字清单：``file_name``（无盘号）+ 来源 ``(name, plate)``。"""
    names: list[tuple[str, int | None]] = []
    file_name = _is_str(artifact.get("file_name"))
    if file_name:
        names.append((file_name, None))
    sources = artifact.get("sources")
    if isinstance(sources, list):
        for source in sources:
            if not isinstance(source, dict):
                continue
            name = _is_str(source.get("name"))
            if not name:
                continue
            plate = source.get("plate")
            names.append((name, plate if isinstance(plate, int) else None))
    return names


def _created_at_key(artifact: dict) -> datetime:
    """created_at 归一化为可排序 key（datetime 或 ISO 字符串都接受）。"""
    created = artifact.get("created_at")
    if isinstance(created, datetime):
        return created
    if isinstance(created, str) and created:
        try:
            text = created.replace("Z", "+00:00")
            parsed = datetime.fromisoformat(text)
            if parsed.tzinfo is not None:
                parsed = parsed.replace(tzinfo=None)
            return parsed
        except ValueError:
            pass
    return datetime.min


def _score_artifact(
    artifact: dict,
    *,
    gcode_file: str | None,
    subtask_name: str | None,
    plate_hint: int | None,
) -> tuple[float, str] | None:
    """单个产物的最佳匹配置信度；无法匹配返回 None。"""
    if not gcode_file and not subtask_name:
        return None

    best: tuple[float, str] | None = None

    def consider(confidence: float, basis: str) -> None:
        nonlocal best
        if best is None or confidence > best[0]:
            best = (confidence, basis)

    names = _candidate_names(artifact)

    # —— 精确匹配（大小写敏感，打印机上报的就是下发名）——
    if gcode_file:
        for name, plate in names:
            if name == gcode_file:
                consider(
                    CONFIDENCE_GCODE_FILE_EXACT if name == artifact.get("file_name") else CONFIDENCE_GCODE_FILE_SOURCE,
                    BASIS_GCODE_FILE,
                )
    if subtask_name:
        for name, _plate in names:
            if name == subtask_name:
                consider(CONFIDENCE_SUBTASK_EXACT, BASIS_SUBTASK_NAME)
    # —— 兜底：去扩展名 + 大小写（+ 盘号提示）宽松相等 ——
    if best is None or best[0] < CONFIDENCE_FALLBACK_GCODE:
        stems: set[str] = set()
        for name, _plate in names:
            stem = _match_stem(name)
            if stem:
                stems.add(stem)
        if gcode_file and _match_stem(gcode_file) in stems:
            consider(CONFIDENCE_FALLBACK_GCODE, BASIS_FALLBACK)
        if subtask_name and _match_stem(subtask_name) in stems:
            consider(CONFIDENCE_FALLBACK_SUBTASK, BASIS_FALLBACK)

    # 盘号加成（精确/兜底命中后的统一消歧：命中来源名且盘号一致）
    if best is not None and plate_hint is not None and best[0] < 1.0:
        gcode_stem = _match_stem(gcode_file)
        subtask_stem = _match_stem(subtask_name)
        for name, plate in names:
            if plate is None or plate != plate_hint:
                continue
            stem = _match_stem(name)
            if stem and stem in (gcode_stem, subtask_stem):
                consider(min(1.0, best[0] + CONFIDENCE_PLATE_BONUS), best[1])
                break

    return best


def match_artifact(
    gcode_file: str | None,
    subtask_name: str | None,
    artifacts: list[dict],
    *,
    printer_id: str | None = None,
) -> dict:
    """从产物列表里选出当前打印任务对应的产物。

    Args:
        gcode_file: 实时状态 ``gcode_file``（可为 None）。
        subtask_name: 实时状态 ``subtask_name``（可为 None）。
        artifacts: 产物 dict 列表（``id/file_name/sources/printer_id/created_at``），
            顺序不限（函数内部按置信度 + 新旧排序）。
        printer_id: 当前打印机 ID；产物 ``printer_id`` 与之相同者平分时优先。

    Returns:
        ``{matched, artifact_id, match_basis, confidence, reason}``：
        未匹配时 ``matched=False``、``artifact_id/match_basis/confidence=None``、
        ``reason`` 说明原因；匹配时 ``reason=None``。
    """
    gcode_file = _is_str(gcode_file)
    subtask_name = _is_str(subtask_name)

    if not gcode_file and not subtask_name:
        return {
            "matched": False,
            "artifact_id": None,
            "match_basis": None,
            "confidence": None,
            "reason": "当前打印任务没有 gcode_file / subtask_name，无法绑定产物",
        }
    if not artifacts:
        return {
            "matched": False,
            "artifact_id": None,
            "match_basis": None,
            "confidence": None,
            "reason": "系统里还没有任何合盘产物记录",
        }

    plate_hint = _plate_hint(gcode_file) or _plate_hint(subtask_name)

    scored: list[tuple[float, str, dict]] = []
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            continue
        score = _score_artifact(
            artifact,
            gcode_file=gcode_file,
            subtask_name=subtask_name,
            plate_hint=plate_hint,
        )
        if score is not None:
            scored.append((score[0], score[1], artifact))

    if not scored:
        return {
            "matched": False,
            "artifact_id": None,
            "match_basis": None,
            "confidence": None,
            "reason": "gcode_file / subtask_name 与任何产物的文件名都不匹配",
        }

    def rank(entry: tuple[float, str, dict]) -> tuple:
        confidence, _basis, artifact = entry
        printer_match = 1 if (printer_id and str(artifact.get("printer_id") or "") == printer_id) else 0
        # 置信度降序 → 本机下发优先 → 创建时间新者优先
        return (-confidence, -printer_match, -_created_at_key(artifact).timestamp())

    scored.sort(key=rank)
    confidence, basis, winner = scored[0]

    return {
        "matched": True,
        "artifact_id": str(winner.get("id")) if winner.get("id") is not None else None,
        "match_basis": basis,
        "confidence": round(float(confidence), 3),
        "reason": None,
    }
