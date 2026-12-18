"""T7-4 校准结果与 Studio 预设写回闭环测试。

覆盖三层：

1. 服务层纯函数：字段白名单 / 范围 / 类型推断 / 形态兼容（Studio 2.x 的
   字符串数组与标量样本）/ before-after 补丁；
2. 服务层文件写回：强制备份、损坏 JSON、备份失败、原子写失败、并发锁、
   expected_mtime 乐观并发、写后基线登记、外部改动检测、回滚（含预设被删）；
3. 路由层 + 内存 SQLite：两阶段确认、过期 / 重放 / 参数不匹配、失败不烧码、
   记录落库与查询、记录回滚与重复回滚拒绝。

不依赖 pytest-asyncio（协程场景用 ``asyncio.run`` 驱动）。
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.routers import studio as studio_router
from app.api.routers.studio import CalibrationRollbackIn, CalibrationWriteIn
from app.db import models  # noqa: F401  注册全部模型
from app.db.base import Base
from app.db.models.studio_calibration import StudioCalibration
from app.services import studio_calibration, studio_sync
from app.services.confirm_token import (
    issue_confirm_token,
    reset_used_tokens,
    token_is_used,
)
from app.services.studio_calibration import StudioSyncError


_REAL_PRESET = {
    "filament_extruder_variant": ["Direct Drive Standard"],
    "filament_flow_ratio": ["0.92", "0.92"],
    "nozzle_temperature": ["240"],
    "nozzle_temperature_initial_layer": ["250"],
    "nozzle_temperature_range_low": ["190"],
    "nozzle_temperature_range_high": ["240"],
    "pressure_advance": ["0.02"],
    "from": "User",
    "inherits": "Generic PETG @BBL A1",
    "name": "Tinmorry",
    "version": "2.3.0.2",
}

_SCALAR_PRESET = {
    "filament_flow_ratio": 0.98,
    "nozzle_temperature_range_high": 240,
    "nozzle_temperature_range_low": 190,
    "from": "system",
    "name": "Scalar PLA",
}


def _write_json(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def _make_config_dir(tmp_path: Path) -> tuple[Path, Path]:
    """构造假 Studio 配置目录；返回 (config_dir, filament_dir)。"""
    root = tmp_path / "BambuStudio"
    filament = root / "user" / "1001" / "filament"
    _write_json(filament / "Tinmorry.json", _REAL_PRESET)
    _write_json(filament / "Scalar PLA.json", _SCALAR_PRESET)
    _write_json(filament / "NoCal.json", {"name": "NoCal", "from": "User"})
    (filament / "Broken.json").write_text("{not-json", encoding="utf-8")
    _write_json(root / "user" / "1001" / "process" / "0.20mm.json", {"name": "0.20mm"})
    return root, filament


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
    reset_used_tokens()
    yield
    studio_sync.reset_app_writes()
    reset_used_tokens()


def _bump_mtime(path: Path, offset: float = 10.0) -> float:
    new = time.time() + offset
    os.utime(path, (new, new))
    return new


def _expect_error(reason: str, func, *args, **kwargs) -> StudioSyncError:
    with pytest.raises(StudioSyncError) as excinfo:
        func(*args, **kwargs)
    assert excinfo.value.reason == reason, excinfo.value.message
    return excinfo.value


# ---------------------------------------------------------------------------
# 服务层：校验、类型与补丁
# ---------------------------------------------------------------------------


class TestValidation:
    def test_cleans_and_orders_values_by_whitelist(self) -> None:
        cleaned = studio_calibration.validate_calibration_values(
            {"pressure_advance": 0.02, "nozzle_temperature": 235}
        )
        assert list(cleaned) == ["nozzle_temperature", "pressure_advance"]
        assert cleaned == {"nozzle_temperature": 235, "pressure_advance": 0.02}

    def test_rejects_empty_and_unknown_fields(self) -> None:
        err = _expect_error(
            "invalid_calibration_value",
            studio_calibration.validate_calibration_values,
            {},
        )
        assert "至少填写" in err.message
        _expect_error(
            "invalid_calibration_field",
            studio_calibration.validate_calibration_values,
            {"evil_key": 1},
        )

    @pytest.mark.parametrize("raw", ["0.98", True, float("nan"), float("inf"), None])
    def test_rejects_non_numeric_or_non_finite(self, raw: Any) -> None:
        _expect_error(
            "invalid_calibration_value",
            studio_calibration.validate_calibration_values,
            {"filament_flow_ratio": raw},
        )

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("filament_flow_ratio", 0.49),
            ("filament_flow_ratio", 1.51),
            ("pressure_advance", -0.001),
            ("pressure_advance", 0.201),
            ("nozzle_temperature", 149),
            ("nozzle_temperature", 351),
        ],
    )
    def test_rejects_out_of_range(self, field: str, value: float) -> None:
        err = _expect_error(
            "invalid_calibration_value",
            studio_calibration.validate_calibration_values,
            {field: value},
        )
        assert studio_calibration.CALIBRATION_FIELDS[field]["label"] in err.message

    def test_temperature_must_be_integer(self) -> None:
        _expect_error(
            "invalid_calibration_value",
            studio_calibration.validate_calibration_values,
            {"nozzle_temperature": 235.5},
        )
        assert studio_calibration.validate_calibration_values({"nozzle_temperature": 235.0}) == {
            "nozzle_temperature": 235
        }

    def test_infers_and_validates_calibration_type(self) -> None:
        resolve = studio_calibration.resolve_calibration_type
        assert resolve(None, {"nozzle_temperature": 235}) == "temperature"
        assert resolve(None, {"filament_flow_ratio": 0.98}) == "flow"
        assert resolve(None, {"pressure_advance": 0.02}) == "pressure_advance"
        assert resolve(
            None, {"nozzle_temperature": 235, "filament_flow_ratio": 0.98}
        ) == "combined"
        assert resolve("combined", {"nozzle_temperature": 235}) == "combined"
        assert resolve("other", {"filament_flow_ratio": 0.98}) == "other"

        err = _expect_error(
            "invalid_calibration_type",
            resolve,
            "flow",
            {"nozzle_temperature": 235},
        )
        assert "不包含字段" in err.message
        _expect_error("invalid_calibration_type", resolve, "nope", {"nozzle_temperature": 235})

    def test_note_normalization(self) -> None:
        assert studio_calibration.normalize_note("  hello  ") == "hello"
        assert studio_calibration.normalize_note("   ") is None
        assert studio_calibration.normalize_note(None) is None
        _expect_error(
            "invalid_calibration_note",
            studio_calibration.normalize_note,
            "x" * (studio_calibration.MAX_NOTE_LENGTH + 1),
        )
        _expect_error("invalid_calibration_note", studio_calibration.normalize_note, 123)


class TestPatchAndEncoding:
    def test_real_studio_array_shape_is_preserved(self) -> None:
        patch = studio_calibration.build_preset_patch(
            _REAL_PRESET,
            {
                "nozzle_temperature": 235,
                "filament_flow_ratio": 0.98,
                "pressure_advance": 0.025,
            },
        )
        data = patch["data"]
        assert data["nozzle_temperature"] == ["235"]
        # 多元素数组保持长度与字符串元素类型
        assert data["filament_flow_ratio"] == ["0.98", "0.98"]
        assert data["pressure_advance"] == ["0.025"]
        assert data["name"] == "Tinmorry"
        assert data["inherits"] == "Generic PETG @BBL A1"
        assert data["version"] == "2.3.0.2"
        assert patch["calibration_type"] == "combined"
        assert patch["before"] == {
            "nozzle_temperature": 240.0,
            "filament_flow_ratio": 0.92,
            "pressure_advance": 0.02,
        }
        assert patch["after"] == {
            "nozzle_temperature": 235,
            "filament_flow_ratio": 0.98,
            "pressure_advance": 0.025,
        }
        assert [item["field"] for item in patch["changes"]] == [
            "nozzle_temperature",
            "filament_flow_ratio",
            "pressure_advance",
        ]
        # 输入对象不被修改
        assert _REAL_PRESET["nozzle_temperature"] == ["240"]
        assert _REAL_PRESET["filament_flow_ratio"] == ["0.92", "0.92"]

    def test_scalar_shape_is_preserved(self) -> None:
        patch = studio_calibration.build_preset_patch(
            _SCALAR_PRESET,
            {"filament_flow_ratio": 0.95, "nozzle_temperature_range_high": 235},
        )
        data = patch["data"]
        assert data["filament_flow_ratio"] == 0.95
        assert data["nozzle_temperature_range_high"] == 235
        assert isinstance(data["nozzle_temperature_range_high"], int)
        assert data["name"] == "Scalar PLA"
        assert patch["calibration_type"] == "combined"
        assert patch["before"] == {
            "nozzle_temperature_range_high": 240.0,
            "filament_flow_ratio": 0.98,
        }

    def test_missing_field_defaults_to_studio_string_array(self) -> None:
        patch = studio_calibration.build_preset_patch(
            {"name": "NoCal"}, {"nozzle_temperature": 220}
        )
        assert patch["data"]["nozzle_temperature"] == ["220"]
        assert patch["before"] == {"nozzle_temperature": None}
        assert patch["after"] == {"nozzle_temperature": 220}

    def test_extract_values_from_both_shapes(self) -> None:
        real = studio_calibration.extract_calibration_values(_REAL_PRESET)
        assert real["nozzle_temperature"] == 240.0
        assert real["filament_flow_ratio"] == 0.92  # 多元素取第一项
        assert real["pressure_advance"] == 0.02
        scalar = studio_calibration.extract_calibration_values(_SCALAR_PRESET)
        assert scalar["filament_flow_ratio"] == 0.98
        assert scalar["nozzle_temperature"] is None
        assert scalar["pressure_advance"] is None
        broken = studio_calibration.extract_calibration_values(
            {"filament_flow_ratio": ["not-a-number"], "pressure_advance": []}
        )
        assert broken["filament_flow_ratio"] is None
        assert broken["pressure_advance"] is None

    def test_format_number_and_changes_text(self) -> None:
        fmt = studio_calibration.format_number
        assert fmt(240.0, True) == "240"
        assert fmt(0.98) == "0.98"
        assert fmt(0.02) == "0.02"
        assert fmt(0.967575) == "0.967575"
        text = studio_calibration.format_changes_text(
            [
                {
                    "field": "nozzle_temperature",
                    "label": "喷嘴温度",
                    "unit": "°C",
                    "before": 240.0,
                    "after": 235.0,
                },
                {
                    "field": "pressure_advance",
                    "label": "压力提前量（PA）",
                    "unit": "",
                    "before": None,
                    "after": 0.025,
                },
            ]
        )
        assert text == "喷嘴温度：240 °C → 235 °C；压力提前量（PA）：— → 0.025"


# ---------------------------------------------------------------------------
# 服务层：文件写回
# ---------------------------------------------------------------------------


class TestWriteCalibration:
    def test_success_backs_up_writes_and_registers_baseline(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _, filament = _make_config_dir(tmp_path)
        _, backups = _env(monkeypatch, tmp_path)
        path = filament / "Tinmorry.json"
        before_mtime = path.stat().st_mtime

        result = studio_calibration.write_calibration(
            "filament",
            "Tinmorry",
            {"nozzle_temperature": 235, "filament_flow_ratio": 0.98},
            calibration_type="combined",
            note="  温度塔 + 流量校准  ",
            expected_mtime=before_mtime,
        )

        assert result["name"] == "Tinmorry"
        assert result["calibration_type"] == "combined"
        assert result["note"] == "温度塔 + 流量校准"
        assert result["before"]["nozzle_temperature"] == 240.0
        assert result["after"]["nozzle_temperature"] == 235
        assert result["backup_file"].startswith("filament__Tinmorry.")
        assert result["backup_file"].endswith(".bak")
        assert (backups / result["backup_file"]).is_file()
        assert "回滚" in result["rollback_hint"]
        assert result["backup_file"] in result["rollback_hint"]

        # 备份保存的是写回前原文
        backup_data = json.loads((backups / result["backup_file"]).read_text(encoding="utf-8"))
        assert backup_data == _REAL_PRESET

        written = json.loads(path.read_text(encoding="utf-8"))
        assert written["nozzle_temperature"] == ["235"]
        assert written["filament_flow_ratio"] == ["0.98", "0.98"]
        assert written["pressure_advance"] == ["0.02"]  # 未请求字段不动
        assert written["name"] == "Tinmorry"

        status = studio_sync.external_change_status(path)
        assert status["last_app_known_mtime"] == pytest.approx(result["preset_mtime"])
        assert status["externally_modified"] is False
        changed = studio_sync.check_preset_changed(
            "filament", "Tinmorry", since_mtime=result["preset_mtime"]
        )
        assert changed["changed"] is False
        assert changed["externally_modified"] is False

    def test_corrupt_json_aborts_without_backup_or_change(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _, filament = _make_config_dir(tmp_path)
        _, backups = _env(monkeypatch, tmp_path)
        broken = filament / "Broken.json"
        original = broken.read_text(encoding="utf-8")

        _expect_error(
            "invalid_preset",
            studio_calibration.write_calibration,
            "filament",
            "Broken",
            {"nozzle_temperature": 230},
        )
        assert broken.read_text(encoding="utf-8") == original
        assert not backups.exists() or not list(backups.glob("*.bak"))

    def test_backup_failure_aborts_before_write(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _, filament = _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        path = filament / "Tinmorry.json"
        original = path.read_text(encoding="utf-8")

        def fail_backup(*args, **kwargs):
            raise StudioSyncError("io_failed", "磁盘已满")

        monkeypatch.setattr(studio_sync, "backup_preset", fail_backup)
        err = _expect_error(
            "io_failed",
            studio_calibration.write_calibration,
            "filament",
            "Tinmorry",
            {"nozzle_temperature": 230},
        )
        assert "磁盘已满" in err.message
        assert path.read_text(encoding="utf-8") == original

    def test_atomic_replace_failure_keeps_original_and_cleans_temp(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _, filament = _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        path = filament / "Tinmorry.json"
        original = path.read_text(encoding="utf-8")

        def fail_replace(src, dst):
            raise OSError("replace failed")

        monkeypatch.setattr(studio_calibration.os, "replace", fail_replace)
        _expect_error(
            "io_failed",
            studio_calibration.write_calibration,
            "filament",
            "Tinmorry",
            {"nozzle_temperature": 230},
        )
        assert path.read_text(encoding="utf-8") == original
        assert not list(filament.glob("*.tmp"))
        assert not list(filament.glob(".*.tmp"))

    def test_missing_preset_and_wrong_category(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        _expect_error(
            "preset_not_found",
            studio_calibration.write_calibration,
            "filament",
            "Missing",
            {"nozzle_temperature": 230},
        )
        _expect_error(
            "invalid_category",
            studio_calibration.write_calibration,
            "print",
            "0.20mm",
            {"nozzle_temperature": 230},
        )

    def test_concurrent_write_lock_rejects_then_recovers(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _, filament = _make_config_dir(tmp_path)
        _, backups = _env(monkeypatch, tmp_path)
        path = filament / "Tinmorry.json"
        original = path.read_text(encoding="utf-8")

        lock = studio_calibration._write_lock_for(path)
        assert lock.acquire(blocking=False)
        try:
            _expect_error(
                "write_locked",
                studio_calibration.write_calibration,
                "filament",
                "Tinmorry",
                {"nozzle_temperature": 230},
            )
            assert path.read_text(encoding="utf-8") == original
            assert not backups.exists() or not list(backups.glob("*.bak"))
        finally:
            lock.release()

        result = studio_calibration.write_calibration(
            "filament", "Tinmorry", {"nozzle_temperature": 230}
        )
        assert result["after"] == {"nozzle_temperature": 230}

    def test_expected_mtime_conflict(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _, filament = _make_config_dir(tmp_path)
        _, backups = _env(monkeypatch, tmp_path)
        path = filament / "Tinmorry.json"
        original = path.read_text(encoding="utf-8")
        stale = path.stat().st_mtime + 10

        _expect_error(
            "preset_conflict",
            studio_calibration.write_calibration,
            "filament",
            "Tinmorry",
            {"nozzle_temperature": 230},
            expected_mtime=stale,
        )
        assert path.read_text(encoding="utf-8") == original
        assert not backups.exists() or not list(backups.glob("*.bak"))

    def test_external_studio_save_detected_after_write(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _, filament = _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        path = filament / "Tinmorry.json"
        result = studio_calibration.write_calibration(
            "filament", "Tinmorry", {"nozzle_temperature": 230}
        )
        _bump_mtime(path)
        changed = studio_sync.check_preset_changed(
            "filament", "Tinmorry", since_mtime=result["preset_mtime"]
        )
        assert changed["changed"] is True
        assert changed["externally_modified"] is True

    def test_rollback_restores_original_and_snapshots_current(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _, filament = _make_config_dir(tmp_path)
        _, backups = _env(monkeypatch, tmp_path)
        path = filament / "Tinmorry.json"
        result = studio_calibration.write_calibration(
            "filament", "Tinmorry", {"nozzle_temperature": 230, "pressure_advance": 0.03}
        )
        assert json.loads(path.read_text(encoding="utf-8"))["nozzle_temperature"] == ["230"]

        restored = studio_calibration.rollback_calibration(
            "filament", "Tinmorry", result["backup_file"]
        )
        assert restored["restored"] is True
        assert restored["snapshot"]  # 回滚前快照（保存了校准后的状态）
        assert (backups / restored["snapshot"]).is_file()
        assert json.loads(path.read_text(encoding="utf-8")) == _REAL_PRESET
        assert studio_sync.external_change_status(path)["externally_modified"] is False

        snapshot_data = json.loads(
            (backups / restored["snapshot"]).read_text(encoding="utf-8")
        )
        assert snapshot_data["nozzle_temperature"] == ["230"]

    def test_rollback_works_when_preset_deleted(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _, filament = _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        path = filament / "Tinmorry.json"
        result = studio_calibration.write_calibration(
            "filament", "Tinmorry", {"nozzle_temperature": 230}
        )
        path.unlink()
        restored = studio_calibration.rollback_calibration(
            "filament", "Tinmorry", result["backup_file"]
        )
        assert restored["restored"] is True
        assert json.loads(path.read_text(encoding="utf-8")) == _REAL_PRESET


# ---------------------------------------------------------------------------
# 路由层 + 内存 SQLite
# ---------------------------------------------------------------------------


def _run_session(scenario):
    async def runner():
        engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
            async with maker() as session:
                return await scenario(session)
        finally:
            await engine.dispose()

    return asyncio.run(runner())


def _write_payload(
    name: str = "Tinmorry",
    values: dict[str, float] | None = None,
    **kwargs: Any,
) -> CalibrationWriteIn:
    return CalibrationWriteIn(
        name=name,
        values=values if values is not None else {"nozzle_temperature": 235},
        **kwargs,
    )


def _write_token_params(
    *,
    name: str = "Tinmorry",
    values: dict[str, float] | None = None,
    calibration_type: str | None = None,
    note: str | None = None,
    expected_mtime: float | None = None,
) -> dict[str, Any]:
    values = values if values is not None else {"nozzle_temperature": 235}
    return {
        "category": "filament",
        "name": name,
        "calibration_type": calibration_type,
        "values": {key: float(value) for key, value in values.items()},
        "note": note,
        "expected_mtime": expected_mtime,
    }


class TestRouterWrite:
    def test_two_phase_write_persists_record_and_list_returns_it(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _, filament = _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        path = filament / "Tinmorry.json"
        original = path.read_text(encoding="utf-8")

        async def scenario(session: AsyncSession) -> None:
            first = await studio_router.write_calibration(_write_payload(), session)
            assert first["require_confirm"] is True
            assert first["action"] == "studio_calibration_write"
            assert "喷嘴温度：240 °C → 235 °C" in first["would_changes"]
            assert first["would_preset"] == "Tinmorry"
            assert first["would_note"] == "—"
            assert path.read_text(encoding="utf-8") == original  # 首调不落盘
            rows = (await session.execute(select(StudioCalibration))).scalars().all()
            assert rows == []

            second = await studio_router.write_calibration(
                _write_payload(confirm_token=first["confirm_token"]), session
            )
            assert second["calibration_id"]
            assert second["name"] == "Tinmorry"
            assert second["after"] == {"nozzle_temperature": 235}
            assert json.loads(path.read_text(encoding="utf-8"))["nozzle_temperature"] == ["235"]

            rows = (await session.execute(select(StudioCalibration))).scalars().all()
            assert len(rows) == 1
            record = rows[0]
            assert str(record.id) == second["calibration_id"]
            assert record.preset_name == "Tinmorry"
            assert record.before_json == {"nozzle_temperature": 240.0}
            assert record.after_json == {"nozzle_temperature": 235}
            assert record.backup_file == second["backup_file"]
            assert record.rolled_back_at is None

            listed = await studio_router.list_calibrations(
                category="filament", name="Tinmorry", session=session
            )
            assert len(listed["calibrations"]) == 1
            item = listed["calibrations"][0]
            assert item["id"] == second["calibration_id"]
            assert item["rolled_back"] is False
            assert item["calibration_type_label"] == "温度"
            assert item["backup_file"] == second["backup_file"]

        _run_session(scenario)

    def test_replay_rejected(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _, filament = _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)

        async def scenario(session: AsyncSession) -> None:
            first = await studio_router.write_calibration(_write_payload(), session)
            token = first["confirm_token"]
            await studio_router.write_calibration(_write_payload(confirm_token=token), session)
            after_write = (filament / "Tinmorry.json").read_text(encoding="utf-8")

            with pytest.raises(HTTPException) as excinfo:
                await studio_router.write_calibration(
                    _write_payload(confirm_token=token), session
                )
            assert excinfo.value.status_code == 400
            assert "重放" in excinfo.value.detail
            assert (filament / "Tinmorry.json").read_text(encoding="utf-8") == after_write

        _run_session(scenario)

    def test_expired_token_rejected(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _, filament = _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)

        async def scenario(session: AsyncSession) -> None:
            expired = issue_confirm_token(
                "studio",
                "studio_calibration_write",
                _write_token_params(),
                now=time.time() - 1000,
            )
            with pytest.raises(HTTPException) as excinfo:
                await studio_router.write_calibration(
                    _write_payload(confirm_token=expired), session
                )
            assert excinfo.value.status_code == 400
            assert "过期" in excinfo.value.detail
            assert json.loads((filament / "Tinmorry.json").read_text(encoding="utf-8")) == _REAL_PRESET
            rows = (await session.execute(select(StudioCalibration))).scalars().all()
            assert rows == []

        _run_session(scenario)

    def test_token_mismatch_when_value_changes(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _, filament = _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)

        async def scenario(session: AsyncSession) -> None:
            first = await studio_router.write_calibration(_write_payload(), session)
            with pytest.raises(HTTPException) as excinfo:
                await studio_router.write_calibration(
                    _write_payload(
                        values={"nozzle_temperature": 236},
                        confirm_token=first["confirm_token"],
                    ),
                    session,
                )
            assert excinfo.value.status_code == 400
            assert "不一致" in excinfo.value.detail
            assert json.loads((filament / "Tinmorry.json").read_text(encoding="utf-8")) == _REAL_PRESET

        _run_session(scenario)

    def test_failed_write_does_not_consume_token(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _, filament = _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        real_backup = studio_sync.backup_preset

        async def scenario(session: AsyncSession) -> None:
            first = await studio_router.write_calibration(_write_payload(), session)
            token = first["confirm_token"]

            def fail_backup(*args, **kwargs):
                raise StudioSyncError("io_failed", "备份失败")

            monkeypatch.setattr(studio_sync, "backup_preset", fail_backup)
            with pytest.raises(HTTPException) as excinfo:
                await studio_router.write_calibration(
                    _write_payload(confirm_token=token), session
                )
            assert excinfo.value.status_code == 500
            assert json.loads((filament / "Tinmorry.json").read_text(encoding="utf-8")) == _REAL_PRESET
            assert token_is_used(token) is False

            monkeypatch.setattr(studio_sync, "backup_preset", real_backup)
            result = await studio_router.write_calibration(
                _write_payload(confirm_token=token), session
            )
            assert result["calibration_id"]
            assert json.loads((filament / "Tinmorry.json").read_text(encoding="utf-8"))["nozzle_temperature"] == ["235"]

        _run_session(scenario)

    def test_corrupt_json_rejected_and_failure_does_not_burn_token(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _, filament = _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        path = filament / "Tinmorry.json"

        async def scenario(session: AsyncSession) -> None:
            first = await studio_router.write_calibration(_write_payload(), session)
            token = first["confirm_token"]
            original = path.read_text(encoding="utf-8")
            path.write_text("{broken", encoding="utf-8")

            with pytest.raises(HTTPException) as excinfo:
                await studio_router.write_calibration(
                    _write_payload(confirm_token=token), session
                )
            assert excinfo.value.status_code == 422
            assert token_is_used(token) is False
            assert path.read_text(encoding="utf-8") == "{broken"

            path.write_text(original, encoding="utf-8")
            result = await studio_router.write_calibration(
                _write_payload(confirm_token=token), session
            )
            assert result["calibration_id"]

        _run_session(scenario)

    def test_corrupt_json_first_call_returns_422_without_token(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)

        async def scenario(session: AsyncSession) -> None:
            with pytest.raises(HTTPException) as excinfo:
                await studio_router.write_calibration(_write_payload(name="Broken"), session)
            assert excinfo.value.status_code == 422
            assert "JSON" in excinfo.value.detail

        _run_session(scenario)

    def test_write_locked_returns_409_then_retry_same_token_succeeds(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _, filament = _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        path = filament / "Tinmorry.json"

        async def scenario(session: AsyncSession) -> None:
            first = await studio_router.write_calibration(_write_payload(), session)
            token = first["confirm_token"]
            lock = studio_calibration._write_lock_for(path)
            assert lock.acquire(blocking=False)
            try:
                with pytest.raises(HTTPException) as excinfo:
                    await studio_router.write_calibration(
                        _write_payload(confirm_token=token), session
                    )
                assert excinfo.value.status_code == 409
                assert token_is_used(token) is False
            finally:
                lock.release()

            result = await studio_router.write_calibration(
                _write_payload(confirm_token=token), session
            )
            assert result["calibration_id"]

        _run_session(scenario)

    def test_expected_mtime_conflict_returns_409(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _, filament = _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        current = (filament / "Tinmorry.json").stat().st_mtime

        async def scenario(session: AsyncSession) -> None:
            with pytest.raises(HTTPException) as excinfo:
                await studio_router.write_calibration(
                    _write_payload(expected_mtime=current + 10), session
                )
            assert excinfo.value.status_code == 409
            assert "修改" in excinfo.value.detail

            first = await studio_router.write_calibration(
                _write_payload(expected_mtime=current), session
            )
            result = await studio_router.write_calibration(
                _write_payload(
                    expected_mtime=current,
                    confirm_token=first["confirm_token"],
                ),
                session,
            )
            assert result["calibration_id"]

        _run_session(scenario)

    def test_invalid_payloads_map_to_422(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)

        async def scenario(session: AsyncSession) -> None:
            cases = [
                _write_payload(values={"nozzle_temperature": 999}),
                _write_payload(values={"unknown": 1}),
                _write_payload(calibration_type="flow"),
                _write_payload(name="Missing"),
            ]
            expected_status = [422, 422, 422, 404]
            for payload, status in zip(cases, expected_status, strict=True):
                with pytest.raises(HTTPException) as excinfo:
                    await studio_router.write_calibration(payload, session)
                assert excinfo.value.status_code == status

        _run_session(scenario)


class TestRouterRollback:
    def _apply_calibration(self, session: AsyncSession, name: str = "Tinmorry", value: float = 235):
        async def run():
            first = await studio_router.write_calibration(
                _write_payload(name=name, values={"nozzle_temperature": value}), session
            )
            return await studio_router.write_calibration(
                _write_payload(
                    name=name,
                    values={"nozzle_temperature": value},
                    confirm_token=first["confirm_token"],
                ),
                session,
            )

        return run()

    def test_rollback_two_phase_restores_file_and_marks_record(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _, filament = _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)
        path = filament / "Tinmorry.json"

        async def scenario(session: AsyncSession) -> None:
            applied = await self._apply_calibration(session)
            calibration_id = UUID(applied["calibration_id"])
            assert json.loads(path.read_text(encoding="utf-8"))["nozzle_temperature"] == ["235"]

            first = await studio_router.rollback_calibration(
                calibration_id, CalibrationRollbackIn(), session
            )
            assert first["require_confirm"] is True
            assert first["action"] == "studio_calibration_rollback"
            assert first["would_preset"] == "Tinmorry"
            assert first["would_backup"] == applied["backup_file"]
            assert json.loads(path.read_text(encoding="utf-8"))["nozzle_temperature"] == ["235"]

            second = await studio_router.rollback_calibration(
                calibration_id,
                CalibrationRollbackIn(confirm_token=first["confirm_token"]),
                session,
            )
            assert second["restored"] is True
            assert second["rolled_back"] is True
            assert second["rollback_snapshot_file"]
            assert json.loads(path.read_text(encoding="utf-8")) == _REAL_PRESET

            record = await session.get(StudioCalibration, calibration_id)
            assert record is not None
            assert record.rolled_back_at is not None
            assert record.rollback_snapshot_file == second["rollback_snapshot_file"]

            listed = await studio_router.list_calibrations(
                category="filament", name="Tinmorry", session=session
            )
            assert listed["calibrations"][0]["rolled_back"] is True
            assert listed["calibrations"][0]["rolled_back_at"]

            # 已回滚的记录再次发起回滚：直接 409
            with pytest.raises(HTTPException) as excinfo:
                await studio_router.rollback_calibration(
                    calibration_id, CalibrationRollbackIn(), session
                )
            assert excinfo.value.status_code == 409

        _run_session(scenario)

    def test_rollback_token_expired_and_mismatch(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _, filament = _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)

        async def scenario(session: AsyncSession) -> None:
            applied_a = await self._apply_calibration(session, "Tinmorry", 235)
            applied_b = await self._apply_calibration(session, "Scalar PLA", 230)
            id_a = UUID(applied_a["calibration_id"])
            id_b = UUID(applied_b["calibration_id"])

            # 过期码
            expired = issue_confirm_token(
                "studio",
                "studio_calibration_rollback",
                {"calibration_id": str(id_a)},
                now=time.time() - 1000,
            )
            with pytest.raises(HTTPException) as excinfo:
                await studio_router.rollback_calibration(
                    id_a, CalibrationRollbackIn(confirm_token=expired), session
                )
            assert excinfo.value.status_code == 400
            assert "过期" in excinfo.value.detail

            # 参数不匹配：A 的码用于 B
            first_a = await studio_router.rollback_calibration(
                id_a, CalibrationRollbackIn(), session
            )
            with pytest.raises(HTTPException) as excinfo:
                await studio_router.rollback_calibration(
                    id_b,
                    CalibrationRollbackIn(confirm_token=first_a["confirm_token"]),
                    session,
                )
            assert excinfo.value.status_code == 400
            assert "不一致" in excinfo.value.detail

            # 原码仍可用于 A（不匹配失败不消费）
            ok = await studio_router.rollback_calibration(
                id_a,
                CalibrationRollbackIn(confirm_token=first_a["confirm_token"]),
                session,
            )
            assert ok["restored"] is True

        _run_session(scenario)

    def test_rollback_missing_backup_does_not_consume_token(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _, filament = _make_config_dir(tmp_path)
        _, backups = _env(monkeypatch, tmp_path)

        async def scenario(session: AsyncSession) -> None:
            applied = await self._apply_calibration(session)
            calibration_id = UUID(applied["calibration_id"])
            first = await studio_router.rollback_calibration(
                calibration_id, CalibrationRollbackIn(), session
            )
            token = first["confirm_token"]

            backup_path = backups / applied["backup_file"]
            backup_bytes = backup_path.read_bytes()
            backup_path.unlink()

            with pytest.raises(HTTPException) as excinfo:
                await studio_router.rollback_calibration(
                    calibration_id, CalibrationRollbackIn(confirm_token=token), session
                )
            assert excinfo.value.status_code == 404
            assert token_is_used(token) is False

            backup_path.write_bytes(backup_bytes)
            result = await studio_router.rollback_calibration(
                calibration_id, CalibrationRollbackIn(confirm_token=token), session
            )
            assert result["restored"] is True

        _run_session(scenario)

    def test_rollback_unknown_record_404(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)

        async def scenario(session: AsyncSession) -> None:
            with pytest.raises(HTTPException) as excinfo:
                await studio_router.rollback_calibration(
                    UUID("00000000-0000-0000-0000-000000000001"),
                    CalibrationRollbackIn(),
                    session,
                )
            assert excinfo.value.status_code == 404

        _run_session(scenario)

    def test_list_filters_limit_and_invalid_name(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _make_config_dir(tmp_path)
        _env(monkeypatch, tmp_path)

        async def scenario(session: AsyncSession) -> None:
            applied_a = await self._apply_calibration(session, "Tinmorry", 235)
            applied_b = await self._apply_calibration(session, "Scalar PLA", 230)
            all_rows = await studio_router.list_calibrations(session=session)
            assert len(all_rows["calibrations"]) == 2
            limited = await studio_router.list_calibrations(limit=1, session=session)
            assert len(limited["calibrations"]) == 1
            by_name = await studio_router.list_calibrations(
                name="Tinmorry", session=session
            )
            assert [row["id"] for row in by_name["calibrations"]] == [applied_a["calibration_id"]]
            assert applied_b["calibration_id"] != applied_a["calibration_id"]
            with pytest.raises(HTTPException) as excinfo:
                await studio_router.list_calibrations(name="../evil", session=session)
            assert excinfo.value.status_code == 422

        _run_session(scenario)
