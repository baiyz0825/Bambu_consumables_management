"""真实打印件几何端点（T3-2）的测试。

覆盖 ``GET /plate-merger/artifacts/{id}/geometry``：
- 正常 payload：objects（顶点烘焙 component 变换 + build transform）、
  filaments（project_settings 派生）、bounds、schema_version；
- ``max_triangles`` 截断：超出后置 ``truncated``，后续对象被跳过；
- 错误路径：产物不存在 404、产物文件缺失 404、损坏 3MF 422。

3MF fixture 参照 ``test_threemf.py`` 的合成思路：测试内用 zipfile
程序化构造最小 Bambu 3MF，产物记录放内存 SQLite（StaticPool），
产物文件写入 tmp_path 并 monkeypatch ``plate_merger._OUTPUT_DIR``。
不依赖 pytest-asyncio：各测试用 ``asyncio.run`` 驱动协程。
"""

from __future__ import annotations

import asyncio
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.routers import plate_merger as plate_merger_router
from app.api.routers.artifact_geometry import DEFAULT_MAX_TRIANGLES, get_artifact_geometry
from app.db import models  # noqa: F401  注册模型到 Base.metadata
from app.db.base import Base
from app.db.models.merged_artifact import MergedArtifact

UTC = timezone.utc


# --------------------------------------------------------------------------- fixture 工具

def mesh_xml(vertices: list[tuple[float, float, float]], triangles: list[tuple[int, int, int]]) -> str:
    vertex_part = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in vertices)
    triangle_part = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in triangles)
    return f"<mesh><vertices>{vertex_part}</vertices><triangles>{triangle_part}</triangles></mesh>"


def geometry_fixture_members() -> dict[str, str]:
    """最小几何 3MF：顶层对象 1（component 引用子模型）+ 对象 2（内嵌 mesh）。

    - 对象 1：component 自带平移 (10, 20, 30)，子模型 4 顶点 / 2 三角形；
    - 对象 2：内嵌 3 顶点 / 1 三角形，对象级 extruder="2"；
    - build item：objectid=1，build 变换平移 (100, 200, 0)。
    """
    settings = (
        '{"layer_height":"0.2",'
        '"filament_colour":["#F6DA5A","#161616"],'
        '"filament_type":["PLA","PETG"]}'
    )
    plates_meta = (
        '<plate><metadata key="plater_id" value="1"/>'
        '<metadata key="gcode_file" value="Metadata/plate_1.gcode"/></plate>'
    )
    objects_xml = (
        '<object id="1" name="top1" type="model">'
        '<components><component p:path="/Objects/object_1.model" objectid="1" '
        'transform="1 0 0 0 1 0 0 0 1 10 20 30"/></components>'
        "</object>"
        '<object id="2" type="model" extruder="2">'
        f"{mesh_xml([(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)], [(0, 1, 2)])}"
        "</object>"
    )
    build_xml = (
        '<item objectid="1" transform="1 0 0 0 1 0 0 0 1 100 200 0" print_sequence="by object"/>'
        '<item objectid="2"/>'
    )
    model = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<model unit="millimeter" xml:lang="en-US" '
        'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
        'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021" '
        'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" '
        f'requiredextensions="p"><resources>{objects_xml}</resources><build>{build_xml}</build></model>'
    )
    sub_model = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
        '<resources><object id="1" name="part-a" type="model">'
        f"{mesh_xml([(0.0, 0.0, 0.0), (5.0, 0.0, 0.0), (0.0, 5.0, 0.0), (0.0, 0.0, 3.0)], [(0, 1, 2), (0, 2, 3)])}"
        "</object></resources><build/></model>"
    )
    return {
        "Metadata/project_settings.config": settings,
        "Metadata/model_settings.config": f'<?xml version="1.0"?><config>{plates_meta}</config>',
        "3D/3dmodel.model": model,
        "3D/Objects/object_1.model": sub_model,
    }


def write_3mf(path: Path, members: dict[str, str]) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return path


# --------------------------------------------------------------------------- DB 工具

def _make_engine():
    return create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )


async def _seed_artifact(session: AsyncSession, *, file_name: str) -> UUID:
    """登记一条产物记录（文件是否真实存在由调用方准备）。"""
    artifact = MergedArtifact(
        file_name=file_name,
        file_path=str(Path(plate_merger_router._OUTPUT_DIR) / file_name),
        file_size=123,
        created_at=datetime(2026, 12, 18, tzinfo=UTC),
    )
    session.add(artifact)
    await session.commit()
    return artifact.id


def _call(*, file_name: str = "geometry.3mf", max_triangles: int | None = None) -> dict:
    """驱动端点协程：独立 engine + session，登记一条产物记录后请求几何。

    直接调用路由函数时 FastAPI 不会解析 ``Query`` 默认值，
    因此 ``max_triangles`` 总是显式传 int。
    """

    async def scenario() -> dict:
        engine = _make_engine()
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
            async with maker() as session:
                artifact_id = await _seed_artifact(session, file_name=file_name)
                return await get_artifact_geometry(
                    artifact_id,
                    max_triangles=max_triangles if max_triangles is not None else DEFAULT_MAX_TRIANGLES,
                    db=session,
                )
        finally:
            await engine.dispose()

    return asyncio.run(scenario())


