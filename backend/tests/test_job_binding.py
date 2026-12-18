"""T2-4 当前打印任务与层索引绑定的测试。

覆盖：

- ``app.services.job_binding.match_artifact`` 纯函数：gcode_file 精确
  匹配（file_name / 来源文件名）、subtask_name 兜底、去扩展名 + 大小写
  宽松匹配、盘号（plate）消歧、多产物同名取最新、本机下发优先、
  无匹配与缺参时的 reason；
- ``GET /realtime/printers/{id}/job-layers``：内存 SQLite（StaticPool）
  种子打印机 / 事件 / 产物 + ``monkeypatch plate_merger._OUTPUT_DIR``，
  直接驱动路由协程（风格同 ``test_artifact_geometry.py``，不依赖
  pytest-asyncio）。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.routers import plate_merger as plate_merger_router
from app.api.routers.job_layers import get_printer_job_layers
from app.db import models  # noqa: F401  注册模型到 Base.metadata
from app.db.base import Base
from app.db.models.merged_artifact import MergedArtifact
from app.db.models.normalized_event import NormalizedEvent
from app.db.models.printer import Printer
from app.services.job_binding import (
    CONFIDENCE_FALLBACK_GCODE,
    CONFIDENCE_GCODE_FILE_EXACT,
    CONFIDENCE_GCODE_FILE_SOURCE,
    CONFIDENCE_SUBTASK_EXACT,
    match_artifact,
)

UTC = timezone.utc


# ---------------------------------------------------------------------------
# 纯函数 match_artifact
# ---------------------------------------------------------------------------


def _artifact(
    *,
    name: str,
    artifact_id: str | None = None,
    sources: list[dict] | None = None,
    printer_id: str | None = None,
    created_at: datetime | None = None,
) -> dict:
    return {
        "id": artifact_id or str(uuid4()),
        "file_name": name,
        "sources": sources if sources is not None else [],
        "printer_id": printer_id,
        "created_at": created_at or datetime(2026, 12, 18, tzinfo=UTC),
    }


class TestMatchArtifactPure:
    def test_exact_gcode_file_matches_file_name(self) -> None:
        artifact = _artifact(name="merged_20261218_abc.gcode.3mf")
        result = match_artifact("merged_20261218_abc.gcode.3mf", "something", [artifact])
        assert result["matched"] is True
        assert result["artifact_id"] == artifact["id"]
        assert result["match_basis"] == "gcode_file"
        assert result["confidence"] == CONFIDENCE_GCODE_FILE_EXACT
        assert result["reason"] is None

    def test_exact_gcode_file_matches_source_name(self) -> None:
        """gcode_file 命中来源文件名（直接打印某个源 3MF 的场景）。"""
        artifact = _artifact(
            name="merged.gcode.3mf",
            sources=[{"name": "benchy.3mf", "plate": 1, "time_s": 100, "weight_g": 5}],
        )
        result = match_artifact("benchy.3mf", None, [artifact])
        assert result["matched"] is True
        assert result["match_basis"] == "gcode_file"
        assert result["confidence"] == CONFIDENCE_GCODE_FILE_SOURCE

    def test_subtask_name_fallback(self) -> None:
        artifact = _artifact(name="merged.gcode.3mf")
        result = match_artifact(None, "merged.gcode.3mf", [artifact])
        assert result["matched"] is True
        assert result["match_basis"] == "subtask_name"
        assert result["confidence"] == CONFIDENCE_SUBTASK_EXACT

    def test_loose_match_strips_extensions_and_case(self) -> None:
        artifact = _artifact(name="Benchy.gcode.3mf")
        result = match_artifact("benchy.3mf", None, [artifact])
        assert result["matched"] is True
        assert result["match_basis"] == "fallback"
        assert result["confidence"] == pytest.approx(CONFIDENCE_FALLBACK_GCODE)

    def test_loose_match_via_subtask(self) -> None:
        artifact = _artifact(
            name="merged.gcode.3mf",
            sources=[{"name": "vase.3mf", "plate": 2, "time_s": 1, "weight_g": 1}],
        )
        result = match_artifact(None, "Vase.gcode", [artifact])
        assert result["matched"] is True
        assert result["match_basis"] == "fallback"

    def test_no_match_reason(self) -> None:
        artifacts = [_artifact(name="a.gcode.3mf"), _artifact(name="b.gcode.3mf")]
        result = match_artifact("other.gcode.3mf", "other", artifacts)
        assert result["matched"] is False
        assert result["artifact_id"] is None
        assert result["match_basis"] is None
        assert result["confidence"] is None
        assert "不匹配" in result["reason"]

    def test_no_names_reason(self) -> None:
        result = match_artifact(None, None, [_artifact(name="a.3mf")])
        assert result["matched"] is False
        assert "没有 gcode_file" in result["reason"]

    def test_no_artifacts_reason(self) -> None:
        result = match_artifact("a.3mf", None, [])
        assert result["matched"] is False
        assert "还没有任何合盘产物记录" in result["reason"]

    def test_empty_strings_treated_as_missing(self) -> None:
        assert match_artifact("  ", "", [_artifact(name="a.3mf")])["matched"] is False

    def test_duplicate_names_take_newest(self) -> None:
        """多份产物同名（历史合盘）：取 created_at 最新的一份。"""
        old = _artifact(name="merged.gcode.3mf", created_at=datetime(2026, 12, 1, tzinfo=UTC))
        new = _artifact(name="merged.gcode.3mf", created_at=datetime(2026, 12, 18, tzinfo=UTC))
        result = match_artifact("merged.gcode.3mf", None, [old, new])
        assert result["artifact_id"] == new["id"]

    def test_printer_id_tiebreak(self) -> None:
        """同名产物平分时，绑定到本打印机下发的产物优先。"""
        mine = _artifact(
            name="merged.gcode.3mf",
            printer_id="11111111-1111-1111-1111-111111111111",
            created_at=datetime(2026, 12, 1, tzinfo=UTC),
        )
        newer_other = _artifact(name="merged.gcode.3mf", created_at=datetime(2026, 12, 18, tzinfo=UTC))
        result = match_artifact(
            "merged.gcode.3mf",
            None,
            [newer_other, mine],
            printer_id="11111111-1111-1111-1111-111111111111",
        )
        assert result["artifact_id"] == mine["id"]

    def test_plate_hint_prefers_matching_source_plate(self) -> None:
        """同名源文件合了不同盘 → plate 提示用于在多份产物之间消歧。"""
        plate_one = _artifact(
            name="merged_p1.gcode.3mf",
            sources=[{"name": "benchy.3mf", "plate": 1, "time_s": 1, "weight_g": 1}],
        )
        plate_two = _artifact(
            name="merged_p2.gcode.3mf",
            sources=[{"name": "benchy.3mf", "plate": 2, "time_s": 1, "weight_g": 1}],
        )
        result = match_artifact(None, "benchy_plate2", [plate_one, plate_two])
        assert result["matched"] is True
        assert result["artifact_id"] == plate_two["id"]

        result_p1 = match_artifact(None, "benchy_plate1", [plate_one, plate_two])
        assert result_p1["artifact_id"] == plate_one["id"]

    def test_plate_hint_no_match_falls_back_to_plain(self) -> None:
        """盘号提示但来源无盘号：不应因此拒绝匹配。"""
        artifact = _artifact(name="benchy.gcode.3mf")
        result = match_artifact("benchy_plate9.gcode.3mf", None, [artifact])
        assert result["matched"] is True
        assert result["match_basis"] == "fallback"


# ---------------------------------------------------------------------------
# API 集成测试（内存 SQLite + 种子数据）
# ---------------------------------------------------------------------------


def _make_engine():
    return create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )


def _event_data(gcode_file: str | None, subtask_name: str | None = None, gcode_state: str = "RUNNING") -> dict:
    data: dict = {"gcode_state": gcode_state, "stage": "printing"}
    if gcode_file:
        data["gcode_file"] = gcode_file
    if subtask_name:
        data["subtask_name"] = subtask_name
    return data


class TestJobLayersEndpoint:
    async def _seed(
        self,
        session: AsyncSession,
        *,
        gcode_file: str | None = "merged.gcode.3mf",
        subtask_name: str | None = None,
        gcode_state: str = "RUNNING",
        artifacts: list[dict] | None = None,
        with_printer: bool = True,
        with_event: bool | None = None,
    ) -> tuple[Printer | None, list[MergedArtifact]]:
        printer = None
        if with_printer:
            printer = Printer(
                ip="192.168.1.50",
                serial="SERIAL-1",
                alias="X1C",
                model="X1C",
                lan_access_code_enc="enc",
                status="online",
                link_used="lan",
            )
            session.add(printer)
            await session.flush()
            if with_event is None:
                with_event = bool(gcode_file or subtask_name)
            if with_event:
                session.add(
                    NormalizedEvent(
                        event_id="evt-1",
                        printer_id=printer.id,
                        type="PrintProgress",
                        occurred_at=datetime(2026, 12, 18, 0, 0, 0, tzinfo=UTC),
                        data_json=_event_data(gcode_file, subtask_name, gcode_state),
                        created_at=datetime(2026, 12, 18, 0, 0, 0, tzinfo=UTC),
                    )
                )
        created: list[MergedArtifact] = []
        for spec in artifacts or []:
            artifact = MergedArtifact(
                file_name=spec["file_name"],
                file_path=str(plate_merger_router._OUTPUT_DIR / spec["file_name"]),
                file_size=123,
                plate_count=spec.get("plate_count", 1),
                sources_json=spec.get("sources", []),
                printer_id=UUID(spec["printer_id"]) if spec.get("printer_id") and printer else None,
                status="draft",
                created_at=spec.get("created_at", datetime(2026, 12, 18, tzinfo=UTC)),
            )
            session.add(artifact)
            created.append(artifact)
        await session.commit()
        return printer, created

    def _call(self, seed) -> dict | HTTPException:
        """驱动端点协程：seed(session) 先种数据，再请求 job-layers。

        返回 payload；端点抛 HTTPException 时原样回传由断言处理。
        """

        async def scenario():
            engine = _make_engine()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
                async with maker() as session:
                    printer, _artifacts = await seed(session)
                    try:
                        return await get_printer_job_layers(printer.id if printer else uuid4(), db=session)
                    except HTTPException as exc:
                        return exc
            finally:
                await engine.dispose()

        return asyncio.run(scenario())

    def test_printer_missing_404(self) -> None:
        result = self._call(lambda session: self._seed(session, with_printer=False, gcode_file=None))
        assert isinstance(result, HTTPException)
        assert result.status_code == 404
        assert result.detail == "打印机不存在"

    def test_no_event_returns_unmatched(self) -> None:
        async def seed(session):
            return await self._seed(session, gcode_file=None)

        payload = self._call(seed)
        assert payload["matched"] is False
        assert payload["gcode_file"] is None
        assert "没有 gcode_file" in payload["reason"]
        # 无事件：新鲜度三件套如实返回
        assert payload["state"]["read_at"] is None
        assert payload["state"]["stale"] is True

    def test_event_without_file_name_returns_unmatched(self) -> None:
        async def seed(session):
            return await self._seed(session, gcode_file=None, subtask_name=None, gcode_state="IDLE", with_event=True)

        payload = self._call(seed)
        assert payload["matched"] is False
        assert payload["state"]["gcode_state"] == "IDLE"

    def test_exact_match_returns_artifact_and_urls(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        output_dir = tmp_path / "outputs"
        output_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(plate_merger_router, "_OUTPUT_DIR", output_dir)
        (output_dir / "merged.gcode.3mf").write_bytes(b"artifact")

        async def seed(session):
            return await self._seed(
                session,
                gcode_file="merged.gcode.3mf",
                gcode_state="RUNNING",
                artifacts=[{"file_name": "merged.gcode.3mf"}],
            )

        payload = self._call(seed)
        assert payload["matched"] is True
        assert payload["match_basis"] == "gcode_file"
        assert payload["confidence"] == CONFIDENCE_GCODE_FILE_EXACT
        assert payload["artifact"]["file_name"] == "merged.gcode.3mf"
        assert payload["artifact"]["exists"] is True
        assert payload["plate_count"] == 1
        artifact_id = payload["artifact_id"]
        assert payload["layers_url"] == f"/plate-merger/artifacts/{artifact_id}/layers"
        assert payload["geometry_url"] == f"/plate-merger/artifacts/{artifact_id}/geometry"
        # 打印态说明
        assert payload["state"]["gcode_state"] == "RUNNING"
        assert payload["state"]["printing"] is True
        assert payload["reason"] is None

    def test_non_running_state_still_matches(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        """gcode_state=FINISH 时仍返回匹配（前端可能要预览），printing=False。"""
        output_dir = tmp_path / "outputs"
        output_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(plate_merger_router, "_OUTPUT_DIR", output_dir)

        async def seed(session):
            return await self._seed(
                session,
                gcode_file="merged.gcode.3mf",
                gcode_state="FINISH",
                artifacts=[{"file_name": "merged.gcode.3mf"}],
            )

        payload = self._call(seed)
        assert payload["matched"] is True
        assert payload["state"]["gcode_state"] == "FINISH"
        assert payload["state"]["printing"] is False

    def test_loose_match_via_subtask(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        output_dir = tmp_path / "outputs"
        output_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(plate_merger_router, "_OUTPUT_DIR", output_dir)

        async def seed(session):
            return await self._seed(
                session,
                gcode_file=None,
                subtask_name="Benchy.gcode",
                artifacts=[{"file_name": "benchy.gcode.3mf"}],
            )

        payload = self._call(seed)
        assert payload["matched"] is True
        assert payload["match_basis"] == "fallback"

    def test_no_artifact_record_returns_unmatched(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        output_dir = tmp_path / "outputs"
        output_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(plate_merger_router, "_OUTPUT_DIR", output_dir)

        async def seed(session):
            return await self._seed(session, gcode_file="merged.gcode.3mf", artifacts=[])

        payload = self._call(seed)
        assert payload["matched"] is False
        assert "产物记录" in payload["reason"]

    def test_unrelated_artifact_returns_unmatched(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        output_dir = tmp_path / "outputs"
        output_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(plate_merger_router, "_OUTPUT_DIR", output_dir)

        async def seed(session):
            return await self._seed(
                session,
                gcode_file="merged.gcode.3mf",
                artifacts=[{"file_name": "unrelated.3mf"}],
            )

        payload = self._call(seed)
        assert payload["matched"] is False
        assert "不匹配" in payload["reason"]
