"""打印前风险检查（T4-4）的测试。

覆盖两层：

1. **纯函数**：高窄比 / 贴床面积比 / 薄壁最小间距 / 构建体积越界 /
   耗材×热床温度校验 / G-code 头部热床温度扫描 —— 用手工构造的顶点 /
   三角形断言命中与未命中两个方向；
2. **API 层**：``GET /plate-merger/artifacts/{id}/checks`` —— 命中预期的
   风险（高窄、薄壁、小底座、越界对象）、损坏文件 422 不 500、
   缓存命中不重复解析、KIND_MERGED 按盘分组。

3MF fixture 参照 ``test_source_3mf_artifacts.py`` 的合成思路：测试内用
zipfile 程序化构造最小 Bambu 3MF，产物记录放内存 SQLite（StaticPool），
文件写入 tmp_path 并 monkeypatch ``_UPLOAD_DIR`` / ``_OUTPUT_DIR``。
"""

from __future__ import annotations

import asyncio
import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.api.routers import plate_merger as plate_merger_router
from app.api.routers.plate_merger import get_artifact_checks, register_source_3mf
from app.db import models  # noqa: F401  注册模型到 Base.metadata
from app.db.base import Base
from app.db.models.merged_artifact import MergedArtifact
from app.services import print_risk
from app.services.print_risk import (
    bake_object_vertices,
    bed_contact_ratio,
    bed_contact_stats,
    bed_temperature_check,
    build_risk_payload,
    build_volume_violations,
    filament_chamber_hints,
    scan_bed_temperatures,
    tall_narrow_ratio,
    thin_wall_min_gap,
)
from tests.test_source_3mf_artifacts import (
    _prepare_dirs,
    _run_with_db,
    make_upload,
)


# --------------------------------------------------------------------------- 几何 fixture

def box_geometry(
    x0: float, x1: float, y0: float, y1: float, z0: float, z1: float
) -> tuple[tuple[tuple[float, float, float], ...], tuple[tuple[int, int, int], ...]]:
    """轴对齐长方体：8 顶点 + 12 三角形（外向法线，顶/底/四壁各两片）。"""
    vertices = (
        (x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),  # 底面 0..3
        (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1),  # 顶面 4..7
    )
    triangles = (
        (0, 2, 1), (0, 3, 2),  # 底 -z
        (4, 5, 6), (4, 6, 7),  # 顶 +z
        (0, 1, 5), (0, 5, 4),  # 前 -y
        (3, 6, 2), (3, 7, 6),  # 后 +y
        (0, 7, 3), (0, 4, 7),  # 左 -x
        (1, 2, 6), (1, 6, 5),  # 右 +x
    )
    return vertices, triangles


def pyramid_apex_down(
    half: float = 50.0, height: float = 50.0
) -> tuple[tuple[tuple[float, float, float], ...], tuple[tuple[int, int, int], ...]]:
    """尖朝下的四棱锥：床面只有尖点接触（贴床面积 ≈ 0）。"""
    vertices = (
        (0.0, 0.0, 0.0),          # 尖点
        (-half, -half, height),
        (half, -half, height),
        (half, half, height),
        (-half, half, height),
    )
    triangles = (
        (0, 2, 1), (0, 3, 2), (0, 4, 3), (0, 1, 4),
        (1, 2, 3), (1, 3, 4),
    )
    return vertices, triangles


# --------------------------------------------------------------------------- 纯函数

class TestTallNarrowRatio:
    def test_normal_and_threshold(self) -> None:
        assert tall_narrow_ratio(100.0, 10.0) == pytest.approx(10.0)
        assert tall_narrow_ratio(10.0, 10.0) == pytest.approx(1.0)

    def test_invalid_inputs_return_none(self) -> None:
        assert tall_narrow_ratio(10.0, 0.0) is None
        assert tall_narrow_ratio(0.0, 10.0) is None
        assert tall_narrow_ratio(None, 10.0) is None  # type: ignore[arg-type]


class TestBedContactRatio:
    def test_ratio(self) -> None:
        assert bed_contact_ratio(25.0, 100.0) == pytest.approx(0.25)

    def test_invalid_footprint_returns_none(self) -> None:
        assert bed_contact_ratio(25.0, 0.0) is None
        assert bed_contact_ratio(25.0, -1.0) is None


