"""T2-3 精确耗材用量与打印预估的测试。

覆盖：
- ``app.services.usage_service.exact_plate_usage``：合成 3MF（复用
  ``tests.test_threemf`` 的构造工具）→ per-filament used_g/used_m、
  weight、prediction、pause_count、G-code 头部总量，``source: exact``；
  无 slice_info / 文件损坏 → ``None``（调用方回退估算）；
- ``estimated_usage_fallback`` / ``usage_source_for_filaments`` /
  ``usage_source_kind``：统一 ``source: exact | estimated`` 标记；
- ``POST /plate-merger/merge``：合盘时提取各源盘精确用量并持久化到
  ``merged_artifacts``（sources_json 带 usage_source/filaments/pause_count/
  gcode_totals，filaments_json 带 total_used_m + usage_source），
  读取（``GET /plate-merger/artifacts``）时 ``usage_source=exact``；
  精确数据不可用时整体回退 ``estimated``。

DB 用内存 SQLite（StaticPool），产物目录 monkeypatch 到 tmp_path。
"""

from __future__ import annotations

import asyncio
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.deps import get_db
from app.api.routers import plate_merger as pm_router
from app.db import models  # noqa: F401  注册模型到 Base.metadata
from app.db.base import Base
from app.services.usage_service import (
    SOURCE_ESTIMATED,
    SOURCE_EXACT,
    estimated_usage_fallback,
    exact_plate_usage,
    usage_source_for_filaments,
    usage_source_kind,
)
from tests.plate_merger._fixtures import make_3mf
from tests.test_threemf import (
    build_3mf,
    default_members,
    filament_xml,
    slice_info_xml,
    slice_plate_xml,
)

UTC = timezone.utc


# ---------------------------------------------------------------------------
# 单元：exact 提取与来源标记
# ---------------------------------------------------------------------------


