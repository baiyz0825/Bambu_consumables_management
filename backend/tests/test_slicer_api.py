"""切片 API（T4-5b，``POST /artifacts/{id}/slice``、``GET /slicer/status``）测试。

用 fake CLI（可执行 shell 脚本，见 ``test_slicer_service.py`` 的构造方式）
+ 内存 SQLite（StaticPool）+ monkeypatch 目录驱动路由层：

- 200：切片成功返回摘要（耗时 / 克重 / 层数 / 换料次数 / 警告），
  ``register=true`` 时输出 3MF 登记为新产物（kind=source_3mf，
  ``options_json.sliced_from`` 记录来源）；
- 502：切片失败（复刻真实 CLI「退出码 0 + result.json 错误」缺陷），
  detail 含 CLI stderr 摘要；
- 503：CLI 未配置（中文提示）；
- 409：全局切片锁互斥（同时只允许 1 个切片任务）；
- ``sliceable``：产物列表 / 合盘响应附带 CLI 可用性提示（T4-5c）。

不依赖 pytest-asyncio：各测试用 ``asyncio.run`` 驱动协程。
"""

from __future__ import annotations

import asyncio
import io
import json
import zipfile
from pathlib import Path
from uuid import UUID

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from starlette.datastructures import UploadFile

from app.api.routers import plate_merger as plate_merger_router
from app.api.routers.plate_merger import (
    get_slicer_status,
    list_artifacts,
    register_source_3mf,
    slice_artifact,
)
from app.db import models  # noqa: F401  注册模型到 Base.metadata
from app.db.base import Base
from app.db.models.merged_artifact import MergedArtifact
from app.services import slicer
from tests.test_slicer_service import (  # noqa: F401  fake_sliced_3mf fixture 复用
    fake_sliced_3mf,
    sliced_3mf_bytes,
    write_script,
)


# --------------------------------------------------------------------------- DB / 目录工具

def _run_with_db(scenario):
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


def _prepare_dirs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path]:
    upload_dir = tmp_path / "uploads"
    output_dir = tmp_path / "outputs"
    upload_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(plate_merger_router, "_UPLOAD_DIR", upload_dir)
    monkeypatch.setattr(plate_merger_router, "_OUTPUT_DIR", output_dir)
    return upload_dir, output_dir


def _make_upload(members: dict[str, str], filename: str = "sample.3mf") -> UploadFile:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return UploadFile(io.BytesIO(buffer.getvalue()), filename=filename)


def _sliced_members() -> dict[str, str]:
    """一份最小合法的已切片单盘 3MF 成员表（登记用）。"""
    settings = json.dumps({"filament_colour": ["#F6DA5A"], "filament_type": ["PLA"]})
    slice_info = (
        '<?xml version="1.0" encoding="UTF-8"?><config>'
        '<plate><metadata key="index" value="1"/>'
        '<metadata key="prediction" value="720"/>'
        '<metadata key="weight" value="12.5"/>'
        '<filament id="1" tray_info_idx="GFL99" type="PLA" color="#F6DA5A" '
        'used_m="3.03" used_g="9.03"/></plate></config>'
    )
    model = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<model unit="millimeter" xml:lang="en-US" '
        'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
        '<resources><object id="1" name="demo" type="model">'
        '<mesh><vertices>'
        '<vertex x="0" y="0" z="0"/><vertex x="10" y="0" z="0"/><vertex x="0" y="10" z="0"/>'
        '</vertices><triangles><triangle v1="0" v2="1" v3="2"/></triangles></mesh>'
        "</object></resources><build><item objectid=\"1\"/></build></model>"
    )
    gcode = (
        "; HEADER_BLOCK_START\n; total layer number: 3\n; HEADER_BLOCK_END\n"
        ";LAYER_CHANGE\n;Z:0.2\nG1 X10\n"
        ";LAYER_CHANGE\n;Z:0.4\nG1 X20\n"
        ";LAYER_CHANGE\n;Z:0.6\nG1 X30\n"
    )
    return {
        "3D/3dmodel.model": model,
        "Metadata/model_settings.config": (
            '<?xml version="1.0"?><config>'
            '<plate><metadata key="plater_id" value="1"/>'
            '<metadata key="gcode_file" value="Metadata/plate_1.gcode"/></plate></config>'
        ),
        "Metadata/project_settings.config": settings,
        "Metadata/slice_info.config": slice_info,
        "Metadata/plate_1.gcode": gcode,
    }


