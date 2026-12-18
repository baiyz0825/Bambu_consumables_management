"""T7-1（§15）切片精确用量映射与任务结算测试。

覆盖两类：
- ``exact_usage_to_trays`` 纯函数：合盘 0-based / 源 3MF 1-based 槽位、
  材质+颜色唯一匹配、直连、歧义/冲突回退、混合 estimated、非法克重；
- ``process_event`` 结算：默认预扣、AMS 校准开关、无预留、取消折算、
  多托盘重映射、重复结束幂等、延迟下发绑定、无匹配回退。

DB 使用内存 SQLite（StaticPool），不依赖 pytest-asyncio。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.db import models  # noqa: F401  注册模型到 Base.metadata
from app.db.base import Base
from app.db.models.consumption_record import ConsumptionRecord
from app.db.models.material_ledger import MaterialLedger
from app.db.models.material_stock import MaterialStock
from app.db.models.merged_artifact import MergedArtifact
from app.db.models.normalized_event import NormalizedEvent
from app.db.models.print_job import PrintJob
from app.db.models.printer import Printer
from app.db.models.tray_mapping import TrayMapping
from app.services.event_processor import process_event
from app.services.usage_service import (
    SOURCE_ESTIMATED,
    SOURCE_EXACT,
    SOURCE_SLICE_EXACT,
    SOURCE_SLICE_EXACT_CANCEL,
    exact_usage_to_trays,
)

UTC = timezone.utc
BASE_TIME = datetime(2026, 12, 19, 10, 0, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# 纯函数：精确用量 → 托盘映射
# ---------------------------------------------------------------------------


class TestExactUsageToTrays:
    def test_merged_zero_based_slot_direct_full_match(self) -> None:
        result = exact_usage_to_trays(
            [
                {
                    "slot": 0,
                    "type": "PLA",
                    "color": "#FFFFFF",
                    "total_used_g": 20.2,
                    "usage_source": SOURCE_EXACT,
                }
            ],
            {0: {"material": "PLA", "color_hex": "#FFFFFF"}},
            artifact_kind="merged",
            known_tray_ids=[0],
        )
        assert result["complete"] is True
        assert result["usage_source"] == SOURCE_EXACT
        assert result["grams_by_tray"] == {0: 20}
        assert result["mappings"][0]["matched_by"] == "gcode_slot+material_color"

    def test_source_3mf_one_based_slot_is_converted(self) -> None:
        result = exact_usage_to_trays(
            [{"slot": 2, "type": "PETG", "color": "#000000", "total_used_g": 8}],
            {1: {"material": "PETG", "color_hex": "#000000"}},
            artifact_kind="source_3mf",
            known_tray_ids=[0, 1],
        )
        assert result["complete"] is True
        assert result["grams_by_tray"] == {1: 8}
        assert result["mappings"][0]["gcode_slot"] == 1

    def test_no_metadata_direct_by_gcode_slot(self) -> None:
        result = exact_usage_to_trays(
            [{"slot": 1, "type": "PLA", "color": "#FFFFFF", "total_used_g": 12}],
            {},
            artifact_kind="merged",
            known_tray_ids=None,
        )
        assert result["complete"] is True
        assert result["grams_by_tray"] == {1: 12}
        assert result["mappings"][0]["matched_by"] == "gcode_slot"

    def test_unique_material_color_remap_when_direct_slot_mismatches(self) -> None:
        result = exact_usage_to_trays(
            [{"slot": 0, "type": "PLA", "color": "#FFFFFF", "total_used_g": 20}],
            {
                0: {"material": "PETG", "color_hex": "#000000"},
                1: {"material": "PLA", "color_hex": "#FFFFFF"},
            },
            artifact_kind="merged",
            known_tray_ids=[0, 1],
        )
        assert result["complete"] is True
        assert result["grams_by_tray"] == {1: 20}
        assert result["mappings"][0]["matched_by"] == "unique_material_color"

    def test_direct_full_preferred_over_duplicate_full_trays(self) -> None:
        result = exact_usage_to_trays(
            [{"slot": 1, "type": "PLA", "color": "#FFFFFF", "total_used_g": 9}],
            {
                0: {"material": "PLA", "color_hex": "#FFFFFF"},
                1: {"material": "PLA", "color_hex": "#FFFFFF"},
            },
            artifact_kind="merged",
            known_tray_ids=[0, 1],
        )
        assert result["complete"] is True
        assert result["grams_by_tray"] == {1: 9}
        assert result["mappings"][0]["matched_by"] == "gcode_slot+material_color"

    def test_ambiguous_without_slot_does_not_guess(self) -> None:
        result = exact_usage_to_trays(
            [{"type": "PLA", "color": "#FFFFFF", "total_used_g": 9}],
            {
                0: {"material": "PLA", "color_hex": "#FFFFFF"},
                1: {"material": "PLA", "color_hex": "#FFFFFF"},
            },
            artifact_kind="merged",
            known_tray_ids=[0, 1],
        )
        assert result["complete"] is False
        assert result["grams_by_tray"] == {}
        assert result["unmatched"][0]["reason"] == "ambiguous_tray_match"

    def test_material_conflict_without_candidate_fails(self) -> None:
        result = exact_usage_to_trays(
            [{"slot": 0, "type": "PLA", "color": "#FFFFFF", "total_used_g": 9}],
            {0: {"material": "PETG", "color_hex": "#000000"}},
            artifact_kind="merged",
            known_tray_ids=[0],
        )
        assert result["complete"] is False
        assert result["unmatched"][0]["reason"] == "gcode_slot_metadata_mismatch"

    def test_partial_metadata_unique_match(self) -> None:
        result = exact_usage_to_trays(
            [{"slot": 0, "type": "PLA", "color": "#FFFFFF", "total_used_g": 9}],
            {
                0: {"material": "PETG", "color_hex": "#000000"},
                1: {"material": "PLA"},
            },
            artifact_kind="merged",
            known_tray_ids=[0, 1],
        )
        assert result["complete"] is True
        assert result["grams_by_tray"] == {1: 9}
        assert result["mappings"][0]["matched_by"] == "unique_partial_material_color"

    def test_color_name_does_not_conflict_with_hex(self) -> None:
        result = exact_usage_to_trays(
            [{"slot": 0, "type": "PLA", "color": "#FFFFFF", "total_used_g": 9}],
            {0: {"material": "PLA", "color": "白色"}},
            artifact_kind="merged",
            known_tray_ids=[0],
        )
        assert result["complete"] is True
        assert result["grams_by_tray"] == {0: 9}
        assert result["mappings"][0]["matched_by"] == "gcode_slot+partial_metadata"

    def test_eight_hex_colors_normalize(self) -> None:
        result = exact_usage_to_trays(
            [{"slot": 0, "type": "PLA", "color": "#FF0000", "total_used_g": 5}],
            {0: {"material": "PLA", "color_hex": "FF0000FF"}},
            artifact_kind="merged",
            known_tray_ids=[0],
        )
        assert result["complete"] is True
        assert result["mappings"][0]["matched_by"] == "gcode_slot+material_color"

    def test_mixed_exact_and_estimated_is_not_complete(self) -> None:
        result = exact_usage_to_trays(
            [
                {"slot": 0, "type": "PLA", "color": "#FFFFFF", "total_used_g": 20, "usage_source": SOURCE_EXACT},
                {"slot": 1, "type": "PETG", "color": "#000000", "total_used_g": 10, "usage_source": SOURCE_ESTIMATED},
            ],
            {
                0: {"material": "PLA", "color_hex": "#FFFFFF"},
                1: {"material": "PETG", "color_hex": "#000000"},
            },
            artifact_kind="merged",
            known_tray_ids=[0, 1],
        )
        assert result["grams_by_tray"] == {0: 20}
        assert result["estimated_entries"] == 1
        assert result["usage_source"] == SOURCE_ESTIMATED
        assert result["complete"] is False

    def test_same_tray_mapped_twice_marks_second_unmatched(self) -> None:
        result = exact_usage_to_trays(
            [
                {"type": "PLA", "color": "#FFFFFF", "total_used_g": 10},
                {"type": "PLA", "color": "#FFFFFF", "total_used_g": 5},
            ],
            {0: {"material": "PLA", "color_hex": "#FFFFFF"}},
            artifact_kind="merged",
            known_tray_ids=[0],
        )
        assert result["grams_by_tray"] == {0: 10}
        assert result["complete"] is False
        assert result["unmatched"][0]["reason"] == "tray_0_already_mapped"

    def test_invalid_grams_ignored(self) -> None:
        result = exact_usage_to_trays(
            [
                {"slot": 0, "total_used_g": -3},
                {"slot": 1, "total_used_g": 0},
                {"slot": 2, "total_used_g": "NaN"},
                {"slot": 3, "total_used_g": 2.4},
            ],
            {},
            artifact_kind="merged",
            known_tray_ids=None,
        )
        assert result["grams_by_tray"] == {3: 2}
        assert result["complete"] is True

    def test_known_tray_ids_restrict_direct_slot(self) -> None:
        result = exact_usage_to_trays(
            [{"slot": 0, "type": "PLA", "color": "#FFFFFF", "total_used_g": 5}],
            {},
            artifact_kind="merged",
            known_tray_ids=[1],
        )
        assert result["complete"] is False
        assert result["unmatched"][0]["reason"] == "no_matching_tray"


# ---------------------------------------------------------------------------
# 结算集成（内存 SQLite）
# ---------------------------------------------------------------------------


def _engine():
    return create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )


def _ams_trays(specs: dict[int, tuple[str, str, int]]) -> list[dict]:
    """specs: tray_id -> (material, color_hex, remain)."""
    return [
        {
            "id": tray_id,
            "type": material,
            "color": color_hex.replace("#", "") + "FF",
            "remain": remain,
        }
        for tray_id, (material, color_hex, remain) in specs.items()
    ]


def _event(printer_id, event_type: str, data: dict) -> NormalizedEvent:
    return NormalizedEvent(
        event_id=f"evt-{uuid4()}",
        printer_id=printer_id,
        type=event_type,
        occurred_at=BASE_TIME,
        data_json=data,
        created_at=BASE_TIME,
    )


async def _seed_printer_and_stocks(session: AsyncSession, specs: dict[int, tuple[str, str, int]]):
    printer = Printer(
        ip="192.168.1.88",
        serial=f"SN-{uuid4().hex[:8]}",
        alias="A1",
        model="A1",
        lan_access_code_enc="enc",
    )
    session.add(printer)
    await session.flush()
    stocks: dict[int, MaterialStock] = {}
    for tray_id, (material, color, grams) in specs.items():
        stock = MaterialStock(
            material=material,
            color=color,
            brand=f"brand-{tray_id}",
            roll_weight_grams=1000,
            remaining_grams=grams,
        )
        session.add(stock)
        await session.flush()
        session.add(
            TrayMapping(
                printer_id=printer.id,
                tray_id=tray_id,
                stock_id=stock.id,
                bound_at=BASE_TIME - timedelta(hours=1),
            )
        )
        stocks[tray_id] = stock
    await session.commit()
    return printer, stocks


def _artifact(
    printer: Printer | None,
    filaments: list[dict],
    *,
    file_name: str = "merged.gcode.3mf",
    status: str = "dispatched",
    kind: str = "merged",
) -> MergedArtifact:
    return MergedArtifact(
        file_name=file_name,
        file_path=f"/tmp/{file_name}",
        file_size=1024,
        md5="abc123",
        plate_count=1,
        total_time_s=600,
        total_weight_g=20,
        filaments_json=filaments,
        sources_json=[{"name": "model.3mf", "plate": 1}],
        options_json={"kind": kind},
        status=status,
        printer_id=printer.id if printer else None,
        created_at=BASE_TIME,
        updated_at=BASE_TIME,
    )


def _start_data(
    task_id: str,
    *,
    gcode_file: str = "merged.gcode.3mf",
    trays: dict[int, tuple[str, str, int]] | None = None,
    filament: list[dict] | None = None,
) -> dict:
    trays = trays or {0: ("PLA", "#FFFFFF", 90)}
    return {
        "task_id": task_id,
        "gcode_file": gcode_file,
        "tray_now": 0,
        "ams_trays": _ams_trays(trays),
        "filament": filament or [],
    }


def _end_data(
    task_id: str,
    *,
    gcode_file: str = "merged.gcode.3mf",
    gcode_state: str = "FINISH",
    trays: dict[int, tuple[str, str, int]] | None = None,
    filament: list[dict] | None = None,
    percent: int = 100,
) -> dict:
    trays = trays or {0: ("PLA", "#FFFFFF", 60)}
    return {
        "task_id": task_id,
        "gcode_file": gcode_file,
        "gcode_state": gcode_state,
        "tray_now": 0,
        "mc_percent": percent,
        "ams_trays": _ams_trays(trays),
        "filament": filament or [],
    }


async def _run_start(session: AsyncSession, printer: Printer, data: dict) -> NormalizedEvent:
    ev = _event(printer.id, "PrintStarted", data)
    session.add(ev)
    await session.flush()
    await process_event(session, ev)
    await session.commit()
    return ev


async def _run_end(session: AsyncSession, printer: Printer, event_type: str, data: dict) -> NormalizedEvent:
    ev = _event(printer.id, event_type, data)
    session.add(ev)
    await session.flush()
    await process_event(session, ev)
    await session.commit()
    return ev


async def _job_and_records(session: AsyncSession, printer_id):
    job = (
        await session.execute(select(PrintJob).where(PrintJob.printer_id == printer_id))
    ).scalars().one()
    records = (
        await session.execute(
            select(ConsumptionRecord)
            .where(ConsumptionRecord.job_id == job.id)
            .order_by(ConsumptionRecord.tray_id.asc())
        )
    ).scalars().all()
    ledgers = (
        await session.execute(
            select(MaterialLedger)
            .where(MaterialLedger.job_id == job.id)
            .order_by(MaterialLedger.created_at.asc())
        )
    ).scalars().all()
    return job, records, ledgers


class TestExactSettlement:
    def test_default_path_exact_wins_over_reservation_and_mqtt(self) -> None:
        async def scenario():
            engine = _engine()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
                async with maker() as session:
                    printer, stocks = await _seed_printer_and_stocks(
                        session, {0: ("PLA", "白色", 100)}
                    )
                    session.add(
                        _artifact(
                            printer,
                            [
                                {
                                    "slot": 0,
                                    "type": "PLA",
                                    "color": "#FFFFFF",
                                    "total_used_g": 20,
                                    "usage_source": SOURCE_EXACT,
                                }
                            ],
                        )
                    )
                    await session.commit()

                    await _run_start(
                        session,
                        printer,
                        _start_data(
                            "job-exact",
                            filament=[
                                {
                                    "tray_id": 0,
                                    "type": "PLA",
                                    "color_hex": "#FFFFFF",
                                    "total_g": 30,
                                    "used_g": 0,
                                }
                            ],
                        ),
                    )
                    stock = await session.get(MaterialStock, stocks[0].id)
                    assert stock.remaining_grams == 70

                    await _run_end(
                        session,
                        printer,
                        "PrintEnded",
                        _end_data(
                            "job-exact",
                            filament=[
                                {"tray_id": 0, "type": "PLA", "color_hex": "#FFFFFF", "used_g": 30}
                            ],
                        ),
                    )

                    stock = await session.get(MaterialStock, stocks[0].id)
                    job, records, ledgers = await _job_and_records(session, printer.id)
                    assert stock.remaining_grams == 80
                    assert len(records) == 1
                    assert records[0].grams == 20
                    assert records[0].grams_requested == 20
                    assert records[0].grams_effective == 20
                    assert records[0].source == SOURCE_SLICE_EXACT
                    assert records[0].confidence == "high"
                    assert job.spool_binding_snapshot_json["exact_usage_settled"] is True
                    assert job.spool_binding_snapshot_json["settled_at"]
                    kinds = [(ledger.kind, ledger.delta_grams) for ledger in ledgers]
                    assert ("reservation", -30) in kinds
                    assert ("reservation_release", 30) in kinds
                    assert ("consumption", -20) in kinds
            finally:
                await engine.dispose()

        asyncio.run(scenario())

    def test_exact_settlement_without_mqtt_reservation(self) -> None:
        async def scenario():
            engine = _engine()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
                async with maker() as session:
                    printer, stocks = await _seed_printer_and_stocks(
                        session, {0: ("PLA", "白色", 100)}
                    )
                    session.add(
                        _artifact(
                            printer,
                            [{"slot": 0, "type": "PLA", "color": "#FFFFFF", "total_used_g": 20}],
                        )
                    )
                    await session.commit()

                    await _run_start(session, printer, _start_data("job-no-reserve"))
                    stock = await session.get(MaterialStock, stocks[0].id)
                    assert stock.remaining_grams == 100

                    await _run_end(session, printer, "PrintEnded", _end_data("job-no-reserve"))
                    stock = await session.get(MaterialStock, stocks[0].id)
                    job, records, ledgers = await _job_and_records(session, printer.id)
                    assert stock.remaining_grams == 80
                    assert len(records) == 1
                    assert records[0].grams == 20
                    assert records[0].source == SOURCE_SLICE_EXACT
                    assert [ledger.kind for ledger in ledgers] == ["consumption"]
                    assert job.spool_binding_snapshot_json["exact_usage_settled"] is True
            finally:
                await engine.dispose()

        asyncio.run(scenario())

    def test_cancelled_job_applies_progress_fraction(self) -> None:
        async def scenario():
            engine = _engine()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
                async with maker() as session:
                    printer, stocks = await _seed_printer_and_stocks(
                        session, {0: ("PLA", "白色", 100)}
                    )
                    session.add(
                        _artifact(
                            printer,
                            [{"slot": 0, "type": "PLA", "color": "#FFFFFF", "total_used_g": 20}],
                        )
                    )
                    await session.commit()

                    await _run_start(
                        session,
                        printer,
                        _start_data(
                            "job-cancel",
                            filament=[
                                {
                                    "tray_id": 0,
                                    "type": "PLA",
                                    "color_hex": "#FFFFFF",
                                    "total_g": 30,
                                    "used_g": 0,
                                }
                            ],
                        ),
                    )
                    await _run_end(
                        session,
                        printer,
                        "PrintProgress",
                        _end_data(
                            "job-cancel",
                            gcode_state="CANCELED",
                            percent=50,
                        ),
                    )
                    stock = await session.get(MaterialStock, stocks[0].id)
                    job, records, _ledgers = await _job_and_records(session, printer.id)
                    assert job.status == "cancelled"
                    assert stock.remaining_grams == 90
                    assert len(records) == 1
                    assert records[0].grams == 10
                    assert records[0].grams_requested == 20
                    assert records[0].grams_effective == 10
                    assert records[0].source == SOURCE_SLICE_EXACT_CANCEL
                    assert job.spool_binding_snapshot_json["final_progress_pct"] == 50.0
            finally:
                await engine.dispose()

        asyncio.run(scenario())

    def test_duplicate_end_event_is_idempotent(self) -> None:
        async def scenario():
            engine = _engine()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
                async with maker() as session:
                    printer, stocks = await _seed_printer_and_stocks(
                        session, {0: ("PLA", "白色", 100)}
                    )
                    session.add(
                        _artifact(
                            printer,
                            [{"slot": 0, "type": "PLA", "color": "#FFFFFF", "total_used_g": 20}],
                        )
                    )
                    await session.commit()

                    await _run_start(session, printer, _start_data("job-repeat"))
                    await _run_end(session, printer, "PrintEnded", _end_data("job-repeat"))
                    stock_once = (await session.get(MaterialStock, stocks[0].id)).remaining_grams
                    _job1, records_once, ledgers_once = await _job_and_records(session, printer.id)

                    await _run_end(
                        session,
                        printer,
                        "PrintEnded",
                        _end_data(
                            "job-repeat",
                            filament=[
                                {"tray_id": 0, "type": "PLA", "color_hex": "#FFFFFF", "used_g": 99}
                            ],
                        ),
                    )
                    stock_twice = (await session.get(MaterialStock, stocks[0].id)).remaining_grams
                    _job2, records_twice, ledgers_twice = await _job_and_records(session, printer.id)
                    assert stock_once == stock_twice == 80
                    assert len(records_once) == len(records_twice) == 1
                    assert len(ledgers_once) == len(ledgers_twice)
            finally:
                await engine.dispose()

        asyncio.run(scenario())

    def test_calibration_enabled_path_uses_exact_usage(self, monkeypatch) -> None:
        monkeypatch.setattr(settings, "material_ams_calibration_enabled", True)

        async def scenario():
            engine = _engine()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
                async with maker() as session:
                    printer, stocks = await _seed_printer_and_stocks(
                        session, {0: ("PLA", "白色", 100)}
                    )
                    session.add(
                        _artifact(
                            printer,
                            [{"slot": 0, "type": "PLA", "color": "#FFFFFF", "total_used_g": 20}],
                        )
                    )
                    await session.commit()

                    await _run_start(
                        session,
                        printer,
                        _start_data(
                            "job-cal",
                            filament=[
                                {
                                    "tray_id": 0,
                                    "type": "PLA",
                                    "color_hex": "#FFFFFF",
                                    "total_g": 30,
                                    "used_g": 0,
                                }
                            ],
                        ),
                    )
                    await _run_end(
                        session,
                        printer,
                        "PrintEnded",
                        _end_data(
                            "job-cal",
                            trays={0: ("PLA", "#FFFFFF", 50)},
                            filament=[
                                {"tray_id": 0, "type": "PLA", "color_hex": "#FFFFFF", "used_g": 40}
                            ],
                        ),
                    )
                    stock = await session.get(MaterialStock, stocks[0].id)
                    _job, records, _ledgers = await _job_and_records(session, printer.id)
                    assert stock.remaining_grams == 80
                    assert len(records) == 1
                    assert records[0].grams == 20
                    assert records[0].source == SOURCE_SLICE_EXACT
            finally:
                await engine.dispose()

        asyncio.run(scenario())

    def test_multi_tray_remap_by_material_color(self) -> None:
        async def scenario():
            engine = _engine()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
                async with maker() as session:
                    printer, stocks = await _seed_printer_and_stocks(
                        session,
                        {
                            0: ("PETG", "黑色", 100),
                            1: ("PLA", "白色", 100),
                        },
                    )
                    session.add(
                        _artifact(
                            printer,
                            [
                                {"slot": 0, "type": "PLA", "color": "#FFFFFF", "total_used_g": 12},
                                {"slot": 1, "type": "PETG", "color": "#000000", "total_used_g": 8},
                            ],
                        )
                    )
                    await session.commit()

                    trays = {
                        0: ("PETG", "#000000", 90),
                        1: ("PLA", "#FFFFFF", 90),
                    }
                    await _run_start(session, printer, _start_data("job-multi", trays=trays))
                    await _run_end(session, printer, "PrintEnded", _end_data("job-multi", trays=trays))

                    pla_stock = await session.get(MaterialStock, stocks[1].id)
                    petg_stock = await session.get(MaterialStock, stocks[0].id)
                    _job, records, _ledgers = await _job_and_records(session, printer.id)
                    assert pla_stock.remaining_grams == 88
                    assert petg_stock.remaining_grams == 92
                    assert [(r.tray_id, r.grams) for r in records] == [(0, 8), (1, 12)]
                    assert all(r.source == SOURCE_SLICE_EXACT for r in records)
            finally:
                await engine.dispose()

        asyncio.run(scenario())

    def test_artifact_dispatched_after_start_is_linked_at_settlement(self) -> None:
        async def scenario():
            engine = _engine()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
                async with maker() as session:
                    printer, stocks = await _seed_printer_and_stocks(
                        session, {0: ("PLA", "白色", 100)}
                    )
                    artifact = _artifact(
                        None,
                        [{"slot": 0, "type": "PLA", "color": "#FFFFFF", "total_used_g": 20}],
                        status="draft",
                    )
                    session.add(artifact)
                    await session.commit()

                    await _run_start(session, printer, _start_data("job-late"))
                    artifact.status = "dispatched"
                    artifact.printer_id = printer.id
                    await session.commit()

                    await _run_end(session, printer, "PrintEnded", _end_data("job-late"))
                    stock = await session.get(MaterialStock, stocks[0].id)
                    job, records, _ledgers = await _job_and_records(session, printer.id)
                    assert stock.remaining_grams == 80
                    assert len(records) == 1
                    assert records[0].grams == 20
                    assert job.spool_binding_snapshot_json["artifact_id"] == str(artifact.id)
            finally:
                await engine.dispose()

        asyncio.run(scenario())

    def test_end_only_event_can_settle_exact_usage(self) -> None:
        async def scenario():
            engine = _engine()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
                async with maker() as session:
                    printer, stocks = await _seed_printer_and_stocks(
                        session, {0: ("PLA", "白色", 100)}
                    )
                    session.add(
                        _artifact(
                            printer,
                            [{"slot": 0, "type": "PLA", "color": "#FFFFFF", "total_used_g": 20}],
                        )
                    )
                    await session.commit()

                    await _run_end(session, printer, "PrintEnded", _end_data("job-end-only"))
                    stock = await session.get(MaterialStock, stocks[0].id)
                    _job, records, _ledgers = await _job_and_records(session, printer.id)
                    assert stock.remaining_grams == 80
                    assert len(records) == 1
                    assert records[0].grams == 20
                    assert records[0].source == SOURCE_SLICE_EXACT
            finally:
                await engine.dispose()

        asyncio.run(scenario())

    def test_source_3mf_slot_one_based_in_settlement(self) -> None:
        async def scenario():
            engine = _engine()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
                async with maker() as session:
                    printer, stocks = await _seed_printer_and_stocks(
                        session, {0: ("PLA", "白色", 100)}
                    )
                    session.add(
                        _artifact(
                            printer,
                            [{"slot": 1, "type": "PLA", "color": "#FFFFFF", "total_used_g": 15}],
                            file_name="source.gcode.3mf",
                            kind="source_3mf",
                        )
                    )
                    await session.commit()

                    await _run_start(
                        session,
                        printer,
                        _start_data("job-source", gcode_file="source.gcode.3mf"),
                    )
                    await _run_end(
                        session,
                        printer,
                        "PrintEnded",
                        _end_data("job-source", gcode_file="source.gcode.3mf"),
                    )
                    stock = await session.get(MaterialStock, stocks[0].id)
                    _job, records, _ledgers = await _job_and_records(session, printer.id)
                    assert stock.remaining_grams == 85
                    assert len(records) == 1
                    assert records[0].tray_id == 0
                    assert records[0].grams == 15
            finally:
                await engine.dispose()

        asyncio.run(scenario())

    def test_ambiguous_exact_usage_falls_back_to_reservation(self) -> None:
        async def scenario():
            engine = _engine()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
                async with maker() as session:
                    printer, stocks = await _seed_printer_and_stocks(
                        session, {0: ("PLA", "白色", 100)}
                    )
                    # 两条无槽位的同材质条目唯一命中同一托盘 → 映射不完整，回退原策略。
                    session.add(
                        _artifact(
                            printer,
                            [
                                {"type": "PLA", "color": "#FFFFFF", "total_used_g": 10},
                                {"type": "PLA", "color": "#FFFFFF", "total_used_g": 5},
                            ],
                        )
                    )
                    await session.commit()

                    await _run_start(
                        session,
                        printer,
                        _start_data(
                            "job-fallback",
                            filament=[
                                {
                                    "tray_id": 0,
                                    "type": "PLA",
                                    "color_hex": "#FFFFFF",
                                    "total_g": 30,
                                    "used_g": 0,
                                }
                            ],
                        ),
                    )
                    await _run_end(session, printer, "PrintEnded", _end_data("job-fallback"))
                    stock = await session.get(MaterialStock, stocks[0].id)
                    job, records, _ledgers = await _job_and_records(session, printer.id)
                    assert stock.remaining_grams == 70
                    assert len(records) == 1
                    assert records[0].grams == 30
                    assert records[0].source == "mqtt_filament_total_g"
                    assert not job.spool_binding_snapshot_json.get("exact_usage_settled")
            finally:
                await engine.dispose()

        asyncio.run(scenario())

    def test_material_mismatch_exact_usage_falls_back(self) -> None:
        async def scenario():
            engine = _engine()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
                async with maker() as session:
                    printer, stocks = await _seed_printer_and_stocks(
                        session, {0: ("PLA", "白色", 100)}
                    )
                    session.add(
                        _artifact(
                            printer,
                            [{"slot": 0, "type": "PETG", "color": "#000000", "total_used_g": 20}],
                        )
                    )
                    await session.commit()

                    await _run_start(
                        session,
                        printer,
                        _start_data(
                            "job-mismatch",
                            filament=[
                                {
                                    "tray_id": 0,
                                    "type": "PLA",
                                    "color_hex": "#FFFFFF",
                                    "total_g": 30,
                                    "used_g": 0,
                                }
                            ],
                        ),
                    )
                    await _run_end(session, printer, "PrintEnded", _end_data("job-mismatch"))
                    stock = await session.get(MaterialStock, stocks[0].id)
                    job, records, _ledgers = await _job_and_records(session, printer.id)
                    assert stock.remaining_grams == 70
                    assert records[0].grams == 30
                    assert not job.spool_binding_snapshot_json.get("exact_usage_settled")
            finally:
                await engine.dispose()

        asyncio.run(scenario())

    def test_estimated_only_artifact_falls_back(self) -> None:
        async def scenario():
            engine = _engine()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
                async with maker() as session:
                    printer, stocks = await _seed_printer_and_stocks(
                        session, {0: ("PLA", "白色", 100)}
                    )
                    session.add(
                        _artifact(
                            printer,
                            [
                                {
                                    "slot": 0,
                                    "type": "PLA",
                                    "color": "#FFFFFF",
                                    "total_used_g": 20,
                                    "usage_source": SOURCE_ESTIMATED,
                                }
                            ],
                        )
                    )
                    await session.commit()

                    await _run_start(session, printer, _start_data("job-estimated"))
                    await _run_end(session, printer, "PrintEnded", _end_data("job-estimated"))
                    stock = await session.get(MaterialStock, stocks[0].id)
                    job, records, _ledgers = await _job_and_records(session, printer.id)
                    assert stock.remaining_grams == 100
                    assert records == []
                    assert not job.spool_binding_snapshot_json.get("exact_usage_settled")
                    assert job.spool_binding_snapshot_json["settle_error"] == "missing_reservation"
            finally:
                await engine.dispose()

        asyncio.run(scenario())