class TestExactPlateUsage:
    def test_full_extraction(self, tmp_path: Path) -> None:
        members = default_members()
        # 第 1 盘补 pause_count（默认 fixture 没写该键）；整份 slice_info 重建，
        # 内容与 default_members 的 plate 1 一致 + extra pause_count
        members["Metadata/slice_info.config"] = slice_info_xml(
            [
                slice_plate_xml(
                    index=1,
                    prediction="7391",
                    weight="48.92",
                    filaments=[
                        filament_xml(1, type_="PETG", color="#F6DA5A", used_m="16.02", used_g="48.92"),
                        filament_xml(3, type_="PLA", color="#FFFFFF", used_m="2.00", used_g="0.67"),
                    ],
                    objects=['<object identify_id="152" name="____01" skipped="false" />'],
                    warnings=['<warning msg="bed_temperature_too_high_than_filament" level="3" error_code ="1000C001"  />'],
                    extra='<metadata key="pause_count" value="2"/>',
                ),
                slice_plate_xml(
                    index=2,
                    prediction="7390",
                    weight="10.00",
                    filaments=[filament_xml(2, type_="PETG", color="#161616", used_m="3.28", used_g="10.00")],
                ),
            ]
        )
        path = build_3mf(tmp_path / "a.3mf", members=members)

        usage = exact_plate_usage(path, 1)
        assert usage is not None
        assert usage["source"] == SOURCE_EXACT
        assert usage["plate_index"] == 1
        assert usage["prediction_s"] == 7391.0
        assert usage["weight_g"] == 48.92
        assert usage["pause_count"] == 2
        assert usage["filaments"] == [
            {
                "filament_id": 1,
                "tray_info_idx": "P25570cf",
                "type": "PETG",
                "color": "#F6DA5A",
                "used_g": 48.92,
                "used_m": 16.02,
                "used_for_object": True,
                "used_for_support": False,
            },
            {
                "filament_id": 3,
                "tray_info_idx": "P25570cf",
                "type": "PLA",
                "color": "#FFFFFF",
                "used_g": 0.67,
                "used_m": 2.0,
                "used_for_object": True,
                "used_for_support": False,
            },
        ]
        # G-code 头部总量（切片值）
        assert usage["gcode_totals"] is not None
        assert usage["gcode_totals"]["total_time_s"] == 7391.0
        assert usage["gcode_totals"]["total_layers"] == 175
        assert usage["gcode_totals"]["total_weight_g"] == 48.92
        assert usage["gcode_totals"]["total_length_mm"] == 16016.18

    def test_second_plate(self, tmp_path: Path) -> None:
        path = build_3mf(tmp_path / "b.3mf", members=default_members())
        usage = exact_plate_usage(path, 2)
        assert usage is not None
        assert usage["pause_count"] is None  # 缺失键不臆造
        assert [f["used_g"] for f in usage["filaments"]] == [10.0]

    def test_missing_slice_info_returns_none(self, tmp_path: Path) -> None:
        path = build_3mf(
            tmp_path / "noslice.3mf", members=default_members(with_slice_info=False)
        )
        assert exact_plate_usage(path, 1) is None

    def test_missing_plate_returns_none(self, tmp_path: Path) -> None:
        path = build_3mf(tmp_path / "one.3mf", members=default_members(plate_count=1))
        assert exact_plate_usage(path, 9) is None

    def test_corrupted_and_missing_file_return_none(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.3mf"
        bad.write_bytes(b"PK\x03\x04 not a zip")
        assert exact_plate_usage(bad, 1) is None
        assert exact_plate_usage(tmp_path / "nope.3mf", 1) is None


class TestSourceMarkers:
    def test_estimated_fallback_shape(self) -> None:
        fb = estimated_usage_fallback(name="demo.3mf", plate_index=3)
        assert fb["source"] == SOURCE_ESTIMATED
        assert fb["name"] == "demo.3mf"
        assert fb["plate_index"] == 3
        assert fb["filaments"] == []
        assert fb["prediction_s"] is None
        assert fb["weight_g"] is None
        assert fb["pause_count"] is None

    def test_usage_source_for_filaments_marked(self) -> None:
        exact = [{"slot": 1, "total_used_g": 5.0, "usage_source": SOURCE_EXACT}]
        mixed = [
            {"slot": 1, "total_used_g": 5.0, "usage_source": SOURCE_EXACT},
            {"slot": 2, "total_used_g": 0.0, "usage_source": SOURCE_ESTIMATED},
        ]
        assert usage_source_for_filaments(exact) == SOURCE_EXACT
        assert usage_source_for_filaments(mixed) == SOURCE_ESTIMATED

    def test_usage_source_for_filaments_legacy(self) -> None:
        # T2-3 之前：filaments_json 一直来自源 3MF 的 slice_info（精确口径）
        legacy_with_usage = [{"slot": 1, "total_used_g": 5.0}]
        legacy_empty = [{"slot": 1, "total_used_g": 0.0}]
        assert usage_source_for_filaments(legacy_with_usage) == SOURCE_EXACT
        assert usage_source_for_filaments(legacy_empty) == SOURCE_ESTIMATED
        assert usage_source_for_filaments(None) == SOURCE_ESTIMATED
        assert usage_source_for_filaments([]) == SOURCE_ESTIMATED

    def test_usage_source_kind_mapping(self) -> None:
        assert usage_source_kind("manual") == SOURCE_EXACT
        assert usage_source_kind("mqtt_filament_used_g") == SOURCE_EXACT
        assert usage_source_kind("mqtt_filament_total_g") == SOURCE_EXACT
        # 估算 / 差分口径一律 estimated
        assert usage_source_kind("gcode_3mf_estimate_filename") == SOURCE_ESTIMATED
        assert usage_source_kind("ams_remain_start_end_pct") == SOURCE_ESTIMATED
        assert usage_source_kind("reservation_estimate") == SOURCE_ESTIMATED
        assert usage_source_kind(None) == SOURCE_ESTIMATED


# ---------------------------------------------------------------------------
# API：合盘持久化精确用量 / 读取带 usage_source
# ---------------------------------------------------------------------------


def _merge_app(engine) -> FastAPI:
    app = FastAPI()
    app.include_router(pm_router.router)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def _override_db():
        async with maker() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    return app


class TestMergeEndpointUsage:
    def _prepare_dirs(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setattr(pm_router, "_UPLOAD_DIR", tmp_path / "uploads")
        monkeypatch.setattr(pm_router, "_OUTPUT_DIR", tmp_path / "outputs")
        (tmp_path / "uploads").mkdir(parents=True, exist_ok=True)
        (tmp_path / "outputs").mkdir(parents=True, exist_ok=True)

    def _make_engine(self):
        return create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )

    def test_merge_persists_exact_usage_and_read_back(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self._prepare_dirs(monkeypatch, tmp_path)
        upload_dir = tmp_path / "uploads"
        src_a = make_3mf(upload_dir / "a.3mf", ["#FF0000"])
        src_b = make_3mf(upload_dir / "b.3mf", ["#00FF00"])

        engine = self._make_engine()
        try:
            async def _create():
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)

            asyncio.run(_create())
            client = TestClient(_merge_app(engine))
            resp = client.post(
                "/plate-merger/merge",
                json={"items": [{"path": str(src_a), "plate": 1}, {"path": str(src_b), "plate": 1}]},
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            # 两个源盘都有 slice_info → 整体 exact
            assert body["usage_source"] == SOURCE_EXACT

            listing = client.get("/plate-merger/artifacts").json()
            assert len(listing) == 1
            artifact = listing[0]
            assert artifact["usage_source"] == SOURCE_EXACT

            # sources：逐盘精确用量（fixture：prediction=100s、weight=10g、
            # PETG used_m=1 used_g=5）；默认 fixture 无 pause_count → None
            sources = artifact["sources"]
            assert len(sources) == 2
            color_by_name = {"a.3mf": "#FF0000", "b.3mf": "#00FF00"}
            for entry in sources:
                assert entry["usage_source"] == SOURCE_EXACT
                assert entry["time_s"] == 100
                assert entry["weight_g"] == 10.0
                assert entry["pause_count"] is None
                assert entry["filaments"] == [
                    {
                        "filament_id": 1,
                        "tray_info_idx": "P25570cf",
                        "type": "PETG",
                        "color": color_by_name[entry["name"]],
                        "used_g": 5.0,
                        "used_m": 1.0,
                        "used_for_object": None,
                        "used_for_support": None,
                    }
                ]
                assert entry["gcode_totals"] is not None

            # 全局槽位：按 (tray_info_idx, type, color) 去重 → 两个不同颜色的
            # PETG 各占一槽；每盘各贡献 5g / 1m
            filaments = artifact["filaments"]
            assert len(filaments) == 2
            by_color = {entry["color"]: entry for entry in filaments}
            assert set(by_color) == {"#FF0000", "#00FF00"}
            for color, plate_indexes in (("#FF0000", [1]), ("#00FF00", [2])):
                entry = by_color[color]
                assert entry["usage_source"] == SOURCE_EXACT
                assert entry["total_used_g"] == pytest.approx(5.0)
                assert entry["total_used_m"] == pytest.approx(1.0)
                assert entry["plates"] == plate_indexes
        finally:
            await_none = engine.dispose()
            asyncio.run(await_none)

    def test_merge_falls_back_to_estimated_without_exact(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._prepare_dirs(monkeypatch, tmp_path)
        src = make_3mf(tmp_path / "uploads" / "a.3mf", ["#FF0000"])

        # 精确提取失败（模拟无 slice_info / 解析损坏）→ 回退估算标记
        monkeypatch.setattr(pm_router, "exact_plate_usage", lambda path, plate: None)

        engine = self._make_engine()
        try:
            async def _create():
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)

            asyncio.run(_create())
            client = TestClient(_merge_app(engine))
            resp = client.post(
                "/plate-merger/merge",
                json={"items": [{"path": str(src), "plate": 1}]},
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["usage_source"] == SOURCE_ESTIMATED

            listing = client.get("/plate-merger/artifacts").json()
            artifact = listing[0]
            assert artifact["usage_source"] == SOURCE_ESTIMATED
            assert artifact["sources"][0]["usage_source"] == SOURCE_ESTIMATED
            assert artifact["sources"][0]["filaments"] == []
            assert artifact["filaments"][0]["usage_source"] == SOURCE_ESTIMATED
        finally:
            asyncio.run(engine.dispose())