class TestBedContactStats:
    def test_cube_full_contact(self) -> None:
        vertices, triangles = box_geometry(0, 10, 0, 10, 0, 10)
        contact, footprint, bottom = bed_contact_stats(vertices, triangles)
        assert contact == pytest.approx(100.0)
        assert footprint == pytest.approx(100.0)
        assert bottom == 2  # 底面两片三角形
        assert bed_contact_ratio(contact, footprint) == pytest.approx(1.0)

    def test_apex_down_pyramid_no_contact(self) -> None:
        vertices, triangles = pyramid_apex_down()
        contact, footprint, bottom = bed_contact_stats(vertices, triangles)
        assert bottom == 0
        assert contact == pytest.approx(0.0)
        assert footprint == pytest.approx(100.0 * 100.0)
        assert bed_contact_ratio(contact, footprint) == pytest.approx(0.0)

    def test_empty_mesh_returns_none(self) -> None:
        assert bed_contact_stats((), ()) is None


class TestThinWallMinGap:
    def test_thin_plate_detected(self) -> None:
        # 0.2mm 厚的薄板：顶 / 底面法向相反，间距 0.2 < 线宽 0.42
        vertices, triangles = box_geometry(0, 20, 0, 0.2, 0, 10)
        gap, truncated = thin_wall_min_gap(vertices, triangles)
        assert truncated is False
        assert gap is not None
        assert gap == pytest.approx(0.2, abs=1e-6)

    def test_solid_cube_not_thin(self) -> None:
        vertices, triangles = box_geometry(0, 10, 0, 10, 0, 10)
        gap, truncated = thin_wall_min_gap(vertices, triangles)
        assert truncated is False
        assert gap == pytest.approx(10.0)  # 最小对向面间距 = 尺寸本身

    def test_no_opposite_faces_returns_none(self) -> None:
        # 单三角形：没有对向面
        vertices = ((0, 0, 0), (10, 0, 0), (0, 10, 0))
        triangles = ((0, 1, 2),)
        gap, truncated = thin_wall_min_gap(vertices, triangles)
        assert gap is None
        assert truncated is False

    def test_empty_mesh(self) -> None:
        assert thin_wall_min_gap((), ()) == (None, False)

    def test_stacked_boxes_coincident_planes_not_flagged(self) -> None:
        # 两个 10mm 方块叠放：接触面共面（间距 0），不应判成薄壁
        bottom = box_geometry(0, 10, 0, 10, 0, 10)
        top = box_geometry(0, 10, 0, 10, 10, 20)
        vertices = bottom[0] + top[0]
        offset = len(bottom[0])
        triangles = bottom[1] + tuple(
            (a + offset, b + offset, c + offset) for a, b, c in top[1]
        )
        gap, _truncated = thin_wall_min_gap(vertices, triangles)
        assert gap == pytest.approx(10.0)  # 最小非共面对间距 = 10（各盒自身高度）


class TestBuildVolumeViolations:
    def test_centered_object_fits(self) -> None:
        box = (-50.0, 50.0, -50.0, 50.0, 0.0, 100.0)
        assert build_volume_violations(box, (256.0, 256.0, 256.0)) is None

    def test_corner_object_fits(self) -> None:
        box = (10.0, 60.0, 10.0, 60.0, 0.0, 100.0)
        assert build_volume_violations(box, (256.0, 256.0, 256.0)) is None

    def test_object_beyond_volume_flagged(self) -> None:
        box = (300.0, 310.0, 0.0, 10.0, 0.0, 10.0)
        violation = build_volume_violations(box, (256.0, 256.0, 256.0))
        assert violation is not None
        assert violation["fits_corner_frame"] is False
        assert violation["fits_centered_frame"] is False
        assert violation["problems"]

    def test_oversized_object_flagged(self) -> None:
        box = (0.0, 300.0, 0.0, 10.0, 0.0, 10.0)
        violation = build_volume_violations(box, (256.0, 256.0, 256.0))
        assert violation is not None
        assert any("超过构建面积" in p for p in violation["problems"])


# --------------------------------------------------------------------------- 元数据检查