async def _register_sample(session: AsyncSession) -> dict:
    return await register_source_3mf(
        file=_make_upload(_sliced_members(), filename="sample.3mf"), db=session
    )


# --------------------------------------------------------------------------- 测试

class TestSliceEndpoint:
    def test_slice_success_and_register(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake_sliced_3mf: Path
    ) -> None:
        upload_dir, output_dir = _prepare_dirs(monkeypatch, tmp_path)
        write_script(
            tmp_path / "fake-cli.sh",
            '#!/bin/sh\ncp "' + str(fake_sliced_3mf) + '" "$4"\n'
            'printf \'{"return_code": 0}\' > result.json\necho ok\n',
        )
        monkeypatch.setenv(slicer.CLI_ENV, str(tmp_path / "fake-cli.sh"))

        async def scenario(session: AsyncSession) -> dict:
            registered = await _register_sample(session)
            result = await slice_artifact(
                UUID(registered["id"]),
                plate=1,
                register=True,
                timeout_s=None,
                db=session,
            )
            rows = await session.execute(
                MergedArtifact.__table__.select().where(
                    MergedArtifact.file_name == result["output"]
                )
            )
            return {"result": result, "registered_row": rows.mappings().one_or_none()}

        context = _run_with_db(scenario)
        result = context["result"]

        assert result["registered"] is True
        assert result["plate"] == 1
        assert result["elapsed_s"] >= 0
        assert result["slicer_version"] == "BambuStudio-02.08.02.61"
        assert result["output"].endswith(".gcode.3mf")
        assert (output_dir / result["output"]).is_file()

        summary = result["plate_summary"]
        assert summary["weight_g"] == pytest.approx(48.92)
        assert summary["layer_count"] == 3
        assert summary["filament_changes"] == 2
        assert summary["warnings"]

        registered_artifact = result["registered_artifact"]
        assert registered_artifact["kind"] == "source_3mf"
        assert registered_artifact["layer_count"] == 3

        row = context["registered_row"]
        assert row is not None
        assert row["options_json"]["kind"] == "source_3mf"
        assert row["options_json"]["sliced_from"] == result["artifact_id"]

        # 上传目录只有最初登记的文件；切片产物在输出目录
        assert (upload_dir / result["file_name"]).is_file()

    def test_slice_failure_maps_502(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _prepare_dirs(monkeypatch, tmp_path)
        # 复刻真实 CLI 缺陷：exit 0 + result.json return_code=-6
        write_script(
            tmp_path / "fake-cli-fail.sh",
            '#!/bin/sh\n'
            'printf \'{"return_code": -6, "error_string": "bad model"}\' > result.json\n'
            'echo "model parse failed" >&2\nexit 0\n',
        )
        monkeypatch.setenv(slicer.CLI_ENV, str(tmp_path / "fake-cli-fail.sh"))

        async def scenario(session: AsyncSession) -> dict:
            registered = await _register_sample(session)
            try:
                await slice_artifact(
                    UUID(registered["id"]), plate=1, register=False, timeout_s=None, db=session
                )
            except HTTPException as exc:
                return {"status": exc.status_code, "detail": exc.detail}
            return {"status": None}

        result = _run_with_db(scenario)
        assert result["status"] == 502
        assert "return_code=-6" in result["detail"]
        assert "model parse failed" in result["detail"]

    def test_slice_cli_not_found_maps_503(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _prepare_dirs(monkeypatch, tmp_path)
        monkeypatch.delenv(slicer.CLI_ENV, raising=False)
        monkeypatch.setattr(slicer, "_DEFAULT_CLI_CANDIDATES", ())
        monkeypatch.setenv("PATH", str(tmp_path))

        async def scenario(session: AsyncSession) -> dict:
            registered = await _register_sample(session)
            try:
                await slice_artifact(
                    UUID(registered["id"]), plate=1, register=False, timeout_s=None, db=session
                )
            except HTTPException as exc:
                return {"status": exc.status_code, "detail": exc.detail}
            return {"status": None}

        result = _run_with_db(scenario)
        assert result["status"] == 503
        assert slicer.CLI_NOT_FOUND_MESSAGE in result["detail"]

    def test_slice_lock_mutual_exclusion(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _prepare_dirs(monkeypatch, tmp_path)
        monkeypatch.setenv(slicer.CLI_ENV, str(tmp_path / "unused-cli.sh"))

        async def scenario(session: AsyncSession) -> dict:
            registered = await _register_sample(session)
            artifact_id = UUID(registered["id"])
            # 外部已持锁 → 新请求 409
            assert slicer.SLICER_LOCK.acquire(blocking=False) is True
            try:
                await slice_artifact(
                    artifact_id, plate=1, register=False, timeout_s=None, db=session
                )
            except HTTPException as exc:
                error = {"status": exc.status_code, "detail": exc.detail}
            else:
                error = {"status": None}
            finally:
                slicer.SLICER_LOCK.release()
            # 锁释放后可正常调用（fake CLI 不存在 → 502/503 之外的失败也算放行成功）
            try:
                await slice_artifact(
                    artifact_id, plate=1, register=False, timeout_s=None, db=session
                )
            except HTTPException as exc:
                second = {"status": exc.status_code}
            else:
                second = {"status": 200}
            return {"error": error, "second": second}

        result = _run_with_db(scenario)
        assert result["error"]["status"] == 409
        assert "切片任务" in result["error"]["detail"]
        # 锁释放后不再 409（fake CLI 未配置 → 503）
        assert result["second"]["status"] == 503

    def test_slice_artifact_not_found(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _prepare_dirs(monkeypatch, tmp_path)
        monkeypatch.setenv(slicer.CLI_ENV, str(tmp_path / "unused-cli.sh"))

        async def scenario(session: AsyncSession) -> dict:
            try:
                await slice_artifact(
                    UUID("00000000-0000-0000-0000-000000000001"),
                    plate=1,
                    register=False,
                    timeout_s=None,
                    db=session,
                )
            except HTTPException as exc:
                return {"status": exc.status_code}
            return {"status": None}

        assert _run_with_db(scenario)["status"] == 404


class TestSlicerStatus:
    def test_status_available(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        write_script(
            tmp_path / "status-cli.sh",
            '#!/bin/sh\necho "BambuStudio-02.08.02.61:"\n',
        )
        monkeypatch.setenv(slicer.CLI_ENV, str(tmp_path / "status-cli.sh"))
        payload = get_slicer_status()
        assert payload["available"] is True
        assert payload["version"] == "02.08.02.61"
        assert payload["path"].endswith("status-cli.sh")

    def test_status_unavailable(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.delenv(slicer.CLI_ENV, raising=False)
        monkeypatch.setattr(slicer, "_DEFAULT_CLI_CANDIDATES", ())
        monkeypatch.setenv("PATH", str(tmp_path))
        payload = get_slicer_status()
        assert payload["available"] is False
        assert slicer.CLI_NOT_FOUND_MESSAGE in payload["message"]


class TestSliceableHints:
    def test_artifact_list_carries_sliceable(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _prepare_dirs(monkeypatch, tmp_path)
        monkeypatch.delenv(slicer.CLI_ENV, raising=False)
        monkeypatch.setattr(slicer, "_DEFAULT_CLI_CANDIDATES", ())
        monkeypatch.setenv("PATH", str(tmp_path))

        async def scenario(session: AsyncSession) -> dict:
            await _register_sample(session)
            rows = await list_artifacts(limit=10, printer_id=None, kind=None, db=session)
            return {"sliceable": rows[0]["sliceable"]}

        # CLI 找不到 → sliceable=False；找到 → True
        assert _run_with_db(scenario)["sliceable"] is False

        write_script(
            tmp_path / "ok-cli.sh",
            '#!/bin/sh\necho "BambuStudio-02.08.02.61:"\n',
        )
        monkeypatch.setenv(slicer.CLI_ENV, str(tmp_path / "ok-cli.sh"))
        assert _run_with_db(scenario)["sliceable"] is True
