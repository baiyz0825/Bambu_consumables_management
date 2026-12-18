"""Bambu Studio 用户预设同步（T4-6，数字孪生）。

职责：读取本机 Bambu Studio 的**用户预设**（耗材 / 打印工艺 / 打印机配置），
提供列表 / 读取 / 外部改动检测 / 备份 / 恢复（回滚），供设置页查看与
后续任务（T5-3 校准数据写入）做安全的基线管理。

本机实测（macOS，BambuStudio-02.08.02.61）配置目录结构::

    ~/Library/Application Support/BambuStudio/
    ├── user/<account_id>/          # 每个登录账号一个子目录
    │   ├── filament/  *.json + *.info + base/   （耗材预设）
    │   ├── machine/   *.json + *.info + base/   （打印机配置预设）
    │   └── process/   *.json + *.info + base/   （打印工艺 = 「print」）
    ├── printers/BL-P001.json ...   （打印机型号系统定义）
    └── system/BBL/ ...             （官方系统预设，只读展示不在本期范围）

设计要点：

1. **路径定位**：``BAMBU_STUDIO_CONFIG_DIR``（显式）→ macOS 默认路径探测 →
   找不到抛 :class:`StudioSyncError`（``config_dir_not_found``，中文提示）；
   账号子目录自动挑选（预置 JSON 最多的优先）。
2. **类别映射**：API 口径 ``filament/print/machine/printer`` ↔ 目录
   ``filament/process/machine/printers``（Studio 的工艺预设目录名是
   ``process``，对用户暴露统一叫「print」）。
3. **路径安全**：预设名 / 备份名一律禁止 ``/`` ``\\`` ``..`` 与空串，
   杜绝穿越出配置目录 / 备份目录；返回的 ``file`` 字段只是文件名。
4. **外部改动检测**（T4-6b / T7-5，纯轮询）：``check_preset_changed`` 对比
   ``since_mtime`` 返回 ``changed``；应用侧每次 backup / restore / 校准写回
   记录「应用侧已知时间点」到共享 JSON（``STUDIO_APP_WRITE_STATE``，默认
   ``./data/studio_app_writes.json``，跨进程文件锁保护写入），此后同一文件
   mtime 再变大即 ``externally_modified=true``（Studio 手动保存过）——不引入
   后台线程 / 文件监听库，前端定时调 ``GET /studio/presets/changed`` 即可。
5. **备份 / 恢复**（T4-6c）：备份复制到应用数据目录
   ``data/studio_backups/``（``STUDIO_BACKUP_DIR`` 可覆盖），**不污染
   Studio 目录**；保留最近 ``STUDIO_BACKUP_KEEP``（默认 5）份，超出删最旧；
   恢复前自动再做一份「恢复前快照」（走同一轮转机制，随时可再回滚）。
6. **校准数据回写（T7-4）**：本模块负责预设 JSON 的读取 / 备份 / 恢复；
   校准字段校验、白名单写回与并发锁在 ``app.services.studio_calibration``，
   写回前强制调用 :func:`backup_preset`，写后调用 :func:`record_app_write`
   登记基线，保证外部改动检测口径一致。backup / restore 响应里的
   ``note`` 字段给出写回入口提示。

日志只记录路径与文件名，不打印预设正文内容（避免噪音，也便于脱敏）。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

from app.core.file_lock import CrossProcessLock

logger = logging.getLogger(__name__)

#: 配置目录显式路径的环境变量
CONFIG_DIR_ENV = "BAMBU_STUDIO_CONFIG_DIR"
#: 备份目录的环境变量（缺省 ``./data/studio_backups``，与 SQLite 数据目录同级）
BACKUP_DIR_ENV = "STUDIO_BACKUP_DIR"
#: 每个预设保留的备份份数环境变量
BACKUP_KEEP_ENV = "STUDIO_BACKUP_KEEP"
#: 应用侧 mtime 基线持久化文件路径环境变量（T7-5）
APP_WRITE_STATE_ENV = "STUDIO_APP_WRITE_STATE"
#: 默认应用侧 mtime 基线文件
DEFAULT_APP_WRITE_STATE = Path("./data/studio_app_writes.json")
#: 默认保留份数
DEFAULT_BACKUP_KEEP = 5

#: macOS 默认配置目录候选（按优先级；OrcaSlicer 同源结构留作变体）
_DEFAULT_CONFIG_CANDIDATES = (
    "~/Library/Application Support/BambuStudio",
    "~/Library/Application Support/OrcaSlicer",
)

#: API 类别 → 账号目录下的子目录名（printer 是顶层目录，见 CATEGORY_TO_DIR）
CATEGORY_TO_SUBDIR: dict[str, str] = {
    "filament": "filament",
    "print": "process",
    "machine": "machine",
}

#: 对外暴露的类别清单（status / 校验口径）
ALL_CATEGORIES: tuple[str, ...] = ("filament", "print", "machine", "printer")

#: 配置目录找不到的统一中文提示
CONFIG_NOT_FOUND_MESSAGE = (
    "未找到 Bambu Studio 配置目录，请安装 Bambu Studio 或在 BAMBU_STUDIO_CONFIG_DIR 配置路径"
)

#: backup / restore 响应附带的校准写回入口提示（T7-4 已实现）
_T53_NOTE = "校准结果写回使用 /studio/calibrations/write（写前强制备份，写后登记应用侧基线，可在校准记录中回滚）。"


class StudioSyncError(Exception):
    """预设同步流程的可预期失败。

    :param reason: ``config_dir_not_found`` / ``account_not_found`` /
        ``invalid_category`` / ``invalid_name`` / ``preset_not_found`` /
        ``invalid_preset`` / ``backup_not_found`` / ``io_failed``；
        API 层按 reason 映射 HTTP 状态码。
    :param message: 中文用户提示。
    """

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


# ---------------------------------------------------------------------------
# 目录定位
# ---------------------------------------------------------------------------


def _looks_like_config_dir(path: Path) -> bool:
    """目录里至少有 ``user/`` 或 ``printers/`` 之一才算 Studio 配置目录。"""
    return (path / "user").is_dir() or (path / "printers").is_dir()


def find_config_dir() -> Path:
    """定位 Bambu Studio 配置目录。

    顺序：``BAMBU_STUDIO_CONFIG_DIR``（显式）→ macOS 默认路径探测。
    找不到抛 :class:`StudioSyncError`（``config_dir_not_found``）。
    """
    explicit = os.environ.get(CONFIG_DIR_ENV, "").strip()
    if explicit:
        path = Path(explicit).expanduser()
        if path.is_dir() and _looks_like_config_dir(path):
            return path
        raise StudioSyncError(
            "config_dir_not_found",
            f"BAMBU_STUDIO_CONFIG_DIR 指定的路径不是 Bambu Studio 配置目录：{explicit}",
        )

    for candidate in _DEFAULT_CONFIG_CANDIDATES:
        path = Path(candidate).expanduser()
        if path.is_dir() and _looks_like_config_dir(path):
            return path

    raise StudioSyncError("config_dir_not_found", CONFIG_NOT_FOUND_MESSAGE)


def _pick_account_dir(config_dir: Path) -> Path | None:
    """挑选账号预设子目录（``user/<account_id>``）。

    规则：子目录内含 filament/machine/process 之一且预置 JSON 数最多的
    优先；并列取字典序第一个；一个都没有返回 ``None``。
    """
    user_root = config_dir / "user"
    if not user_root.is_dir():
        return None
    best: tuple[int, Path] | None = None
    for child in sorted(item for item in user_root.iterdir() if item.is_dir()):
        score = 0
        for subdir in CATEGORY_TO_SUBDIR.values():
            folder = child / subdir
            if folder.is_dir():
                score += sum(1 for item in folder.glob("*.json") if item.is_file())
        if score <= 0:
            continue
        if best is None or score > best[0]:
            best = (score, child)
    return best[1] if best else None


def _account_dir(config_dir: Path) -> Path:
    """取账号预设目录；找不到（未登录 / 目录为空）抛 ``account_not_found``。"""
    account = _pick_account_dir(config_dir)
    if account is None:
        raise StudioSyncError(
            "account_not_found",
            "配置目录下没有可用的用户预设账号目录（可能尚未在 Studio 登录或保存过预设）",
        )
    return account


def category_dir(
    category: str, *, config_dir: Path | None = None, account_dir: Path | None = None
) -> Path:
    """解析类别对应的实际目录（含路径安全之外的类别校验）。"""
    if category not in ALL_CATEGORIES:
        valid = "、".join(ALL_CATEGORIES)
        raise StudioSyncError("invalid_category", f"未知预设类别：{category}（可用：{valid}）")
    root = config_dir if config_dir is not None else find_config_dir()
    if category == "printer":
        return root / "printers"
    account = account_dir if account_dir is not None else _account_dir(root)
    return account / CATEGORY_TO_SUBDIR[category]


# ---------------------------------------------------------------------------
# 名称与文件安全
# ---------------------------------------------------------------------------


def _validate_name(name: str) -> str:
    """预设名清洗与安全校验：去首尾空白与 ``.json`` 后缀；禁止穿越。

    预设名允许空格与中文（本机实测存在 ``0.20mm Standard @BBL X1C - 拷贝``）。
    """
    text = (name or "").strip()
    if text.lower().endswith(".json"):
        text = text[: -len(".json")].strip()
    if not text:
        raise StudioSyncError("invalid_name", "预设名不能为空")
    if len(text) > 200:
        raise StudioSyncError("invalid_name", "预设名过长（最多 200 字符）")
    if "/" in text or "\\" in text or "\x00" in text:
        raise StudioSyncError("invalid_name", f"预设名不能包含路径分隔符：{name}")
    if text in (".", "..") or ".." in text:
        raise StudioSyncError("invalid_name", f"预设名不能包含相对路径片段：{name}")
    return text


def validate_preset_name(name: str) -> str:
    """公开的预设名清洗 / 校验入口（不访问文件系统）。"""
    return _validate_name(name)


def _validate_backup_file(backup: str) -> str:
    """备份文件名清洗与安全校验（只接受备份目录内的纯文件名）。"""
    text = (backup or "").strip()
    if not text:
        raise StudioSyncError("invalid_name", "备份文件名不能为空")
    if "/" in text or "\\" in text or "\x00" in text or ".." in text:
        raise StudioSyncError("invalid_name", f"备份文件名不能包含路径片段：{backup}")
    if not text.endswith(".bak"):
        raise StudioSyncError("invalid_name", f"备份文件名必须以 .bak 结尾：{backup}")
    if len(text) > 300:
        raise StudioSyncError("invalid_name", "备份文件名过长")
    return text


def _backup_stem(category: str, name: str) -> str:
    """备份文件名前缀：``<category>__<清洗后的预设名>``。

    预设名里的文件系统非法字符（``/`` 等）已在 :func:`_validate_name` 拒绝，
    这里再把冒号等 macOS / Windows 都敏感的字符替换掉，保证可作文件名。
    """
    cleaned = name.replace(":", "_").replace("?", "_").replace("*", "_").replace('"', "_")
    cleaned = cleaned.replace("<", "_").replace(">", "_").replace("|", "_")
    return f"{category}__{cleaned}"


# ---------------------------------------------------------------------------
# 预设读取
# ---------------------------------------------------------------------------


def list_presets(
    category: str, *, config_dir: Path | None = None, account_dir: Path | None = None
) -> list[dict]:
    """列出某类别下的用户预设（``*.json``，不含 ``base/`` 子目录）。

    返回项：``name``（去后缀的预设名）/ ``file``（文件名）/ ``mtime`` /
    ``size``；按名称排序。目录缺失（如尚未生成 ``printers/``）返回空列表。
    """
    folder = category_dir(category, config_dir=config_dir, account_dir=account_dir)
    if not folder.is_dir():
        return []
    items = []
    for path in sorted(folder.glob("*.json")):
        if not path.is_file():
            continue
        try:
            stat = path.stat()
        except OSError:
            continue  # 竞态删除等瞬时错误：跳过该文件，不拖垮整个列表
        items.append(
            {
                "name": path.stem,
                "file": path.name,
                "mtime": stat.st_mtime,
                "size": stat.st_size,
            }
        )
    return items


def preset_target_path(
    category: str, name: str, *, config_dir: Path | None = None
) -> Path:
    """类别 + 预设名 → 预设 JSON 路径（只做名称 / 类别校验，不要求文件存在）。

    供写回与「恢复已丢失预设」场景解析目标路径；需要确认文件存在时用
    :func:`_preset_path` 或调用方自行 ``is_file()``。
    """
    clean = _validate_name(name)
    folder = category_dir(category, config_dir=config_dir)
    return folder / f"{clean}.json"


def _preset_path(category: str, name: str, *, config_dir: Path | None = None) -> tuple[Path, Path]:
    """类别 + 预设名 → (预设 JSON 路径, 类别目录)；不存在抛 ``preset_not_found``。"""
    path = preset_target_path(category, name, config_dir=config_dir)
    if not path.is_file():
        raise StudioSyncError("preset_not_found", f"预设不存在：{category}/{path.stem}")
    return path, path.parent


def read_preset(
    category: str, name: str, *, config_dir: Path | None = None
) -> dict:
    """读取一个预设的 JSON 内容。

    非法 JSON / 顶层不是对象（Studio 预设恒为对象）抛
    ``invalid_preset``（API 层 422，中文提示）。
    """
    path, _ = _preset_path(category, name, config_dir=config_dir)
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise StudioSyncError("io_failed", f"读取预设文件失败：{path.name}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise StudioSyncError(
            "invalid_preset", f"预设文件不是有效的 JSON：{path.name}（{exc}）"
        ) from exc
    if not isinstance(data, dict):
        raise StudioSyncError(
            "invalid_preset", f"预设文件结构异常（顶层应为对象）：{path.name}"
        )
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    return {
        "category": category,
        "name": path.stem,
        "file": path.name,
        "mtime": mtime,
        "data": data,
    }


# ---------------------------------------------------------------------------
# 外部改动检测（T4-6b，纯轮询 + 应用侧时间点登记）
# ---------------------------------------------------------------------------

_write_lock = threading.Lock()
#: 绝对路径 → 应用侧最近一次 backup / restore / 校准写回时刻对应的文件 mtime
#: （进程内缓存；持久层是同目录下的 JSON 文件，跨进程可见）
_app_known_mtime: dict[str, float] = {}
#: 跨进程保护「读 JSON → 改 → 原子写」的锁
_state_file_lock = CrossProcessLock("studio_app_write_state")


def app_write_state_path() -> Path:
    """应用侧 mtime 基线文件：``STUDIO_APP_WRITE_STATE`` → 默认 ``./data/studio_app_writes.json``。"""
    explicit = os.environ.get(APP_WRITE_STATE_ENV, "").strip()
    return Path(explicit).expanduser() if explicit else DEFAULT_APP_WRITE_STATE


def _load_app_write_state() -> dict[str, float]:
    """读取持久化基线；文件缺失 / 损坏 / 结构异常时返回空字典（不拖垮预设操作）。"""
    path = app_write_state_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("Studio 应用侧时间点文件不可读（忽略）：%s（%s）", path.name, exc)
        return {}
    if not isinstance(data, dict):
        logger.warning("Studio 应用侧时间点文件结构异常（忽略）：%s", path.name)
        return {}
    result: dict[str, float] = {}
    for key, value in data.items():
        if (
            isinstance(key, str)
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
        ):
            result[key] = float(value)
    return result


def _save_app_write_state(state: dict[str, float]) -> None:
    """原子写持久化基线（临时文件 + fsync + os.replace）。"""
    path = app_write_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(state, ensure_ascii=False, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except OSError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def record_app_write(path: Path) -> float:
    """登记「应用侧已知时间点」（backup / restore / 校准写回后调用）。

    记录的是**文件当前 mtime**（应用侧操作后的基线），之后该文件 mtime 再
    变大即视为 Studio 外部改动。同步写共享 JSON 文件（跨进程），并更新
    进程内缓存；持久化失败时降级为进程内基线并记录 warning。返回记录的
    mtime，便于调用方复用。
    """
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    key = str(path.resolve())
    with _write_lock:
        _app_known_mtime[key] = mtime
        try:
            with _state_file_lock:
                state = _load_app_write_state()
                state[key] = mtime
                _save_app_write_state(state)
        except OSError as exc:
            logger.warning(
                "Studio 应用侧时间点持久化失败（仅保留进程内基线）：%s", exc
            )
    return mtime


def external_change_status(path: Path) -> dict:
    """计算单个文件的外部改动状态（合并共享 JSON 与进程内基线）。"""
    try:
        current = path.stat().st_mtime
    except OSError:
        current = None
    key = str(path.resolve())
    with _write_lock:
        known = _app_known_mtime.get(key)
    persisted = _load_app_write_state().get(key)
    if persisted is not None:
        known = persisted
        with _write_lock:
            _app_known_mtime[key] = persisted
    externally_modified = bool(
        current is not None and known is not None and current > known + 1e-6
    )
    return {
        "current_mtime": current,
        "last_app_known_mtime": known,
        "externally_modified": externally_modified,
    }


def reset_app_writes() -> None:
    """清空应用侧时间点登记与持久化文件（仅测试用）。"""
    with _write_lock:
        _app_known_mtime.clear()
    try:
        with _state_file_lock:
            state_path = app_write_state_path()
            if state_path.exists():
                state_path.unlink()
    except OSError as exc:
        logger.debug("清理 Studio 应用侧时间点文件失败：%s", exc)


def check_preset_changed(
    category: str, name: str, since_mtime: float | None = None, *, config_dir: Path | None = None
) -> dict:
    """冲突检测：对比 ``since_mtime`` + 应用侧登记，供前端轮询。

    - ``changed``：文件 mtime 大于调用方上次看到的 ``since_mtime``（首次
      查询 ``since_mtime=None`` 时以当前值回填、``changed=False``）；
    - ``externally_modified``：应用侧 backup/restore 之后 Studio 又保存过
      同一文件（mtime 超过应用侧登记的基线）。
    """
    path, _ = _preset_path(category, name, config_dir=config_dir)
    status = external_change_status(path)
    current = status["current_mtime"]
    changed = bool(
        since_mtime is not None and current is not None and current > float(since_mtime) + 1e-6
    )
    return {
        "category": category,
        "name": path.stem,
        "file": path.name,
        "changed": changed,
        "current_mtime": current,
        "last_app_known_mtime": status["last_app_known_mtime"],
        "externally_modified": status["externally_modified"],
    }


# ---------------------------------------------------------------------------
# 备份 / 恢复（T4-6c）
# ---------------------------------------------------------------------------


def backup_dir() -> Path:
    """备份根目录：``STUDIO_BACKUP_DIR`` → ``./data/studio_backups``。"""
    explicit = os.environ.get(BACKUP_DIR_ENV, "").strip()
    if explicit:
        return Path(explicit).expanduser()
    return Path("./data/studio_backups")


def _keep_count(keep: int | None) -> int:
    """轮转保留份数：参数 → ``STUDIO_BACKUP_KEEP`` → 默认 5；至少 1。"""
    if keep is not None:
        return max(1, int(keep))
    raw = os.environ.get(BACKUP_KEEP_ENV, "").strip()
    try:
        value = int(raw) if raw else DEFAULT_BACKUP_KEEP
    except ValueError:
        return DEFAULT_BACKUP_KEEP
    return value if value > 0 else DEFAULT_BACKUP_KEEP


def _backup_prefix(category: str, name: str) -> str:
    """该预设的备份文件名统一前缀（``list_backups`` / 轮转按它匹配）。"""
    return _backup_stem(category, name) + "."


def list_backups(
    category: str, name: str, *, config_dir: Path | None = None
) -> dict:
    """列出某预设的可用备份（新→旧），附当前预设 mtime 便于比对。"""
    clean = _validate_name(name)
    if category not in ALL_CATEGORIES:
        raise StudioSyncError("invalid_category", f"未知预设类别：{category}")
    prefix = _backup_prefix(category, clean)
    root = backup_dir()
    items: list[dict] = []
    if root.is_dir():
        for path in root.glob("*.bak"):
            if not path.is_file() or not path.name.startswith(prefix):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            items.append({"file": path.name, "mtime": stat.st_mtime, "size": stat.st_size})
    items.sort(key=lambda item: _backup_sort_key(root / item["file"], prefix), reverse=True)
    preset_mtime = None
    try:
        preset_path, _ = _preset_path(category, name, config_dir=config_dir)
        preset_mtime = preset_path.stat().st_mtime
    except StudioSyncError:
        preset_mtime = None  # 预设本体不存在（已恢复的典型场景）也要能列出备份
    return {
        "category": category,
        "name": clean,
        "preset_mtime": preset_mtime,
        "backups": items,
    }


def _backup_sort_key(path: Path, prefix: str) -> tuple[str, int]:
    """备份文件的时间排序键 ``(UTC时间戳, 同秒序号)``。

    文件名形态：``<prefix><UTC时间戳>-<4位序号>.bak``（序号同秒内递增）；
    无序号的旧文件名（历史遗留）视为该秒最早的一份。
    不能直接按文件名排序——后缀分隔符 ``.`` 的 ASCII 大于 ``-``，会让
    同秒的 ``-1`` ``-2`` 排到无序号的最早一份前面。
    """
    middle = path.name[len(prefix): -len(".bak")]
    stamp, sep, index = middle.rpartition("-")
    if sep and stamp and index.isdigit():
        try:
            return stamp, int(index)
        except ValueError:
            pass
    return middle, -1


def _rotate(prefix: str, root: Path, keep: int) -> int:
    """保留最新 ``keep`` 份，删除多余的；返回删除数（时间序见 :func:`_backup_sort_key`）。"""
    entries = sorted(
        (path for path in root.glob("*.bak") if path.is_file() and path.name.startswith(prefix)),
        key=lambda path: _backup_sort_key(path, prefix),
        reverse=True,
    )
    removed = 0
    for path in entries[keep:]:
        try:
            path.unlink()
            removed += 1
        except OSError as exc:
            logger.warning("备份轮转删除失败（忽略）：%s %s", path.name, exc)
    return removed


def _unique_backup_path(root: Path, stem: str) -> Path:
    """``<stem>.<UTC时间戳>-<4位序号>.bak``；序号在同秒内**只增不减**。

    序号按现有文件的最大值 +1（而不是挑空位）：轮转会删旧备份，若挑空位
    会复活一个「时间序上最老」的文件名，破坏 ``_backup_sort_key`` 的排序。
    """
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    prefix = f"{stem}.{stamp}-"
    highest = 0
    if root.is_dir():
        for path in root.iterdir():
            name = path.name
            if not name.startswith(prefix) or not name.endswith(".bak"):
                continue
            digits = name[len(prefix): -len(".bak")]
            if digits.isdigit():
                highest = max(highest, int(digits))
    return root / f"{prefix}{highest + 1:04d}.bak"


def backup_preset(
    category: str,
    name: str,
    *,
    config_dir: Path | None = None,
    keep: int | None = None,
) -> dict:
    """把一个预设复制到应用数据目录的备份区（只读复制，不改预设正文）。

    - 文件名：``<category>__<预设名>.<UTC时间戳>.bak``；
    - 轮转：保留最近 ``keep``（默认 ``STUDIO_BACKUP_KEEP`` / 5）份；
    - 同时登记应用侧时间点（此后 Studio 改动即可被检测）。
    """
    path, _ = _preset_path(category, name, config_dir=config_dir)
    clean = path.stem
    root = backup_dir()
    try:
        root.mkdir(parents=True, exist_ok=True)
        target = _unique_backup_path(root, _backup_stem(category, clean))
        # copyfile 而非 copy2：备份文件的 mtime 取「备份时刻」，轮转与
        # 列表排序才反映备份先后（copy2 会把预设的旧 mtime 带过来）
        shutil.copyfile(path, target)
    except OSError as exc:
        raise StudioSyncError("io_failed", f"备份预设失败：{path.name}（{exc}）") from exc

    keep_n = _keep_count(keep)
    removed = _rotate(_backup_prefix(category, clean), root, keep_n)
    remaining = sum(
        1
        for item in root.glob("*.bak")
        if item.is_file() and item.name.startswith(_backup_prefix(category, clean))
    )
    known_mtime = record_app_write(path)
    logger.info("预设已备份：%s → %s（清理 %d 份旧备份）", path.name, target.name, removed)
    return {
        "category": category,
        "name": clean,
        "preset_mtime": known_mtime,
        "backup_file": target.name,
        "backup_dir": str(root),
        "kept": remaining,
        "note": _T53_NOTE,
    }


def restore_preset(
    category: str,
    name: str,
    backup: str,
    *,
    config_dir: Path | None = None,
    keep: int | None = None,
) -> dict:
    """从指定备份恢复一个预设（覆盖前自动做「恢复前快照」）。

    - ``backup`` 只接受备份目录内的纯文件名（路径安全校验）；
    - 覆盖前若预设本体存在，先走一遍 :func:`backup_preset`（同样受轮转
      约束），保证「恢复错了还能再回滚」；
    - 恢复完成后登记应用侧时间点，外部改动检测口径刷新。
    """
    clean = _validate_name(name)
    backup_name = _validate_backup_file(backup)
    root = backup_dir()
    source = root / backup_name
    if not source.is_file():
        raise StudioSyncError(
            "backup_not_found", f"备份不存在：{backup_name}（备份目录：{root}）"
        )

    target = preset_target_path(category, name, config_dir=config_dir)

    # 恢复前快照：预设本体存在才做（恢复「丢失的预设」无需快照）
    snapshot = None
    if target.is_file():
        try:
            snapshot = backup_preset(category, name, config_dir=config_dir, keep=keep)
        except StudioSyncError as exc:
            # 快照失败不阻断恢复本体？——不。恢复是破坏性覆盖，快照失败应中止，
            # 让用户先解决备份目录问题（磁盘满等），避免不可回滚的覆盖。
            raise StudioSyncError("io_failed", f"恢复前快照失败，已中止恢复：{exc.message}") from exc

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        # copyfile：预设 mtime 取「恢复时刻」（外部改动检测基线从现在算起）
        shutil.copyfile(source, target)
    except OSError as exc:
        raise StudioSyncError("io_failed", f"恢复预设失败：{target.name}（{exc}）") from exc
    known_mtime = record_app_write(target)
    logger.info("预设已从备份恢复：%s ← %s", target.name, backup_name)
    return {
        "category": category,
        "name": clean,
        "restored": True,
        "backup_file": backup_name,
        "snapshot": snapshot.get("backup_file") if snapshot else None,
        "preset_mtime": known_mtime,
        "note": _T53_NOTE,
    }


# ---------------------------------------------------------------------------
# 状态（GET /studio/status 载荷）
# ---------------------------------------------------------------------------


def studio_status() -> dict:
    """配置目录可用性状态：是否找到 + 路径 + 账号 + 各类别预置数量。"""
    try:
        root = find_config_dir()
    except StudioSyncError as exc:
        return {"available": False, "path": None, "accounts": [], "categories": {}, "message": exc.message}

    account = _pick_account_dir(root)
    categories: dict[str, int] = {}
    for category in ALL_CATEGORIES:
        try:
            folder = category_dir(category, config_dir=root, account_dir=account)
        except StudioSyncError:
            categories[category] = 0
            continue
        categories[category] = (
            sum(1 for item in folder.glob("*.json") if item.is_file()) if folder.is_dir() else 0
        )
    return {
        "available": True,
        "path": str(root),
        "accounts": [account.name] if account else [],
        "categories": categories,
        "backup_dir": str(backup_dir()),
        "message": "Bambu Studio 配置目录就绪" if account else "配置目录已找到，但没有可用的用户预设账号目录",
    }