class TestBedTemperatureCheck:
    def test_pla_too_hot_warns(self) -> None:
        check = bed_temperature_check(["PLA"], 100.0)
        assert check is not None
        assert check.severity == "warning"
        assert check.code == "bed_temperature"

    def test_abs_too_cold_info(self) -> None:
        check = bed_temperature_check(["ABS"], 60.0)
        assert check is not None
        assert check.severity == "info"

    def test_in_range_ok(self) -> None:
        check = bed_temperature_check(["PLA"], 55.0)
        assert check is not None
        assert check.severity == "ok"

    def test_missing_temp_hits_ok_with_reason(self) -> None:
        check = bed_temperature_check(["PLA"], None)
        assert check is not None
        assert check.severity == "ok"
        assert check.detail == {}

    def test_unknown_material_ok(self) -> None:
        check = bed_temperature_check(["MYSTERY-X"], 55.0)
        assert check is not None
        assert check.severity == "ok"


class TestFilamentChamberHints:
    def test_abs_hint(self) -> None:
        checks = filament_chamber_hints(["ABS"])
        assert len(checks) == 1
        assert checks[0].severity == "info"
        assert checks[0].code == "filament_abs"
        assert "封闭腔" in checks[0].message

    def test_pc_hint_is_warning(self) -> None:
        checks = filament_chamber_hints(["PC"])
        assert checks[0].severity == "warning"

    def test_common_material_ok(self) -> None:
        checks = filament_chamber_hints(["PLA", "PETG"])
        assert len(checks) == 1
        assert checks[0].severity == "ok"

    def test_empty_types_no_check(self) -> None:
        assert filament_chamber_hints([None, ""]) == []


class TestScanBedTemperatures:
    def test_reads_m190_from_gcode_head(self, tmp_path: Path) -> None:
        gcode = "; start\nM140 S50\nM190 S55\n;LAYER_CHANGE\n"
        members = {"Metadata/plate_1.gcode": gcode}
        path = tmp_path / "sample.3mf"
        with zipfile.ZipFile(path, "w") as archive:
            for name, content in members.items():
                archive.writestr(name, content)
        temps = scan_bed_temperatures(path)
        assert temps == {1: 55.0}

    def test_unreadable_file_returns_empty(self, tmp_path: Path) -> None:
        path = tmp_path / "broken.3mf"
        path.write_bytes(b"not a zip")
        assert scan_bed_temperatures(path) == {}


# --------------------------------------------------------------------------- 整包 payload

