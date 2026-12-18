"""Bambu Studio CLI 切片集成（T4-5，数字孪生）。

职责：把「已登记的 3MF 产物」交给本机 Bambu Studio CLI 切指定盘，
产出切片后的 ``.gcode.3mf``，并用 T2-1 的 ``app.threemf.parse`` 读回
结构化摘要（预计耗时 / 克重 / 层数 / 换料次数 / 耗材 / 警告）。

设计要点：

1. **CLI 定位**：``BAMBU_STUDIO_CLI`` 显式指定 → 常见安装路径探测 →
   ``PATH`` 里的 ``bambu-studio-cli``；都找不到抛
   :class:`SlicerError`（``reason="cli_not_found"``，中文提示）。
2. **命令形态**（以本机 BambuStudio-02.08.02.61 ``--help`` 实测）::

       <cli> --slice <plate> --export-3mf <out.3mf> <input.3mf>

   🧪 ``--slice N`` 的语义是「i-plate i」（help 原文：``0-all plates,
   i-plate i, others-invalid``）。本机 macOS CLI 当前对任意输入
   3MF 都报 ``The supplied file couldn't be read because it's empty``
   （上游已知缺陷，Windows/Linux CLI 正常，见汇报），真实切片结果
   文件名（是否自动追加 ``.gcode``）待真机验证 —— 因此输出定位做了
   兜底：优先 ``--export-3mf`` 给出的精确路径，缺失时在工作目录里
   找最新的 ``*.3mf``。
3. **可靠性**：CLI 退出码不可信（本机实测：切片失败时进程仍 ``exit 0``,
   真实结果写在 CWD 的 ``result.json`` 里，``return_code=-6``）——
   成功判定 = 输出文件存在 **且** （无 result.json 或其 return_code==0）。
   超时（``SLICE_TIMEOUT_S``，默认 600s）由 ``subprocess.run(timeout=)``
   强杀进程，输出缺失同样按失败处理。
4. **并发**：模块级 :data:`SLICER_LOCK`（T7-5 起为 ``CrossProcessLock``，
   进程内线程锁 + ``flock`` 跨进程锁），同一时刻只允许一个切片任务
   （切片是 CPU 密集 + 写临时目录，多任务只会互相拖慢）；uvicorn 多
   worker / 多实例共享 ``APP_LOCK_DIR`` 下的同一锁文件即可互斥。
5. **零新依赖**：只用标准库 + T2-1 的 :mod:`app.threemf`；
   换料次数复用合盘侧 ``app.plate_merger.layers`` 的 G-code 事件扫描
   （``T<n>`` 换槽 + ``color_change`` 动作），扫描失败如实返回 ``None``。

日志只记录路径与耗时，不含凭据（本任务不涉及凭据）。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from app.core.file_lock import CrossProcessLock
from app.threemf import ThreeMFParseError
from app.threemf import parse as parse_3mf_project
from app.threemf.models import ThreeMFProject

logger = logging.getLogger(__name__)

#: CLI 显式路径的环境变量
CLI_ENV = "BAMBU_STUDIO_CLI"
#: 切片超时秒数的环境变量（默认 600s）
TIMEOUT_ENV = "SLICE_TIMEOUT_S"
#: 默认超时
DEFAULT_TIMEOUT_S = 600.0

#: macOS 常见安装路径（按优先级探测）
_DEFAULT_CLI_CANDIDATES = (
    "/Applications/BambuStudio.app/Contents/MacOS/bambu-studio-cli",
    "/Applications/BambuStudio.app/Contents/MacOS/BambuStudio",
)

#: CLI 找不到时的统一中文提示
CLI_NOT_FOUND_MESSAGE = "未找到 Bambu Studio CLI，请安装或在 BAMBU_STUDIO_CLI 配置路径"

#: 跨进程全局切片锁：同一时刻只允许一个切片任务
SLICER_LOCK = CrossProcessLock("slicer")

#: ``--help`` 输出里的版本号（如 ``BambuStudio-02.08.02.61:``）
_VERSION_RE = re.compile(r"(?:BambuStudio|bambu-studio)[-_]v?(\d+\.\d+\.\d+\.\d+)")

#: stdout / stderr 进响应前的截断长度（切片日志可能很长，前端只展示摘要）
_OUTPUT_TAIL_LIMIT = 2000


class SlicerError(Exception):
    """切片流程的可预期失败。

    :param reason: ``cli_not_found`` / ``busy`` / ``timeout`` / ``failed`` /
        ``output_missing`` / ``parse_failed`` / ``input_missing``；
        API 层按 reason 映射 HTTP 状态码。
    :param message: 中文用户提示（可含 CLI stderr 摘要）。
    """

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


def find_cli() -> Path:
    """定位 Bambu Studio CLI 可执行文件。

    顺序：``BAMBU_STUDIO_CLI``（显式）→ macOS 常见路径 → ``PATH``。
    找不到抛 :class:`SlicerError`（``cli_not_found``）。
    """
    explicit = os.environ.get(CLI_ENV, "").strip()
    if explicit:
        path = Path(explicit).expanduser()
        if path.is_file():
            return path
        raise SlicerError("cli_not_found", f"BAMBU_STUDIO_CLI 指定的路径不存在：{explicit}")

    for candidate in _DEFAULT_CLI_CANDIDATES:
        path = Path(candidate)
        if path.is_file():
            return path

    which = shutil.which("bambu-studio-cli")
    if which:
        return Path(which)

    raise SlicerError("cli_not_found", CLI_NOT_FOUND_MESSAGE)


def cli_version(path: Path, timeout_s: float = 20.0) -> str | None:
    """探测 CLI 版本（无副作用查询用）；失败返回 ``None``。"""
    try:
        result = subprocess.run(
            [str(path), "--help"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout_s,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("CLI 版本探测失败： %s", exc)
        return None
    match = _VERSION_RE.search(result.stdout or "")
    return match.group(1) if match else None


def slicer_status() -> dict:
    """CLI 可用性状态（``GET /plate-merger/slicer/status`` 的载荷）。"""
    try:
        path = find_cli()
    except SlicerError as exc:
        return {"available": False, "path": None, "version": None, "message": exc.message}
    version = cli_version(path)
    return {
        "available": True,
        "path": str(path),
        "version": version,
        "message": f"Bambu Studio CLI 就绪（{version}）" if version else "Bambu Studio CLI 就绪（版本未知）",
    }


def _timeout_seconds() -> float:
    """切片超时（``SLICE_TIMEOUT_S``，默认 600s；非法值回落默认）。"""
    raw = os.environ.get(TIMEOUT_ENV, "").strip()
    try:
        value = float(raw) if raw else DEFAULT_TIMEOUT_S
    except ValueError:
        return DEFAULT_TIMEOUT_S
    return value if value > 0 else DEFAULT_TIMEOUT_S


def _truncate(text: str | None) -> str | None:
    """stdout / stderr 摘要：去尾部空白并截断到 ``_OUTPUT_TAIL_LIMIT``。"""
    if not text:
        return None
    text = text.strip()
    if len(text) <= _OUTPUT_TAIL_LIMIT:
        return text
    return text[-_OUTPUT_TAIL_LIMIT:]


def _locate_output(work_dir: Path, expected: Path) -> Path:
    """定位 CLI 的输出 3MF。

    优先 ``--export-3mf`` 的精确路径；缺失时在工作目录里找最新的
    ``*.3mf``（兜底 CLI 自动改名的版本差异 🧪）。都没有抛
    ``output_missing``。
    """
    if expected.is_file():
        return expected
    candidates = sorted(
        (item for item in work_dir.glob("*.3mf") if item.is_file()),
        key=lambda item: item.stat().st_mtime,
        reverse=True,
    )
    if candidates:
        return candidates[0]
    raise SlicerError("output_missing", "切片结束但未找到输出 3MF 文件")


def _read_result_json(work_dir: Path) -> dict:
    """读 CLI 写在 CWD 的 ``result.json``（切片结果 / 错误码）；缺失返回空。"""
    path = work_dir / "result.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError) as exc:
        logger.warning("result.json 解析失败（忽略）：%s", exc)
        return {}
    return data if isinstance(data, dict) else {}


def _filament_changes(archive_path: Path, gcode_member: str | None) -> int | None:
    """从盘 G-code 统计换料次数（``T<n>`` 换槽 + ``;COLOR_CHANGE`` 动作）。

    复用合盘侧 ``app.plate_merger.layers`` 的事件扫描（与数字孪生层索引
    同一口径）；任何失败（成员缺失 / 解析异常）都如实返回 ``None``，
    不让一个统计项拖垮整个摘要。
    """
    if not gcode_member:
        return None
    try:
        import zipfile

        from app.plate_merger.layers import LayerIndex

        with zipfile.ZipFile(archive_path) as archive:
            gcode = archive.read(gcode_member).decode("utf-8", errors="replace")
        _, events = LayerIndex.build_with_events(gcode)
        color_changes = sum(1 for action in events.actions if action.type == "color_change")
        return len(events.tool_changes) + color_changes
    except Exception:  # noqa: BLE001 - 统计失败只损失该字段
        return None


def summarize_project(project: ThreeMFProject, plate_index: int | None = None) -> dict:
    """``app.threemf.parse`` 的结果 → 切片摘要（纯函数，供单测）。

    :param project: :class:`app.threemf.models.ThreeMFProject`
    :param plate_index: 期望的盘号；提供时在 ``plates`` 里优先取该盘，
        取不到回退第一个有 slice_info 的盘，再取不到为 ``None``。
    :returns: ``{"slicer_version", "plate", "plates"}``；
        ``plate`` 含耗时 / 克重 / 层数 / 换料次数 / 耗材清单 / 警告。
        缺失字段一律 ``None`` / 空列表（不臆造）。
    """
    plates = list(project.plates)
    chosen = None
    if plate_index is not None:
        chosen = next((item for item in plates if item.index == plate_index), None)
    if chosen is None:
        chosen = next((item for item in plates if item.slice_info is not None), None)
    if chosen is None and plates:
        chosen = plates[0]

    def _plate_summary(plate):
        if plate is None:
            return None
        slice_info = plate.slice_info
        header = plate.gcode_header
        layers = (
            header.total_layers
            if header and header.total_layers is not None
            else None
        )
        return {
            "index": plate.index,
            "name": plate.name,
            "prediction_s": slice_info.prediction_seconds if slice_info else None,
            "total_time_s": (
                header.total_estimated_time_seconds
                if header and header.total_estimated_time_seconds is not None
                else (slice_info.prediction_seconds if slice_info else None)
            ),
            "weight_g": slice_info.weight_g if slice_info else None,
            "layer_count": layers,
            "filament_changes": None,  # 由 _filament_changes 填充
            "first_layer_time_s": slice_info.first_layer_time_seconds if slice_info else None,
            "printer_model": (
                slice_info.printer_model
                if slice_info and slice_info.printer_model
                else (header.printer_model if header else None)
            ),
            "filaments": [
                {
                    "slot": usage.filament_id,
                    "type": usage.type,
                    "color": usage.color,
                    "used_m": usage.used_m,
                    "used_g": usage.used_g,
                }
                for usage in (slice_info.filaments if slice_info else ())
            ],
            "warnings": [
                {"msg": warning.msg, "level": warning.level, "error_code": warning.error_code}
                for warning in (slice_info.warnings if slice_info else ())
            ],
        }

    summary = {
        "slicer_version": project.application,
        "plate": _plate_summary(chosen),
        "plates": [_plate_summary(plate) for plate in plates],
    }
    return summary


def slice_file(
    input_path: Path | str,
    plate_index: int = 1,
    *,
    out_dir: Path | str | None = None,
    out_name: str | None = None,
    timeout_s: float | None = None,
) -> dict:
    """用 Bambu Studio CLI 切一个盘，返回输出文件与结构化摘要。

    :param input_path: 输入 3MF（必须已存在）。
    :param plate_index: 盘号（1-based；CLI ``--slice i-plate i``）。
    :param out_dir: 输出目录；缺省落到系统临时目录（调用方负责迁移/清理）。
    :param out_name: 输出文件名；缺省 ``<输入名>-plate<N>.gcode.3mf``。
    :param timeout_s: 覆盖超时秒数；缺省读 ``SLICE_TIMEOUT_S``（默认 600s）。
    :returns: 字典：``output_path`` / ``plate_index`` / ``elapsed_s`` /
        ``slicer_version`` / ``plate``（切片摘要，含耗时、克重、层数、
        换料次数、耗材、警告）/ ``stdout`` / ``stderr``（截断）。
    :raises SlicerError: CLI 未找到 / 超时 / 切片失败 / 输出缺失 / 解析失败。
    """
    cli = find_cli()
    source = Path(input_path)
    if not source.is_file():
        raise SlicerError("input_missing", f"输入文件不存在：{source.name}")

    plate_index = max(1, int(plate_index))
    timeout_s = float(timeout_s) if timeout_s and float(timeout_s) > 0 else _timeout_seconds()
    work_dir = Path(tempfile.mkdtemp(prefix="bambu-slice-"))
    try:
        out_tmp = work_dir / "output.3mf"
        cmd = [
            str(cli),
            "--slice",
            str(plate_index),
            "--export-3mf",
            str(out_tmp),
            str(source),
        ]
        logger.info("开始切片：plate=%s input=%s（超时 %.0fs）", plate_index, source.name, timeout_s)
        started = time.monotonic()
        try:
            # cwd=work_dir：CLI 把 result.json 写进 CWD，收在工作目录里便于清理
            result = subprocess.run(
                cmd,
                cwd=str(work_dir),
                capture_output=True,
                text=True,
                errors="replace",
                timeout=timeout_s,
            )
        except subprocess.TimeoutExpired as exc:
            # run() 超时后会先强杀子进程再抛异常（Python ≥3.3），强杀可靠
            raise SlicerError(
                "timeout", f"切片超时（>{timeout_s:.0f}s），已强制终止 CLI 进程"
            ) from exc
        except OSError as exc:
            raise SlicerError("failed", f"启动 CLI 失败：{exc}") from exc
        elapsed = time.monotonic() - started

        cli_result = _read_result_json(work_dir)
        cli_return_code = cli_result.get("return_code")
        failed_reason = None
        if result.returncode != 0:
            failed_reason = f"CLI 退出码 {result.returncode}"
        elif cli_return_code is not None and cli_return_code != 0:
            error_string = cli_result.get("error_string") or ""
            failed_reason = f"切片失败（CLI result.json return_code={cli_return_code}）"
            if error_string:
                failed_reason += f"：{error_string}"

        stdout_tail = _truncate(result.stdout)
        stderr_tail = _truncate(result.stderr)

        if failed_reason:
            raise SlicerError(
                "failed",
                "、".join(filter(None, [failed_reason, stderr_tail]))[: _OUTPUT_TAIL_LIMIT],
            )

        output = _locate_output(work_dir, out_tmp)

        # 摘要：T2-1 解析输出 3MF；解析失败 → 整体按失败处理（文件可能损坏）
        try:
            project = parse_3mf_project(output)
        except ThreeMFParseError as exc:
            raise SlicerError("parse_failed", f"切片产物解析失败：{exc}") from exc

        summary = summarize_project(project, plate_index)
        target_plate = summary.get("plate") or {}
        target_plate["filament_changes"] = _filament_changes(
            output, _plate_gcode_member(project, plate_index)
        )

        # 输出迁移：工作目录是临时的，产物必须搬去 out_dir（缺省系统临时目录）
        target_dir = Path(out_dir) if out_dir else Path(tempfile.gettempdir())
        target_dir.mkdir(parents=True, exist_ok=True)
        final_name = out_name or f"{source.stem}-plate{plate_index}.gcode.3mf"
        final_path = target_dir / final_name
        shutil.move(str(output), str(final_path))

        logger.info("切片完成：%.1fs → %s", elapsed, final_path.name)
        return {
            "output_path": str(final_path),
            "plate_index": plate_index,
            "elapsed_s": round(elapsed, 2),
            "slicer_version": summary.get("slicer_version"),
            "plate": target_plate,
            "plates": summary.get("plates"),
            "stdout": stdout_tail,
            "stderr": stderr_tail,
        }
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _plate_gcode_member(project: ThreeMFProject, plate_index: int | None) -> str | None:
    """从解析结果里取指定盘的 G-code 成员名；取不到返回 ``None``。"""
    if plate_index is None:
        return None
    plate = next((item for item in project.plates if item.index == plate_index), None)
    return plate.gcode_file if plate else None
