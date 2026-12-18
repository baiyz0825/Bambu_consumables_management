"""普通单盘 3MF 登记入口（T2-5，kind=source_3mf）的测试。

覆盖 ``POST /plate-merger/artifacts`` 与 source_3mf 产物的读取通路：

- 登记成功：kind / 盘数 / 层数 / slice_info 精确用量正确，文件落上传目录；
- 非 3MF / 损坏文件 → 422（残留文件被清理）；缺盘 G-code → 422；
- ``GET .../layers`` 与 ``GET .../geometry`` 对 source_3mf 正常返回
  （``plate_count = 1``、``plate_changes = []``）。

3MF fixture 参照 ``test_threemf.py`` / ``test_artifact_geometry.py`` 的合成
思路：测试内用 zipfile 程序化构造最小 Bambu 3MF，产物记录放内存 SQLite
（StaticPool），文件写入 tmp_path 并 monkeypatch ``plate_merger`` 的
``_UPLOAD_DIR`` / ``_OUTPUT_DIR``。不依赖 pytest-asyncio：各测试用
``asyncio.run`` 驱动协程。
"""

from __future__ import annotations

import asyncio
import io
import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from starlette.datastructures import UploadFile

from app.api.routers import plate_merger as plate_merger_router
from app.api.routers.plate_merger import get_artifact_layers, register_source_3mf
from app.api.routers.artifact_geometry import DEFAULT_MAX_TRIANGLES, get_artifact_geometry
from app.db import models  # noqa: F401  注册模型到 Base.metadata
from app.db.base import Base

UTC = timezone.utc


# --------------------------------------------------------------------------- fixture 工具

def minimal_model() -> str:
    """最小合法主模型（parse() 只要求 3D/3dmodel.model 可解析）。"""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<model unit="millimeter" xml:lang="en-US" '
        'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
        'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021">'
        '<metadata name="Application">BambuStudio-02.05.03.61</metadata>'
        '<metadata name="Title">普通样例</metadata>'
        '<resources><object id="1" name="demo" type="model">'
        '<mesh><vertices>'
        '<vertex x="0" y="0" z="0"/><vertex x="10" y="0" z="0"/><vertex x="0" y="10" z="0"/>'
        '</vertices><triangles><triangle v1="0" v2="1" v3="2"/></triangles></mesh>'
        "</object></resources>"
        '<build><item objectid="1"/></build></model>'
    )


def sliced_gcode(layer_count: int = 3) -> str:
    """带 HEADER_BLOCK 的单盘切片 G-code（``;LAYER_CHANGE`` / ``;Z:`` 切层）。"""
    lines = ["; HEADER_BLOCK_START", "; model printing time: 10m 0s; total estimated time: 12m 0s"]
    for n in range(1, layer_count + 1):
        lines.append(f"; total layer placeholder {n}")
    lines.append("; HEADER_BLOCK_END")
    for n in range(1, layer_count + 1):
        lines.append(f";LAYER_CHANGE\n;Z:{0.2 * n:.1f}\nG1 X{10 * n} Y{10 * n}")
    return "\n".join(lines) + "\n"


def source_3mf_members(layer_count: int = 3) -> dict[str, str]:
    """一份「结构完整的最小单盘切片 3MF」成员表。"""
    settings = json.dumps(
        {
            "layer_height": "0.2",
            "filament_colour": ["#F6DA5A"],
            "filament_type": ["PLA"],
        }
    )
    slice_info = (
        '<?xml version="1.0" encoding="UTF-8"?><config>'
        '<plate><metadata key="index" value="1"/>'
        '<metadata key="prediction" value="720"/>'
        '<metadata key="weight" value="12.5"/>'
        '<filament id="1" tray_info_idx="GFL99" type="PLA" color="#F6DA5A" '
        'used_m="3.03" used_g="9.03" used_for_object="true" used_for_support="false"/>'
        "</plate></config>"
    )
    return {
        "Metadata/project_settings.config": settings,
        "Metadata/model_settings.config": (
            '<?xml version="1.0"?><config>'
            '<plate><metadata key="plater_id" value="1"/>'
            '<metadata key="gcode_file" value="Metadata/plate_1.gcode"/></plate></config>'
        ),
        "Metadata/slice_info.config": slice_info,
        "3D/3dmodel.model": minimal_model(),
        "Metadata/plate_1.gcode": sliced_gcode(layer_count),
    }


