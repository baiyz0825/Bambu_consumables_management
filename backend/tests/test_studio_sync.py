"""Bambu Studio 预设同步（T4-6）服务层 + 路由层测试。

用 tmp_path 构造假配置目录（真实结构：``user/<account>/{filament,machine,
process}`` + 顶层 ``printers/``，预设为真实形态的 JSON 对象），通过
``BAMBU_STUDIO_CONFIG_DIR`` / ``STUDIO_BACKUP_DIR`` 注入：

- 目录定位：env 显式 / 默认路径找不到 → ``config_dir_not_found`` 中文；
- 账号挑选：预置 JSON 最多的账号目录优先；
- 列表 / 读取：名称、mtime、大小；非法 JSON → ``invalid_preset``；
  路径安全（``..`` / ``/``）→ ``invalid_name``；
- 冲突检测：``since_mtime`` 变化 → ``changed``；应用侧 backup 后
  Studio 又保存（``os.utime`` 模拟）→ ``externally_modified``；
- 备份轮转：超出保留份数删最旧；恢复前自动快照；
- 恢复两阶段（路由层）：首调 ``require_confirm``、带码执行、码重用拒绝。

不依赖 pytest-asyncio（本组端点均为同步函数，直接调用）。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.api.routers import studio as studio_router
from app.api.routers.studio import BackupIn, RestoreIn
from app.services import studio_sync
from app.services.confirm_token import reset_used_tokens


# --------------------------------------------------------------------------- fixture 工具

_FILAMENT_PRESET = {
    "filament_extruder_variant": 1,
    "filament_flow_ratio": 0.98,
    "filament_settings_id": ["Tinmorry"],
    "from": "system",
    "inherits": "GFSG99_03",
    "name": "Tinmorry",
    "nozzle_temperature_range_high": 240,
    "nozzle_temperature_range_low": 190,
    "version": "02.08.02.61",
}


def _write_preset(folder: Path, name: str, data) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _make_config_dir(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    """真实形态的假配置目录；返回 (config_dir, filament_dir, machine_dir, process_dir)。"""
    root = tmp_path / "BambuStudio"
    # 账号 1001：预置多（应被挑选）
    filament = root / "user" / "1001" / "filament"
    machine = root / "user" / "1001" / "machine"
    process = root / "user" / "1001" / "process"
    _write_preset(filament, "Tinmorry", _FILAMENT_PRESET)
    _write_preset(filament, "Generic PETG Flow Rate Calibrated", {"name": "Generic PETG"})
    _write_preset(machine, "Bambu Lab A1 0.4 nozzle-byz", {"name": "Bambu Lab A1", "z_hop": [0, 0.4]})
    _write_preset(process, "0.20mm Standard @BBL A1", {"name": "0.20mm Standard", "sparse_infill_pattern": "grid"})
    # 非法 JSON 的预设（422 场景）
    bad = filament / "broken.json"
    bad.write_text("{not-json", encoding="utf-8")
    # 账号 2002：只有 1 个预置（不应被挑选）
    _write_preset(root / "user" / "2002" / "machine", "Other", {"name": "Other"})
    # 顶层 printers/（printer 类别）
    _write_preset(root / "printers", "BL-P001", {"model": "BL-P001"})
    return root, filament, machine, process


def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path]:
    config = tmp_path / "BambuStudio"
    backups = tmp_path / "backups"
    monkeypatch.setenv(studio_sync.CONFIG_DIR_ENV, str(config))
    monkeypatch.setenv(studio_sync.BACKUP_DIR_ENV, str(backups))
    monkeypatch.delenv(studio_sync.BACKUP_KEEP_ENV, raising=False)
    return config, backups


@pytest.fixture(autouse=True)
def _clean_registry():
    studio_sync.reset_app_writes()
    reset_used_tokens()  # 同秒 + 同参数会签发出相同的确认码，隔离已用码集合
    yield
    studio_sync.reset_app_writes()
    reset_used_tokens()


def _bump_mtime(path: Path, offset: float = 10.0) -> float:
    """模拟 Studio 手动保存：把 mtime 推到未来并返回新值。"""
    new = time.time() + offset
    os.utime(path, (new, new))
    return new


# --------------------------------------------------------------------------- 目录定位


class TestConfigDir:
    def test_env_override(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        root, *_ = _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        assert studio_sync.find_config_dir() == root

    def test_env_bad_path(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setenv(studio_sync.CONFIG_DIR_ENV, str(tmp_path / "nowhere"))
        with pytest.raises(studio_sync.StudioSyncError) as excinfo:
            studio_sync.find_config_dir()
        assert excinfo.value.reason == "config_dir_not_found"
        assert "BAMBU_STUDIO_CONFIG_DIR" in excinfo.value.message

    def test_not_found_message(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.delenv(studio_sync.CONFIG_DIR_ENV, raising=False)
        monkeypatch.setattr(studio_sync, "_DEFAULT_CONFIG_CANDIDATES", ())
        with pytest.raises(studio_sync.StudioSyncError) as excinfo:
            studio_sync.find_config_dir()
        assert studio_sync.CONFIG_NOT_FOUND_MESSAGE in excinfo.value.message

    def test_default_candidate_probe(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """默认路径探测：把候选指到假目录后应能找到。"""
        root, *_ = _make_config_dir(tmp_path)
        monkeypatch.delenv(studio_sync.CONFIG_DIR_ENV, raising=False)
        monkeypatch.setattr(studio_sync, "_DEFAULT_CONFIG_CANDIDATES", (str(root),))
        assert studio_sync.find_config_dir() == root

    def test_account_pick_prefers_richer(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        account = studio_sync._account_dir(studio_sync.find_config_dir())
        assert account.name == "1001"


# --------------------------------------------------------------------------- 列表 / 读取


class TestListAndRead:
    def test_list_presets(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        items = studio_sync.list_presets("filament")
        names = [item["name"] for item in items]
        assert names == sorted(names)
        assert "Tinmorry" in names and "broken" in names
        first = items[0]
        assert first["file"].endswith(".json")
        assert first["mtime"] > 0 and first["size"] > 0

    def test_list_printer_category_maps_top_level(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        names = [item["name"] for item in studio_sync.list_presets("printer")]
        assert names == ["BL-P001"]

    def test_list_unknown_category(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _env(monkeypatch, tmp_path)
        with pytest.raises(studio_sync.StudioSyncError) as excinfo:
            studio_sync.list_presets("nozzle")
        assert excinfo.value.reason == "invalid_category"

    def test_read_preset(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        result = studio_sync.read_preset("filament", "Tinmorry")
        assert result["name"] == "Tinmorry"
        assert result["file"] == "Tinmorry.json"
        assert result["data"]["filament_flow_ratio"] == 0.98

    def test_read_preset_accepts_json_suffix(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        assert studio_sync.read_preset("filament", "Tinmorry.json")["name"] == "Tinmorry"

    def test_read_invalid_json(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        with pytest.raises(studio_sync.StudioSyncError) as excinfo:
            studio_sync.read_preset("filament", "broken")
        assert excinfo.value.reason == "invalid_preset"
        assert "JSON" in excinfo.value.message

    def test_read_non_object_json(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        root, *_ = _make_config_dir(tmp_path)
        (root / "user" / "1001" / "filament" / "array.json").write_text("[1,2]", encoding="utf-8")
        _env(monkeypatch, tmp_path)
        with pytest.raises(studio_sync.StudioSyncError) as excinfo:
            studio_sync.read_preset("filament", "array")
        assert excinfo.value.reason == "invalid_preset"

    def test_read_missing(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        with pytest.raises(studio_sync.StudioSyncError) as excinfo:
            studio_sync.read_preset("filament", "不存在")
        assert excinfo.value.reason == "preset_not_found"

    @pytest.mark.parametrize("bad", ["../escape", "a/b", "..", "", "x\\y"])
    def test_name_path_safety(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bad: str) -> None:
        _env(monkeypatch, tmp_path)
        with pytest.raises(studio_sync.StudioSyncError) as excinfo:
            studio_sync.read_preset("filament", bad)
        assert excinfo.value.reason == "invalid_name"


# --------------------------------------------------------------------------- 冲突检测


class TestChangedDetection:
    def test_first_call_fills_baseline(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        result = studio_sync.check_preset_changed("filament", "Tinmorry", None)
        assert result["changed"] is False
        assert result["current_mtime"] is not None

    def test_mtime_bump_detected(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        root, filament, *_ = _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        since = studio_sync.check_preset_changed("filament", "Tinmorry", None)["current_mtime"]
        new_mtime = _bump_mtime(filament / "Tinmorry.json")
        result = studio_sync.check_preset_changed("filament", "Tinmorry", since)
        assert result["changed"] is True
        assert result["current_mtime"] == pytest.approx(new_mtime)

    def test_externally_modified_after_app_backup(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        root, filament, *_ = _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        # 应用侧备份（登记基线）→ 尚未外部修改
        studio_sync.backup_preset("filament", "Tinmorry")
        before = studio_sync.check_preset_changed("filament", "Tinmorry", None)
        assert before["externally_modified"] is False
        # Studio 手动保存（mtime 变化）→ externally_modified
        _bump_mtime(filament / "Tinmorry.json")
        after = studio_sync.check_preset_changed("filament", "Tinmorry", None)
        assert after["externally_modified"] is True

    def test_restore_refreshes_baseline(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        root, filament, *_ = _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        backup = studio_sync.backup_preset("filament", "Tinmorry")["backup_file"]
        _bump_mtime(filament / "Tinmorry.json")  # Studio 改动 → external
        assert studio_sync.check_preset_changed("filament", "Tinmorry", None)["externally_modified"]
        # 应用恢复 → 基线刷新 → 不再标记外部修改
        studio_sync.restore_preset("filament", "Tinmorry", backup)
        assert not studio_sync.check_preset_changed("filament", "Tinmorry", None)["externally_modified"]

    def test_missing_preset_changed(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        with pytest.raises(studio_sync.StudioSyncError) as excinfo:
            studio_sync.check_preset_changed("filament", "缺失", 1.0)
        assert excinfo.value.reason == "preset_not_found"


# --------------------------------------------------------------------------- 备份 / 恢复


class TestBackupRestore:
    def test_backup_creates_and_lists(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _make_config_dir(tmp_path)
        _, backups = _env(monkeypatch, tmp_path)
        result = studio_sync.backup_preset("filament", "Tinmorry")
        assert result["backup_file"].startswith("filament__Tinmorry.")
        assert result["backup_file"].endswith(".bak")
        assert (backups / result["backup_file"]).is_file()
        assert result["kept"] == 1
        listed = studio_sync.list_backups("filament", "Tinmorry")
        assert [item["file"] for item in listed["backups"]] == [result["backup_file"]]

    def test_backup_rotation_keeps_n(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _make_config_dir(tmp_path)
        _, backups = _env(monkeypatch, tmp_path)
        files = []
        for index in range(5):
            result = studio_sync.backup_preset("filament", "Tinmorry", keep=2)
            files.append(result["backup_file"])
        listed = [item["file"] for item in studio_sync.list_backups("filament", "Tinmorry")["backups"]]
        assert len(listed) == 2
        # 最新的两份保留（前 3 份被轮转删除）
        assert set(listed) == set(files[-2:])
        assert not any((backups / name).exists() for name in files[:3])

    def test_backup_missing_preset(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        with pytest.raises(studio_sync.StudioSyncError) as excinfo:
            studio_sync.backup_preset("filament", "缺失")
        assert excinfo.value.reason == "preset_not_found"

    def test_restore_content_and_snapshot(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        root, filament, *_ = _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        backup = studio_sync.backup_preset("filament", "Tinmorry")["backup_file"]
        original = (filament / "Tinmorry.json").read_text(encoding="utf-8")
        # Studio 侧改动（模拟外部覆盖）
        (filament / "Tinmorry.json").write_text(
            json.dumps({**_FILAMENT_PRESET, "filament_flow_ratio": 1.23}), encoding="utf-8"
        )
        result = studio_sync.restore_preset("filament", "Tinmorry", backup)
        assert result["restored"] is True
        assert result["snapshot"]  # 恢复前快照存在，可再回滚
        assert json.loads((filament / "Tinmorry.json").read_text(encoding="utf-8")) == _FILAMENT_PRESET
        snapshot_path = tmp_path / "backups" / result["snapshot"]
        assert snapshot_path.is_file()

    def test_restore_missing_backup(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        with pytest.raises(studio_sync.StudioSyncError) as excinfo:
            studio_sync.restore_preset("filament", "Tinmorry", "nope.bak")
        assert excinfo.value.reason == "backup_not_found"

    def test_restore_bad_backup_name(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        with pytest.raises(studio_sync.StudioSyncError) as excinfo:
            studio_sync.restore_preset("filament", "Tinmorry", "../evil.bak")
        assert excinfo.value.reason == "invalid_name"

    def test_restore_missing_preset_from_backup(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """预设被删除后仍可从备份恢复（不再要求目标文件先存在）。"""
        _, filament, *_ = _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        backup = studio_sync.backup_preset("filament", "Tinmorry")["backup_file"]
        (filament / "Tinmorry.json").unlink()
        result = studio_sync.restore_preset("filament", "Tinmorry", backup)
        assert result["restored"] is True
        assert result["snapshot"] is None
        assert json.loads((filament / "Tinmorry.json").read_text(encoding="utf-8")) == _FILAMENT_PRESET
        assert studio_sync.external_change_status(filament / "Tinmorry.json")["externally_modified"] is False

    def test_restore_note_points_to_calibration_write(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """backup / restore 响应都带 T7-4 校准写回入口提示。"""
        _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        backup_result = studio_sync.backup_preset("filament", "Tinmorry")
        assert "/studio/calibrations/write" in backup_result["note"]
        restore_result = studio_sync.restore_preset(
            "filament", "Tinmorry", backup_result["backup_file"]
        )
        assert "/studio/calibrations/write" in restore_result["note"]


# --------------------------------------------------------------------------- 状态


class TestStatus:
    def test_status_available(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        payload = studio_sync.studio_status()
        assert payload["available"] is True
        assert payload["accounts"] == ["1001"]
        assert payload["categories"]["filament"] == 3  # 含非法 JSON 的 broken
        assert payload["categories"]["printer"] == 1

    def test_status_unavailable(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.delenv(studio_sync.CONFIG_DIR_ENV, raising=False)
        monkeypatch.setattr(studio_sync, "_DEFAULT_CONFIG_CANDIDATES", ())
        payload = studio_sync.studio_status()
        assert payload["available"] is False
        assert studio_sync.CONFIG_NOT_FOUND_MESSAGE in payload["message"]


# --------------------------------------------------------------------------- 路由层


class TestRouterEndpoints:
    def test_status_endpoint(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        payload = studio_router.get_status()
        assert payload["available"] is True

    def test_list_endpoint_error_mapping(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        assert studio_router.list_presets("filament")["category"] == "filament"
        with pytest.raises(HTTPException) as excinfo:
            studio_router.list_presets("nozzle")
        assert excinfo.value.status_code == 422

    def test_config_dir_missing_maps_503(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv(studio_sync.CONFIG_DIR_ENV, str(tmp_path / "nope"))
        with pytest.raises(HTTPException) as excinfo:
            studio_router.list_presets("filament")
        assert excinfo.value.status_code == 503

    def test_read_endpoint_404(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        with pytest.raises(HTTPException) as excinfo:
            studio_router.read_preset("filament", "缺失")
        assert excinfo.value.status_code == 404

    def test_changed_endpoint(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _make_config_dir(tmp_path)
        _, _ = _env(monkeypatch, tmp_path)
        first = studio_router.check_changed("filament", "Tinmorry", None)
        assert first["changed"] is False
        with pytest.raises(HTTPException) as excinfo:
            studio_router.check_changed("filament", "缺失", 1.0)
        assert excinfo.value.status_code == 404

    def test_backup_endpoint(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        result = studio_router.backup_preset(BackupIn(category="filament", name="Tinmorry"))
        assert result["backup_file"].endswith(".bak")

    def test_restore_two_phase_flow(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """首调 require_confirm → 带码执行 → 同码重放拒绝（重放检测）。"""
        root, filament, *_ = _make_config_dir(tmp_path)
        _, backups = _env(monkeypatch, tmp_path)
        backup = studio_sync.backup_preset("filament", "Tinmorry")["backup_file"]
        (filament / "Tinmorry.json").write_text('{"name":"改动后"}', encoding="utf-8")

        # 首调（无确认码）：不执行，返回确认信息
        first = studio_router.restore_preset(
            RestoreIn(category="filament", name="Tinmorry", backup=backup)
        )
        assert first["require_confirm"] is True
        assert "覆盖" in first["impact"]
        token = first["confirm_token"]
        assert (filament / "Tinmorry.json").read_text(encoding="utf-8") == '{"name":"改动后"}'

        # 带码二次调用：真正恢复
        second = studio_router.restore_preset(
            RestoreIn(category="filament", name="Tinmorry", backup=backup, confirm_token=token)
        )
        assert second["restored"] is True
        assert json.loads((filament / "Tinmorry.json").read_text(encoding="utf-8")) == _FILAMENT_PRESET

        # 同码重放：拒绝（已消费）
        with pytest.raises(HTTPException) as excinfo:
            studio_router.restore_preset(
                RestoreIn(category="filament", name="Tinmorry", backup=backup, confirm_token=token)
            )
        assert excinfo.value.status_code == 400

    def test_restore_first_call_does_not_consume_on_failure(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """执行失败（备份缺失）时**不烧码**：修好同名备份后原码仍可用。

        注意确认码绑定了参数摘要（含备份文件名），换一个备份名必须重新
        首调——这是 T4-3 绑定语义，不是本用例的目标。
        """
        root, filament, *_ = _make_config_dir(tmp_path)
        _, backups = _env(monkeypatch, tmp_path)
        real = studio_sync.backup_preset("filament", "Tinmorry")["backup_file"]
        # 模拟备份目录被动过：备份文件消失
        (backups / real).unlink()
        assert not (backups / real).exists()

        first = studio_router.restore_preset(
            RestoreIn(category="filament", name="Tinmorry", backup=real)
        )
        token = first["confirm_token"]
        with pytest.raises(HTTPException) as excinfo:
            studio_router.restore_preset(
                RestoreIn(category="filament", name="Tinmorry", backup=real, confirm_token=token)
            )
        assert excinfo.value.status_code == 404

        # 备份「回来了」（同名文件重新出现）→ 原码仍有效（预检失败未消费）
        _write_preset(backups.parent / "seed", "seed", {"name": "seed"})
        import shutil as _shutil

        _shutil.copyfile(backups.parent / "seed" / "seed.json", backups / real)
        result = studio_router.restore_preset(
            RestoreIn(category="filament", name="Tinmorry", backup=real, confirm_token=token)
        )
        assert result["restored"] is True

    def test_restore_backups_endpoint(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        studio_sync.backup_preset("filament", "Tinmorry")
        listed = studio_router.list_backups("filament", "Tinmorry")
        assert len(listed["backups"]) == 1
        assert listed["preset_mtime"] is not None
