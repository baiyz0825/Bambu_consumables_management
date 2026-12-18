"""Bambu Studio CLI 切片服务（T4-5a，``app/services/slicer.py``）的测试。

真实 CLI 在 CI / 测试环境不可用（本机 macOS CLI 也有上游切片缺陷，
见 ``slicer.py`` 模块注释），全部用「可执行 shell 脚本 fake CLI」驱动：

- 成功：复制测试内合成的合法 3MF 到 ``--export-3mf`` 的目标路径，并按
  真实 CLI 的行为在 CWD 写 ``result.json``（``return_code: 0``）；
- 失败：复刻本机实测的真实 CLI 缺陷 —— **进程退出码 0**，错误只写在
  ``result.json``（``return_code: -6``）+ stderr；
- 超时：``sleep`` 超过 ``timeout_s``，验证进程被强杀、抛 ``timeout``；
- 输出缺失：退出码 0 但不产出文件 → ``output_missing``；
- CLI 定位：env 显式 / 显式路径不存在 / 全部找不到（中文报错）。

``summarize_project`` 是纯函数，直接以 ``app.threemf.parse`` 的真实
解析结果驱动（合成 3MF fixture 参照 ``test_source_3mf_artifacts.py``）。
"""

from __future__ import annotations

import io
import json
import os
import stat
import zipfile
from pathlib import Path

import pytest

from app.services import slicer
from app.threemf import parse as parse_3mf_project


# --------------------------------------------------------------------------- 3MF fixture

def minimal_model() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<model unit="millimeter" xml:lang="en-US" '
        'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
        'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021">'
        '<metadata name="Application">BambuStudio-02.08.02.61</metadata>'
        '<resources><object id="1" name="demo" type="model">'
        '<mesh><vertices>'
        '<vertex x="0" y="0" z="0"/><vertex x="10" y="0" z="0"/><vertex x="0" y="10" z="0"/>'
        '</vertices><triangles><triangle v1="0" v2="1" v3="2"/></triangles></mesh>'
        "</object></resources>"
        '<build><item objectid="1"/></build></model>'
    )


def sliced_gcode(layer_count: int = 3) -> str:
    """带 1 次 ``T1`` 换槽 + 1 次 ``;COLOR_CHANGE`` 的切片 G-code。"""
    lines = [
        "; HEADER_BLOCK_START",
        "; model printing time: 10m 0s; total estimated time: 12m 0s",
        "; total layer number: 3",
        "; HEADER_BLOCK_END",
        ";LAYER_CHANGE\n;Z:0.2\nG1 X10 Y10\nT1",
        ";LAYER_CHANGE\n;Z:0.4\nG1 X20 Y20\n; COLOR_CHANGE,1,#FF0000",
        ";LAYER_CHANGE\n;Z:0.6\nG1 X30 Y30",
    ]
    return "\n".join(lines) + "\n"


def sliced_3mf_bytes() -> bytes:
    """一份结构完整的单盘切片 3MF（fake CLI 的「成功输出」）。"""
    settings = json.dumps({"filament_colour": ["#F6DA5A"], "filament_type": ["PLA"]})
    slice_info = (
        '<?xml version="1.0" encoding="UTF-8"?><config>'
        '<plate><metadata key="index" value="1"/>'
        '<metadata key="prediction" value="7391"/>'
        '<metadata key="weight" value="48.92"/>'
        '<metadata key="printer_model_id" value="N2S"/>'
        '<filament id="1" tray_info_idx="P25570cf" type="PETG" color="#F6DA5A" '
        'used_m="16.02" used_g="48.92"/>'
        '<warning msg="bed_temperature_too_high_than_filament" level="1" error_code="1000C001"/>'
        "</plate></config>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in {
            "3D/3dmodel.model": minimal_model(),
            "Metadata/model_settings.config": (
                '<?xml version="1.0"?><config>'
                '<plate><metadata key="plater_id" value="1"/>'
                '<metadata key="gcode_file" value="Metadata/plate_1.gcode"/></plate></config>'
            ),
            "Metadata/project_settings.config": settings,
            "Metadata/slice_info.config": slice_info,
            "Metadata/plate_1.gcode": sliced_gcode(),
        }.items():
            archive.writestr(name, content)
    return buffer.getvalue()


# --------------------------------------------------------------------------- fake CLI

def write_script(path: Path, body: str) -> Path:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