class TestBuildRiskPayload:
    def _members(
        self,
        vertices,
        triangles,
        *,
        build_transform: str | None = None,
        bed_gcode: str = "M140 S55\n",
    ) -> dict[str, str]:
        mesh_vertices = "".join(
            f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in vertices
        )
        mesh_triangles = "".join(
            f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in triangles
        )
        transform_attr = f' transform="{build_transform}"' if build_transform else ""
        model = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<model unit="millimeter" xml:lang="en-US" '
            'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
            '<metadata name="Application">BambuStudio-02.05.03.61</metadata>'
            '<resources><object id="1" name="demo" type="model">'
            f"<mesh><vertices>{mesh_vertices}</vertices>"
            f"<triangles>{mesh_triangles}</triangles></mesh>"
            "</object></resources>"
            f'<build><item objectid="1"{transform_attr}/></build></model>'
        )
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
            '<filament id="1" type="PLA" used_m="3.03" used_g="9.03"/></plate></config>'
        )
        return {
            "Metadata/project_settings.config": settings,
            "Metadata/model_settings.config": (
                '<?xml version="1.0"?><config>'
                '<plate><metadata key="plater_id" value="1"/>'
                '<metadata key="gcode_file" value="Metadata/plate_1.gcode"/></plate></config>'
            ),
            "Metadata/slice_info.config": slice_info,
            "3D/3dmodel.model": model,
            "Metadata/plate_1.gcode": "; HEADER_BLOCK_START\n; " + bed_gcode + "; HEADER_BLOCK_END\n",
        }

    def _write(self, tmp_path: Path, members: dict[str, str]) -> Path:
        path = tmp_path / "sample.3mf"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, content in members.items():
                archive.writestr(name, content)
        return path

    def test_normal_cube_all_ok(self, tmp_path: Path) -> None:
        vertices, triangles = box_geometry(0, 10, 0, 10, 0, 10)
        path = self._write(tmp_path, self._members(vertices, triangles))
        payload = build_risk_payload(path)

        assert payload["schema_version"] == 1
        assert payload["plate_count"] == 1
        assert "仅供参考" in payload["note"]
        checks = {check["code"]: check for check in payload["plates"][0]["checks"]}
        assert checks["bed_contact"]["severity"] == "ok"
        assert checks["thin_wall"]["severity"] == "ok"
        assert checks["tall_narrow"]["severity"] == "ok"
        assert checks["build_volume"]["severity"] == "ok"
        # 热床温度从 G-code 头部抓到 55℃
        assert checks["bed_temperature"]["severity"] == "ok"
        assert payload["summary"]["warning"] == 0
        assert payload["summary"]["error"] == 0

    def test_tall_narrow_warns(self, tmp_path: Path) -> None:
        vertices, triangles = box_geometry(0, 10, 0, 10, 0, 100)
        path = self._write(tmp_path, self._members(vertices, triangles))
        payload = build_risk_payload(path)
        checks = {check["code"]: check for check in payload["plates"][0]["checks"]}
        assert checks["tall_narrow"]["severity"] == "warning"
        assert "10:1" in checks["tall_narrow"]["message"] or "10.0:1" in checks["tall_narrow"]["message"]

    def test_thin_wall_warns(self, tmp_path: Path) -> None:
        vertices, triangles = box_geometry(0, 20, 0, 0.2, 0, 10)
        path = self._write(tmp_path, self._members(vertices, triangles))
        payload = build_risk_payload(path)
        checks = {check["code"]: check for check in payload["plates"][0]["checks"]}
        assert checks["thin_wall"]["severity"] == "warning"
        detail = checks["thin_wall"]["detail"]
        assert detail["objects"][0]["thin_wall"]["min_gap_mm"] == pytest.approx(0.2, abs=0.01)

    def test_small_base_warns_with_brim(self, tmp_path: Path) -> None:
        vertices, triangles = pyramid_apex_down()
        path = self._write(tmp_path, self._members(vertices, triangles))
        payload = build_risk_payload(path)
        checks = {check["code"]: check for check in payload["plates"][0]["checks"]}
        assert checks["bed_contact"]["severity"] == "warning"
        assert checks["brim"]["severity"] == "info"

    def test_out_of_bounds_warns(self, tmp_path: Path) -> None:
        vertices, triangles = box_geometry(0, 10, 0, 10, 0, 10)
        path = self._write(
            tmp_path, self._members(vertices, triangles, build_transform="1 0 0 0 1 0 0 0 1 300 0 0")
        )
        payload = build_risk_payload(path)
        checks = {check["code"]: check for check in payload["plates"][0]["checks"]}
        assert checks["build_volume"]["severity"] == "warning"
        assert checks["build_volume"]["detail"]["violations"]

    def test_abs_filament_hint_and_bed_temp(self, tmp_path: Path) -> None:
        vertices, triangles = box_geometry(0, 10, 0, 10, 0, 10)
        members = self._members(vertices, triangles)
        members["Metadata/project_settings.config"] = json.dumps(
            {"filament_colour": ["#DD4421"], "filament_type": ["ABS"]}
        )
        members["Metadata/slice_info.config"] = (
            '<?xml version="1.0"?><config><plate><metadata key="index" value="1"/>'
            '<filament id="1" type="ABS" used_g="9"/></plate></config>'
        )
        members["Metadata/plate_1.gcode"] = (
            "; HEADER_BLOCK_START\n; M140 S100\n; M190 S100\n; HEADER_BLOCK_END\n"
        )
        path = self._write(tmp_path, members)
        payload = build_risk_payload(path)
        checks = {check["code"]: check for check in payload["plates"][0]["checks"]}
        assert checks["filament_abs"]["severity"] == "info"
        assert "封闭腔" in checks["filament_abs"]["message"]
        # ABS 热床 100℃ 在经验区间内 → ok
        assert checks["bed_temperature"]["severity"] == "ok"

    def test_slicer_warning_passthrough(self, tmp_path: Path) -> None:
        vertices, triangles = box_geometry(0, 10, 0, 10, 0, 10)
        members = self._members(vertices, triangles)
        members["Metadata/slice_info.config"] = (
            '<?xml version="1.0"?><config><plate><metadata key="index" value="1"/>'
            '<metadata key="prediction" value="720"/>'
            '<warning msg="bed_temperature_too_high_than_filament" level="1" error_code="1000C001"/>'
            "</plate></config>"
        )
        path = self._write(tmp_path, members)
        payload = build_risk_payload(path)
        codes = [check["code"] for check in payload["plates"][0]["checks"]]
        assert "slicer_warning_0" in codes
        check = next(c for c in payload["plates"][0]["checks"] if c["code"] == "slicer_warning_0")
        assert check["severity"] == "warning"
        assert check["detail"]["error_code"] == "1000C001"

    def test_corrupt_project_raises_parse_error(self, tmp_path: Path) -> None:
        path = tmp_path / "broken.3mf"
        path.write_bytes(b"not a zip file")
        from app.threemf import ThreeMFParseError

        with pytest.raises(ThreeMFParseError):
            build_risk_payload(path)

    def test_bake_object_vertices_applies_transform(self, tmp_path: Path) -> None:
        vertices, triangles = box_geometry(0, 10, 0, 10, 0, 10)
        path = self._write(
            tmp_path, self._members(vertices, triangles, build_transform="1 0 0 0 1 0 0 0 1 5 6 7")
        )
        project = print_risk.parse(path)
        obj = project.objects[0]
        baked = bake_object_vertices(project, obj, (1, 0, 0, 0, 1, 0, 0, 0, 1, 5, 6, 7))
        xs = [v[0] for v in baked]
        ys = [v[1] for v in baked]
        zs = [v[2] for v in baked]
        assert min(xs) == pytest.approx(5.0) and max(xs) == pytest.approx(15.0)
        assert min(ys) == pytest.approx(6.0) and max(ys) == pytest.approx(16.0)
        assert min(zs) == pytest.approx(7.0) and max(zs) == pytest.approx(17.0)