class TestGeometryEndpoint:
    def _prepare(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, members: dict[str, str] | None = None) -> None:
        """monkeypatch 输出目录并写入 fixture 文件（产物记录由 _call 自行登记）。"""
        output_dir = tmp_path / "outputs"
        output_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(plate_merger_router, "_OUTPUT_DIR", output_dir)
        write_3mf(output_dir / "geometry.3mf", members or geometry_fixture_members())

    def test_full_payload(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self._prepare(monkeypatch, tmp_path)
        payload = _call()

        assert payload["artifact_id"]  # UUID 字符串，由端点回填
        assert payload["schema_version"] == 1
        assert payload["truncated"] is False

        # 耗材槽位（project_settings 派生）
        assert payload["filaments"] == [
            {"slot": 1, "color": "#F6DA5A"},
            {"slot": 2, "color": "#161616"},
        ]

        # 两个对象：对象 1（component 引用）+ 对象 2（内嵌 mesh）
        objects = payload["objects"]
        assert len(objects) == 2

        first = objects[0]
        assert first["object_id"] == 1
        assert first["name"] == "top1"
        assert first["transform"] == [1, 0, 0, 0, 1, 0, 0, 0, 1, 100, 200, 0]
        assert first["filament_index"] is None  # 对象与部件都未标 extruder
        # 4 顶点（12 个浮点），component 平移 (10, 20, 30) 已烘焙进顶点
        assert first["vertices"] == [10.0, 20.0, 30.0, 15.0, 20.0, 30.0, 10.0, 25.0, 30.0, 10.0, 20.0, 33.0]
        assert first["triangles"] == [0, 1, 2, 0, 2, 3]

        second = objects[1]
        assert second["object_id"] == 2
        assert second["transform"] == [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0]  # build item 未提供 transform → 单位阵
        assert second["filament_index"] == 1  # 对象级 extruder="2"（1-based）→ 0-based 1
        assert len(second["vertices"]) == 9
        assert second["triangles"] == [0, 1, 2]

        # 包围盒（盘面坐标 = 对象顶点 × build 变换后的累计范围）
        bounds = payload["bounds"]
        assert bounds is not None
        # 对象 1 顶点 x∈[10, 115], y∈[20, 225], z∈[30, 33]；对象 2 x∈[0, 1], y∈[0, 1], z∈[0, 0]
        assert bounds[0] == 0.0 and bounds[3] == 115.0
        assert bounds[1] == 0.0 and bounds[4] == 225.0
        assert bounds[2] == 0.0 and bounds[5] == 33.0

    def test_max_triangles_truncates(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self._prepare(monkeypatch, tmp_path)
        payload = _call(max_triangles=2)

        assert payload["truncated"] is True
        # 预算被对象 1（2 个三角形）用完 → 对象 2 不再输出
        assert len(payload["objects"]) == 1
        assert len(payload["objects"][0]["triangles"]) == 6

    def test_max_triangles_truncates_within_single_object(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """只有一个对象时，对象内截断也要置 truncated。"""
        self._prepare(monkeypatch, tmp_path)
        payload = _call(max_triangles=1)

        assert payload["truncated"] is True
        assert len(payload["objects"]) == 1
        assert len(payload["objects"][0]["triangles"]) == 3  # 2 个三角形只保留 1 个

    def test_artifact_missing(self, tmp_path: Path) -> None:
        async def scenario() -> None:
            engine = _make_engine()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
                async with maker() as session:
                    with pytest.raises(HTTPException) as exc_info:
                        await get_artifact_geometry(UUID("00000000-0000-0000-0000-000000000000"), db=session)
                    assert exc_info.value.status_code == 404
                    assert exc_info.value.detail == "产物不存在"
            finally:
                await engine.dispose()

        asyncio.run(scenario())

    def test_file_missing(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        output_dir = tmp_path / "outputs-empty"
        output_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(plate_merger_router, "_OUTPUT_DIR", output_dir)

        async def scenario() -> None:
            engine = _make_engine()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
                async with maker() as session:
                    artifact_id = await _seed_artifact(session, file_name="ghost.3mf")
                    with pytest.raises(HTTPException) as exc_info:
                        await get_artifact_geometry(artifact_id, db=session)
                    assert exc_info.value.status_code == 404
                    assert exc_info.value.detail == "产物文件已不存在"
            finally:
                await engine.dispose()

        asyncio.run(scenario())

    def test_corrupt_3mf_returns_422(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        output_dir = tmp_path / "outputs-bad"
        output_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(plate_merger_router, "_OUTPUT_DIR", output_dir)
        (output_dir / "geometry.3mf").write_bytes(b"not a zip file at all")

        async def scenario() -> dict:
            engine = _make_engine()
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
                async with maker() as session:
                    artifact_id = await _seed_artifact(session, file_name="geometry.3mf")
                    with pytest.raises(HTTPException) as exc_info:
                        await get_artifact_geometry(artifact_id, db=session)
                    return {"status": exc_info.value.status_code, "detail": exc_info.value.detail}
            finally:
                await engine.dispose()

        result = asyncio.run(scenario())
        assert result["status"] == 422
        assert "解析 3MF 失败" in result["detail"]