def make_upload(members: dict[str, str] | bytes, *, filename: str = "sample.3mf") -> UploadFile:
    """构造路由端点可直接消费的 ``UploadFile``（内存字节）。"""
    if isinstance(members, bytes):
        payload = members
    else:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, content in members.items():
                archive.writestr(name, content)
        payload = buffer.getvalue()
    return UploadFile(io.BytesIO(payload), filename=filename)


# --------------------------------------------------------------------------- DB 工具

def _make_engine():
    return create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )


def _run_with_db(scenario):
    """在独立内存库 session 里跑一个 ``async (session)`` 协程并取回结果。"""

    async def runner():
        engine = _make_engine()
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
            async with maker() as session:
                return await scenario(session)
        finally:
            await engine.dispose()

    return asyncio.run(runner())


def _prepare_dirs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path]:
    """monkeypatch 上传目录与输出目录（source_3mf / 合盘产物各存一处）。"""
    upload_dir = tmp_path / "uploads"
    output_dir = tmp_path / "outputs"
    upload_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(plate_merger_router, "_UPLOAD_DIR", upload_dir)
    monkeypatch.setattr(plate_merger_router, "_OUTPUT_DIR", output_dir)
    return upload_dir, output_dir


# --------------------------------------------------------------------------- 登记

class TestRegisterSource3mf:
    def test_register_success(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        upload_dir, output_dir = _prepare_dirs(monkeypatch, tmp_path)

        async def scenario(session: AsyncSession) -> dict:
            from app.db.models.merged_artifact import MergedArtifact

            upload = make_upload(source_3mf_members(), filename="挂钩.3mf")
            result = await register_source_3mf(file=upload, db=session)

            # 仍在同一 session / engine 内读回落库记录
            artifact = await session.get(MergedArtifact, UUID(result["id"]))
            return {
                "result": result,
                "row": {
                    "kind": plate_merger_router._artifact_kind(artifact),
                    "options": artifact.options_json,
                    "status": artifact.status,
                    "sources": artifact.sources_json,
                },
            }

        context = _run_with_db(scenario)
        result = context["result"]

        # kind 与校验产物
        assert result["kind"] == "source_3mf"
        assert result["plate_count"] == 1
        assert result["layer_count"] == 3
        assert result["exists"] is True
        assert result["download_url"] is None  # 下载端点只读输出目录，source_3mf 无直链
        assert result["layers_url"].startswith("/plate-merger/artifacts/")
        assert result["total_time_s"] == pytest.approx(720.0)  # slice_info 的 prediction
        assert result["total_weight_g"] == pytest.approx(12.5)

        # 精确切片用量进了 filaments_json
        filaments = result["filaments"]
        assert len(filaments) == 1
        assert filaments[0]["slot"] == 1
        assert filaments[0]["type"] == "PLA"
        assert filaments[0]["total_used_g"] == pytest.approx(9.03)
        assert filaments[0]["usage_source"] == "exact"
        assert result["usage_source"] == "exact"

        # 文件保存在上传目录（不在输出目录）
        stored = upload_dir / result["file_name"]
        assert stored.is_file()
        assert not (output_dir / result["file_name"]).exists()

        # 落库记录：种类记在 options_json.kind，层数快照在 options_json.layer_count
        row = context["row"]
        assert row["kind"] == "source_3mf"
        assert row["options"]["layer_count"] == 3
        assert row["status"] == "draft"
        assert row["sources"][0]["name"] == "挂钩.3mf"

    def test_register_corrupt_3mf_returns_422(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        upload_dir, _ = _prepare_dirs(monkeypatch, tmp_path)

        async def scenario(session: AsyncSession) -> dict:
            upload = make_upload(b"not a zip file at all", filename="broken.3mf")
            try:
                await register_source_3mf(file=upload, db=session)
            except HTTPException as exc:
                return {"status": exc.status_code, "detail": exc.detail}
            return {"status": None}

        result = _run_with_db(scenario)
        assert result["status"] == 422
        assert "解析失败" in result["detail"]
        # 失败不留残留文件
        assert list(upload_dir.iterdir()) == []

    def test_register_without_plate_gcode_returns_422(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """有模型树但没有盘 G-code（未切片工程）也不能登记。"""
        upload_dir, _ = _prepare_dirs(monkeypatch, tmp_path)
        members = source_3mf_members()
        members.pop("Metadata/plate_1.gcode")

        async def scenario(session: AsyncSession) -> dict:
            upload = make_upload(members, filename="unsliced.3mf")
            try:
                await register_source_3mf(file=upload, db=session)
            except HTTPException as exc:
                return {"status": exc.status_code, "detail": exc.detail}
            return {"status": None}

        result = _run_with_db(scenario)
        assert result["status"] == 422
        assert list(upload_dir.iterdir()) == []

    def test_register_rejects_non_3mf_suffix(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _prepare_dirs(monkeypatch, tmp_path)

        async def scenario(session: AsyncSession) -> dict:
            upload = make_upload(b"whatever", filename="notes.txt")
            try:
                await register_source_3mf(file=upload, db=session)
            except HTTPException as exc:
                return {"status": exc.status_code, "detail": exc.detail}
            return {"status": None}

        result = _run_with_db(scenario)
        assert result["status"] == 400
        assert "只接受 .3mf 文件" in result["detail"]


# --------------------------------------------------------------------------- 读取通路

class TestSource3mfReadPaths:
    def test_layers_endpoint_returns_v2_structure(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _prepare_dirs(monkeypatch, tmp_path)

        async def scenario(session: AsyncSession) -> dict:
            registered = await register_source_3mf(
                file=make_upload(source_3mf_members(), filename="sample.3mf"), db=session
            )
            layers = await get_artifact_layers(
                UUID(registered["id"]), from_layer=None, to_layer=None, db=session
            )
            return layers

        payload = _run_with_db(scenario)

        assert payload["schema_version"] == 2
        assert payload["count"] == 3
        assert payload["plate_index"] == 1
        # 普通 3MF：单盘，无换盘边界
        assert payload["plate_count"] == 1
        assert payload["plate_start_layers"] == [1]
        assert payload["plate_changes"] == []
        assert payload["layers"] == [
            [0.2, 10.0, 10.0, 10.0, 10.0],
            [0.4, 20.0, 20.0, 20.0, 20.0],
            [0.6, 30.0, 30.0, 30.0, 30.0],
        ]
        # 头部总量可信（单盘）→ 逐层线性均摊
        assert all(meta["time_estimated"] for meta in payload["layer_meta"])
        assert payload["layer_meta"][0]["time_s"] is not None

    def test_geometry_endpoint_returns_objects(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _prepare_dirs(monkeypatch, tmp_path)

        async def scenario(session: AsyncSession) -> dict:
            registered = await register_source_3mf(
                file=make_upload(source_3mf_members(), filename="sample.3mf"), db=session
            )
            return await get_artifact_geometry(
                UUID(registered["id"]), max_triangles=DEFAULT_MAX_TRIANGLES, db=session
            )

        payload = _run_with_db(scenario)

        assert payload["schema_version"] == 1
        assert payload["truncated"] is False
        assert len(payload["objects"]) == 1
        assert payload["objects"][0]["name"] == "demo"
        assert payload["objects"][0]["triangles"] == [0, 1, 2]
        assert payload["bounds"] is not None