# --------------------------------------------------------------------------- API 层

def _make_engine():
    return create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )


class TestArtifactChecksEndpoint:
    def test_checks_for_source_3mf(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _prepare_dirs(monkeypatch, tmp_path)
        vertices, triangles = box_geometry(0, 10, 0, 10, 0, 10)
        members = TestBuildRiskPayload()._members(vertices, triangles)

        async def scenario(session: AsyncSession) -> dict:
            upload = make_upload(members, filename="sample.3mf")
            registered = await register_source_3mf(file=upload, db=session)
            try:
                payload = await get_artifact_checks(UUID(registered["id"]), db=session)
                return {"payload": payload}
            except HTTPException as exc:
                return {"status": exc.status_code, "detail": exc.detail}

        result = _run_with_db(scenario)
        payload = result["payload"]
        assert payload["kind"] == "source_3mf"
        assert payload["plate_count"] == 1
        assert payload["plates"][0]["plate_index"] == 1
        codes = {check["code"] for check in payload["plates"][0]["checks"]}
        assert {"bed_contact", "thin_wall", "tall_narrow", "build_volume", "bed_temperature"} <= codes

    def test_cache_hit_does_not_reparse(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _prepare_dirs(monkeypatch, tmp_path)
        vertices, triangles = box_geometry(0, 10, 0, 10, 0, 10)
        members = TestBuildRiskPayload()._members(vertices, triangles)
        plate_merger_router._RISK_CACHE.clear()

        calls = {"count": 0}
        real_parse = print_risk.parse

        def counting_parse(path):
            calls["count"] += 1
            return real_parse(path)

        monkeypatch.setattr(print_risk, "parse", counting_parse)

        async def scenario(session: AsyncSession) -> dict:
            upload = make_upload(members, filename="sample.3mf")
            registered = await register_source_3mf(file=upload, db=session)
            artifact_id = UUID(registered["id"])
            first = await get_artifact_checks(artifact_id, db=session)
            second = await get_artifact_checks(artifact_id, db=session)
            return {"first": first, "second": second}

        result = _run_with_db(scenario)
        # 登记时没有跑风险检查：两次读取只应解析一次（第二次命中缓存）
        assert calls["count"] == 1
        assert result["first"] == result["second"]

    def test_missing_artifact_404(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _prepare_dirs(monkeypatch, tmp_path)

        async def scenario(session: AsyncSession) -> dict:
            try:
                await get_artifact_checks(uuid4(), db=session)
            except HTTPException as exc:
                return {"status": exc.status_code}
            return {"status": None}

        assert _run_with_db(scenario)["status"] == 404

    def test_corrupt_file_422_not_500(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        upload_dir, output_dir = _prepare_dirs(monkeypatch, tmp_path)
        broken = upload_dir / "broken.3mf"
        broken.write_bytes(b"not a zip file")

        async def scenario(session: AsyncSession) -> dict:
            artifact = MergedArtifact(
                file_name="broken.3mf",
                file_path=str(broken),
                created_at=datetime.now(timezone.utc),
            )
            artifact.options_json = {"kind": "source_3mf"}
            session.add(artifact)
            await session.commit()
            try:
                await get_artifact_checks(artifact.id, db=session)
            except HTTPException as exc:
                return {"status": exc.status_code, "detail": exc.detail}
            return {"status": None}

        result = _with_engine(scenario)
        assert result["status"] == 422
        assert "解析失败" in result["detail"]


def _with_engine(scenario):
    """独立内存库中跑 scenario 并取回结果（本文件局部版本）。"""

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


class TestMergedArtifactChecks:
    def test_multi_plate_grouped_by_plate(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        upload_dir, output_dir = _prepare_dirs(monkeypatch, tmp_path)

        def box_object(object_id: int, x0: float) -> str:
            vertices, triangles = box_geometry(x0, x0 + 10, 0, 10, 0, 10)
            mesh_vertices = "".join(
                f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in vertices
            )
            mesh_triangles = "".join(
                f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in triangles
            )
            return (
                f'<object id="{object_id}" name="p{object_id}" type="model">'
                f"<mesh><vertices>{mesh_vertices}</vertices>"
                f"<triangles>{mesh_triangles}</triangles></mesh></object>"
            )

        # 两盘两 build item；盘 2 的对象平移到 300（越界）
        model = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<model unit="millimeter" xml:lang="en-US" '
            'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
            "<resources>"
            + box_object(1, 0)
            + box_object(2, 0)
            + "</resources>"
            '<build><item objectid="1"/><item objectid="2" transform="1 0 0 0 1 0 0 0 1 300 0 0"/></build>'
            "</model>"
        )
        gcode = (
            "; HEADER_BLOCK_START\n; model printing time: 10m 0s\n"
            "; HEADER_BLOCK_END\n;LAYER_CHANGE\n;Z:0.2\nG1 X10 Y10\n"
        )
        members = {
            "Metadata/project_settings.config": json.dumps({"filament_type": ["PLA"]}),
            "Metadata/model_settings.config": (
                '<?xml version="1.0"?><config>'
                '<plate><metadata key="plater_id" value="1"/>'
                '<metadata key="gcode_file" value="Metadata/plate_1.gcode"/></plate>'
                '<plate><metadata key="plater_id" value="2"/>'
                '<metadata key="gcode_file" value="Metadata/plate_2.gcode"/></plate></config>'
            ),
            "Metadata/slice_info.config": (
                '<?xml version="1.0"?><config>'
                '<plate><metadata key="index" value="1"/></plate>'
                '<plate><metadata key="index" value="2"/></plate></config>'
            ),
            "3D/3dmodel.model": model,
            "Metadata/plate_1.gcode": gcode,
            "Metadata/plate_2.gcode": gcode,
        }
        target = output_dir / "merged.3mf"
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, content in members.items():
                archive.writestr(name, content)

        async def scenario(session: AsyncSession) -> dict:
            artifact = MergedArtifact(
                file_name="merged.3mf",
                file_path=str(target),
                created_at=datetime.now(timezone.utc),
            )
            artifact.options_json = {"kind": "merged"}
            artifact.plate_count = 2
            session.add(artifact)
            await session.commit()
            try:
                payload = await get_artifact_checks(artifact.id, db=session)
                return {"payload": payload}
            except HTTPException as exc:
                return {"status": exc.status_code, "detail": exc.detail}

        result = _with_engine(scenario)
        payload = result["payload"]
        assert result.get("status") is None
        assert payload["kind"] == "merged"
        assert payload["plate_count"] == 2
        assert [plate["plate_index"] for plate in payload["plates"]] == [1, 2]
        plate2 = {check["code"]: check for check in payload["plates"][1]["checks"]}
        assert plate2["build_volume"]["severity"] == "warning"
        plate1 = {check["code"]: check for check in payload["plates"][0]["checks"]}
        assert plate1["build_volume"]["severity"] == "ok"