@pytest.fixture
def fake_sliced_3mf(tmp_path: Path) -> Path:
    """合成的一份合法切片 3MF（fake CLI 成功时复制它作为输出）。"""
    path = tmp_path / "fixture-sliced.gcode.3mf"
    path.write_bytes(sliced_3mf_bytes())
    return path


@pytest.fixture
def success_cli(tmp_path: Path, fake_sliced_3mf: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """成功 fake CLI：复制 fixture 3MF 到 OUT，CWD 写 result.json。"""
    script = write_script(
        tmp_path / "fake-cli-success.sh",
        '#!/bin/sh\n# $4=OUT（--slice N --export-3mf OUT IN 的命令形态）\n'
        f'cp "{fake_sliced_3mf}" "$4"\n'
        'printf \'{"return_code": 0}\' > result.json\n'
        'echo "slicing finished"\n',
    )
    monkeypatch.setenv(slicer.CLI_ENV, str(script))
    return script


# --------------------------------------------------------------------------- CLI 定位

class TestFindCli:
    def test_env_explicit_path(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        script = write_script(tmp_path / "cli.sh", "#!/bin/sh\n")
        monkeypatch.setenv(slicer.CLI_ENV, str(script))
        assert slicer.find_cli() == script

    def test_env_missing_path_reports_chinese(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(slicer.CLI_ENV, str(tmp_path / "nope"))
        with pytest.raises(slicer.SlicerError) as exc_info:
            slicer.find_cli()
        assert exc_info.value.reason == "cli_not_found"
        assert "BAMBU_STUDIO_CLI" in exc_info.value.message

    def test_default_candidate_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_app = tmp_path / "BambuStudio.app" / "Contents" / "MacOS" / "BambuStudio"
        fake_app.parent.mkdir(parents=True)
        write_script(fake_app, "#!/bin/sh\n")
        monkeypatch.delenv(slicer.CLI_ENV, raising=False)
        monkeypatch.setattr(
            slicer, "_DEFAULT_CLI_CANDIDATES", (str(fake_app),)
        )
        assert slicer.find_cli() == fake_app

    def test_not_found_anywhere_chinese_message(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(slicer.CLI_ENV, raising=False)
        monkeypatch.setattr(slicer, "_DEFAULT_CLI_CANDIDATES", ())
        monkeypatch.setenv("PATH", str(tmp_path))  # which() 也落空
        with pytest.raises(slicer.SlicerError) as exc_info:
            slicer.find_cli()
        assert exc_info.value.reason == "cli_not_found"
        assert slicer.CLI_NOT_FOUND_MESSAGE in exc_info.value.message


class TestCliVersion:
    def test_version_from_help_output(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        script = write_script(
            tmp_path / "versioned.sh",
            '#!/bin/sh\necho "BambuStudio-02.08.02.61:"\necho "Usage: bambu-studio"\n',
        )
        assert slicer.cli_version(script) == "02.08.02.61"

    def test_version_failure_returns_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        script = write_script(tmp_path / "broken.sh", '#!/bin/sh\nexit 1\n')
        assert slicer.cli_version(script) is None


# --------------------------------------------------------------------------- summarize_project

class TestSummarizeProject:
    def test_summary_fields(self, fake_sliced_3mf: Path) -> None:
        project = parse_3mf_project(fake_sliced_3mf)
        summary = slicer.summarize_project(project, plate_index=1)

        assert summary["slicer_version"] == "BambuStudio-02.08.02.61"
        plate = summary["plate"]
        assert plate["index"] == 1
        assert plate["prediction_s"] == pytest.approx(7391.0)
        # G-code 头部「total estimated time」优先于 slice_info.prediction
        assert plate["total_time_s"] == pytest.approx(720.0)
        assert plate["weight_g"] == pytest.approx(48.92)
        assert plate["layer_count"] == 3  # G-code 头部 total layer number
        assert plate["printer_model"] == "N2S"
        assert plate["filaments"] == [
            {
                "slot": 1,
                "type": "PETG",
                "color": "#F6DA5A",
                "used_m": pytest.approx(16.02),
                "used_g": pytest.approx(48.92),
            }
        ]
        assert plate["warnings"] == [
            {
                "msg": "bed_temperature_too_high_than_filament",
                "level": "1",
                "error_code": "1000C001",
            }
        ]

    def test_missing_plate_returns_none(self, fake_sliced_3mf: Path) -> None:
        project = parse_3mf_project(fake_sliced_3mf)
        summary = slicer.summarize_project(project, plate_index=99)
        # 期望盘不存在 → 回退到有 slice_info 的盘，不臆造
        assert summary["plate"]["index"] == 1


# --------------------------------------------------------------------------- slice_file

class TestSliceFile:
    def test_success_flow(
        self,
        success_cli: Path,
        tmp_path: Path,
        out_dir: Path,
    ) -> None:
        source = tmp_path / "input.3mf"
        source.write_bytes(sliced_3mf_bytes())

        result = slicer.slice_file(source, plate_index=1, out_dir=out_dir)

        # 输出落盘 + 工作目录清理
        assert Path(result["output_path"]).is_file()
        assert Path(result["output_path"]).parent == out_dir
        assert result["plate_index"] == 1
        assert result["elapsed_s"] >= 0
        assert result["slicer_version"] == "BambuStudio-02.08.02.61"

        plate = result["plate"]
        assert plate["weight_g"] == pytest.approx(48.92)
        assert plate["layer_count"] == 3
        # T1 换槽 + COLOR_CHANGE → 2 次换料
        assert plate["filament_changes"] == 2
        assert plate["warnings"], "切片警告应透传"
        # fake CLI 的 stdout 被捕获
        assert "slicing finished" in (result["stdout"] or "")

        # 临时工作目录已清理（残留只允许输出目录里的产物）
        leftovers = [p for p in Path(tempfile_root()).glob("bambu-slice-*")]
        assert leftovers == []

    def test_cli_reports_error_in_result_json(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """复刻真实 CLI 缺陷：退出码 0，错误在 result.json（return_code=-6）。"""
        script = write_script(
            tmp_path / "fake-cli-fail.sh",
            '#!/bin/sh\n'
            'printf \'{"return_code": -6, "error_string": '
            '"The input model file to the slicer can not be parsed."}\' > result.json\n'
            'echo "run found error, exit"\n'
            'echo "The supplied file couldn\'t be read because it\'s empty" >&2\n'
            'exit 0\n',
        )
        monkeypatch.setenv(slicer.CLI_ENV, str(script))
        source = tmp_path / "input.3mf"
        source.write_bytes(b"whatever")

        with pytest.raises(slicer.SlicerError) as exc_info:
            slicer.slice_file(source, 1, out_dir=tmp_path)
        assert exc_info.value.reason == "failed"
        assert "return_code=-6" in exc_info.value.message
        assert "can not be parsed" in exc_info.value.message

    def test_timeout_kills_process(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        script = write_script(tmp_path / "fake-cli-slow.sh", "#!/bin/sh\nsleep 30\n")
        monkeypatch.setenv(slicer.CLI_ENV, str(script))
        source = tmp_path / "input.3mf"
        source.write_bytes(b"whatever")

        with pytest.raises(slicer.SlicerError) as exc_info:
            slicer.slice_file(source, 1, out_dir=tmp_path, timeout_s=1)
        assert exc_info.value.reason == "timeout"
        assert "超时" in exc_info.value.message

    def test_output_missing_after_success_exit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        script = write_script(
            tmp_path / "fake-cli-noout.sh",
            '#!/bin/sh\nprintf \'{"return_code": 0}\' > result.json\nexit 0\n',
        )
        monkeypatch.setenv(slicer.CLI_ENV, str(script))
        source = tmp_path / "input.3mf"
        source.write_bytes(b"whatever")

        with pytest.raises(slicer.SlicerError) as exc_info:
            slicer.slice_file(source, 1, out_dir=tmp_path)
        assert exc_info.value.reason == "output_missing"

    def test_input_missing(self, success_cli: Path, tmp_path: Path) -> None:
        with pytest.raises(slicer.SlicerError) as exc_info:
            slicer.slice_file(tmp_path / "ghost.3mf", 1, out_dir=tmp_path)
        assert exc_info.value.reason == "input_missing"


def tempfile_root() -> str:
    import tempfile

    return tempfile.gettempdir()


@pytest.fixture
def out_dir(tmp_path: Path) -> Path:
    path = tmp_path / "slice-outputs"
    path.mkdir()
    return path


def test_lock_is_cross_process_guard() -> None:
    """全局切片锁是跨进程锁，且支持 API 层 non-blocking 获取 / 释放。"""
    from app.core.file_lock import CrossProcessLock

    assert isinstance(slicer.SLICER_LOCK, CrossProcessLock)
    assert slicer.SLICER_LOCK.acquire(blocking=False) is True
    try:
        assert slicer.SLICER_LOCK.acquire(blocking=False) is False
    finally:
        slicer.SLICER_LOCK.release()
    assert slicer.SLICER_LOCK.held is False
