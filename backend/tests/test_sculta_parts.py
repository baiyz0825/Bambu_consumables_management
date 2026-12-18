"""T7-3 Sculta 参数化可打印件生成：服务、CLI 边界与 API 测试。

全部使用可执行 shell 脚本 fake CLI 驱动，不依赖本机 Node/Sculta；真实模板
在 ``tools/sculta/check-parametric-parts.mjs`` 中用 Sculta 0.4.7 对每个件的
默认/最小/最大参数做几何校验，供 CI 的 sculta job 执行。
"""

from __future__ import annotations

import asyncio
import stat
import struct
import threading
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.api.routers.sculta_parts import (
    GenerateScultaPartIn,
    generate_sculta_part,
    list_sculta_parts,
)
from app.services import sculta_parts
from app.services.sculta_parts import ScultaPartError


# --------------------------------------------------------------------------- fixtures

def _minimal_stl(*, triangles: int = 1, header: bytes = b"sculta", z: float = 0.0) -> bytes:
    hdr = (header + b"\0" * 80)[:80]
    body = bytearray()
    for _ in range(triangles):
        values = [
            0.0, 0.0, 1.0,
            0.0, 0.0, z,
            1.0, 0.0, z,
            0.0, 1.0, z,
        ]
        body += struct.pack("<12fH", *values, 0)
    return bytes(hdr + struct.pack("<I", triangles) + body)


def _write_script(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _success_cli(
    tmp_path: Path,
    *,
    fixture: bytes | None = None,
    capture_script: Path | None = None,
    capture_args: Path | None = None,
) -> Path:
    fixture_path = tmp_path / "fixture.stl"
    fixture_path.write_bytes(fixture if fixture is not None else _minimal_stl())
    script_capture = capture_script or tmp_path / "captured.pipe"
    args_capture = capture_args or tmp_path / "captured.args"
    return _write_script(
        tmp_path / "fake-sculta.sh",
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" > "{args_capture}"\n'
        f'cat > "{script_capture}"\n'
        'out=""\n'
        'while [ $# -gt 0 ]; do\n'
        '  if [ "$1" = "--out" ]; then out="$2"; shift 2; else shift; fi\n'
        "done\n"
        f'cp "{fixture_path}" "$out"\n',
    )


def _fail_cli(tmp_path: Path) -> Path:
    return _write_script(
        tmp_path / "fake-sculta-fail.sh",
        '#!/bin/sh\ncat > /dev/null\necho "simulated geometry error" >&2\nexit 3\n',
    )


def _noop_cli(tmp_path: Path, *, sleep: float = 0) -> Path:
    body = "#!/bin/sh\ncat > /dev/null\n"
    if sleep:
        body += f"sleep {sleep}\n"
    else:
        body += "exit 0\n"
    return _write_script(tmp_path / f"fake-sculta-noop-{int(sleep * 1000)}.sh", body)


# --------------------------------------------------------------------------- catalog & params

class TestCatalogAndValidation:
    def test_catalog_exposes_schema_without_templates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            sculta_parts,
            "find_cli",
            lambda: (_ for _ in ()).throw(
                ScultaPartError("cli_not_found", sculta_parts.CLI_NOT_FOUND_MESSAGE)
            ),
        )
        payload = sculta_parts.catalog_payload()

        assert payload["available"] is False
        assert payload["version"] is None
        assert "Sculta" in payload["message"]
        assert payload["runtime"]["mode"] == "external-cli"
        assert payload["runtime"]["cli_env"] == "SCULTA_CLI"
        assert payload["boundaries"]
        part_ids = [part["id"] for part in payload["parts"]]
        assert part_ids == [
            "temp-tower",
            "flow-test",
            "pa-tower",
            "vfa-block",
            "first-layer",
            "spool-holder",
            "nozzle-dock",
        ]
        for part in payload["parts"]:
            assert "template" not in part
            assert part["params"]
            for param in part["params"]:
                assert {"key", "label", "type", "default", "min", "max", "step"} <= set(param)
                assert param["min"] <= param["default"] <= param["max"]

    def test_catalog_reports_available_version(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        cli = _write_script(tmp_path / "sculta.sh", "#!/bin/sh\n")
        monkeypatch.setattr(sculta_parts, "find_cli", lambda: cli)
        monkeypatch.setattr(sculta_parts, "cli_version", lambda path: "0.4.7")
        payload = sculta_parts.catalog_payload()
        assert payload["available"] is True
        assert payload["version"] == "0.4.7"
        assert "0.4.7" in payload["message"]

    def test_all_part_templates_render_defaults_and_extremes(self) -> None:
        for part in sculta_parts._load_catalog()["parts"]:
            defaults = {p["key"]: p["default"] for p in part["params"]}
            minimums = {p["key"]: p["min"] for p in part["params"]}
            maximums = {p["key"]: p["max"] for p in part["params"]}
            for values in (defaults, minimums, maximums):
                script, normalized, resolved = sculta_parts.render_script(part["id"], values)
                assert resolved["id"] == part["id"]
                assert "{{" not in script and "}}" not in script
                assert set(normalized) == {p["key"] for p in part["params"]}

    def test_parameter_override_is_formatted_and_normalized(self) -> None:
        script, normalized, _ = sculta_parts.render_script(
            "temp-tower",
            {"segments": 3, "segment_height": 5.5, "width": 10.25},
        )
        assert normalized == {"segments": 3, "segment_height": 5.5, "width": 10.25}
        assert "segments = 3" in script
        assert "segment_height = 5.5" in script
        assert "width = 10.25" in script

    @pytest.mark.parametrize(
        ("raw", "fragment"),
        [
            ({"unknown": 1}, "未知参数"),
            ({"segments": "8"}, "必须是数值"),
            ({"segments": True}, "必须是数值"),
            ({"segments": 8.5}, "必须是整数"),
            ({"segments": 2}, "超出范围"),
            ({"segments": 13}, "超出范围"),
            ({"segments": float("nan")}, "有限数值"),
            ({"segments": float("inf")}, "有限数值"),
        ],
    )
    def test_invalid_parameter_rejected(
        self, raw: dict, fragment: str
    ) -> None:
        with pytest.raises(ScultaPartError) as exc_info:
            sculta_parts.render_script("temp-tower", raw)
        assert exc_info.value.reason == "invalid_params"
        assert fragment in exc_info.value.message

    def test_unknown_part_and_too_many_params(self) -> None:
        with pytest.raises(ScultaPartError) as exc_info:
            sculta_parts.render_script("not-a-part", {})
        assert exc_info.value.reason == "part_not_found"

        part = next(p for p in sculta_parts._load_catalog()["parts"] if p["id"] == "temp-tower")
        too_many = {f"k{i}": i for i in range(sculta_parts.MAX_PARAMS + 1)}
        with pytest.raises(ScultaPartError) as exc_info:
            sculta_parts._validate_part_params(part, too_many)
        assert exc_info.value.reason == "invalid_params"
        assert "上限" in exc_info.value.message


# --------------------------------------------------------------------------- STL validation

class TestValidateStl:
    def test_valid_stl_metadata(self) -> None:
        data = _minimal_stl(triangles=2, z=0.0)
        info = sculta_parts.validate_stl_bytes(data)
        assert info["triangles"] == 2
        assert info["size"] == len(data)
        assert info["bbox_min"] == [0.0, 0.0, 0.0]
        assert info["bbox_max"] == [1.0, 1.0, 0.0]

    @pytest.mark.parametrize(
        ("data", "fragment"),
        [
            (b"short", "不足 84 字节"),
            (_minimal_stl(header=b"not-sc"), "不是 Sculta"),
            (_minimal_stl(triangles=0), "没有三角面"),
            (_minimal_stl(triangles=1)[:-1], "长度与三角数不一致"),
            (_minimal_stl(triangles=1, z=-0.5), "低于床面"),
        ],
    )
    def test_invalid_stl_rejected(self, data: bytes, fragment: str) -> None:
        with pytest.raises(ScultaPartError) as exc_info:
            sculta_parts.validate_stl_bytes(data)
        assert exc_info.value.reason == "output_invalid"
        assert fragment in exc_info.value.message

    def test_non_finite_float_rejected(self) -> None:
        raw = bytearray(_minimal_stl())
        struct.pack_into("<f", raw, 84 + 4 * 5, float("nan"))
        with pytest.raises(ScultaPartError) as exc_info:
            sculta_parts.validate_stl_bytes(bytes(raw))
        assert exc_info.value.reason == "output_invalid"
        assert "非有限" in exc_info.value.message

    def test_size_limit_and_small_negative_tolerance(self) -> None:
        data = _minimal_stl(z=-0.005)
        assert sculta_parts.validate_stl_bytes(data)["triangles"] == 1
        with pytest.raises(ScultaPartError) as exc_info:
            sculta_parts.validate_stl_bytes(_minimal_stl(triangles=5), max_bytes=100)
        assert exc_info.value.reason == "output_invalid"
        assert "大小上限" in exc_info.value.message


# --------------------------------------------------------------------------- CLI discovery

class TestCliDiscovery:
    def test_explicit_env_path(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        cli = _write_script(tmp_path / "sculta.sh", "#!/bin/sh\n")
        monkeypatch.setenv(sculta_parts.CLI_ENV, str(cli))
        assert sculta_parts.find_cli() == cli

    def test_explicit_missing_path(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setenv(sculta_parts.CLI_ENV, str(tmp_path / "missing"))
        with pytest.raises(ScultaPartError) as exc_info:
            sculta_parts.find_cli()
        assert exc_info.value.reason == "cli_not_found"
        assert "SCULTA_CLI" in exc_info.value.message

    def test_repo_default_path(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        cli = _write_script(tmp_path / "repo-sculta", "#!/bin/sh\n")
        monkeypatch.delenv(sculta_parts.CLI_ENV, raising=False)
        monkeypatch.setattr(sculta_parts, "_DEFAULT_CLI", cli)
        assert sculta_parts.find_cli() == cli

    def test_path_fallback_and_not_found(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        cli = _write_script(tmp_path / "path-sculta", "#!/bin/sh\n")
        monkeypatch.delenv(sculta_parts.CLI_ENV, raising=False)
        monkeypatch.setattr(sculta_parts, "_DEFAULT_CLI", tmp_path / "none")
        monkeypatch.setattr(sculta_parts.shutil, "which", lambda name: str(cli))
        assert sculta_parts.find_cli() == cli

        monkeypatch.setattr(sculta_parts.shutil, "which", lambda name: None)
        with pytest.raises(ScultaPartError) as exc_info:
            sculta_parts.find_cli()
        assert exc_info.value.reason == "cli_not_found"
        assert "容器默认仅提供静态 STL" in exc_info.value.message

    def test_cli_version_parse_and_failure(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        ok = _write_script(tmp_path / "ok.sh", '#!/bin/sh\necho "sculta 0.4.7 (WASM)"\n')
        assert sculta_parts.cli_version(ok) == "0.4.7"
        bad = _write_script(tmp_path / "bad.sh", "#!/bin/sh\nexit 2\n")
        assert sculta_parts.cli_version(bad) is None


# --------------------------------------------------------------------------- generation

class TestGeneratePart:
    def test_success_passes_validated_script_and_cleans_temp(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        fixture = _minimal_stl(triangles=3)
        cli = _success_cli(tmp_path, fixture=fixture)
        monkeypatch.setenv(sculta_parts.CLI_ENV, str(cli))

        result = sculta_parts.generate_part(
            "spool-holder", {"spool_hole": 65, "arm_length": 90}
        )

        assert result["data"] == fixture
        assert result["filename"] == "spool-holder-custom.stl"
        assert result["part_id"] == "spool-holder"
        assert result["triangles"] == 3
        assert result["size"] == len(fixture)
        assert result["params"]["spool_hole"] == 65
        assert result["params"]["arm_length"] == 90
        assert result["params"]["base_width"] == 90  # 默认值补齐

        captured = (tmp_path / "captured.pipe").read_text(encoding="utf-8")
        assert 'spool_hole = 65' in captured
        assert 'arm_length = 90' in captured
        args = (tmp_path / "captured.args").read_text(encoding="utf-8").splitlines()
        assert args[:5] == ["eval", "--strict", "--scene", "--out", args[4]]
        assert args[-1] == "-"
        out_path = Path(args[4])
        assert out_path.name == "spool-holder.stl"
        assert not out_path.exists()
        assert not out_path.parent.exists()

    def test_defaults_are_used_for_omitted_params(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        cli = _success_cli(tmp_path)
        monkeypatch.setenv(sculta_parts.CLI_ENV, str(cli))
        sculta_parts.generate_part("temp-tower")
        captured = (tmp_path / "captured.pipe").read_text(encoding="utf-8")
        assert "segments = 8" in captured
        assert "segment_height = 10" in captured
        assert "width = 12" in captured

    def test_cli_failure_is_reported(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv(sculta_parts.CLI_ENV, str(_fail_cli(tmp_path)))
        with pytest.raises(ScultaPartError) as exc_info:
            sculta_parts.generate_part("flow-test")
        assert exc_info.value.reason == "failed"
        assert "退出码 3" in exc_info.value.message
        assert "simulated geometry error" in exc_info.value.message

    def test_timeout_kills_cli_and_maps_timeout(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv(sculta_parts.CLI_ENV, str(_noop_cli(tmp_path, sleep=5)))
        with pytest.raises(ScultaPartError) as exc_info:
            sculta_parts.generate_part("first-layer", timeout_s=0.2)
        assert exc_info.value.reason == "timeout"
        assert "超时" in exc_info.value.message

    def test_missing_output_and_invalid_stl(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv(sculta_parts.CLI_ENV, str(_noop_cli(tmp_path)))
        with pytest.raises(ScultaPartError) as exc_info:
            sculta_parts.generate_part("vfa-block")
        assert exc_info.value.reason == "output_missing"

        invalid_dir = tmp_path / "invalid"
        invalid_dir.mkdir()
        invalid = _success_cli(invalid_dir, fixture=b"not-an-stl")
        monkeypatch.setenv(sculta_parts.CLI_ENV, str(invalid))
        with pytest.raises(ScultaPartError) as exc_info:
            sculta_parts.generate_part("vfa-block")
        assert exc_info.value.reason == "output_invalid"

    def test_concurrency_slot_and_release_on_error(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(
            sculta_parts, "_GENERATE_SLOTS", threading.BoundedSemaphore(1)
        )
        assert sculta_parts._GENERATE_SLOTS.acquire(blocking=False)
        try:
            with pytest.raises(ScultaPartError) as exc_info:
                sculta_parts.generate_part("pa-tower")
            assert exc_info.value.reason == "busy"
        finally:
            sculta_parts._GENERATE_SLOTS.release()

        monkeypatch.setenv(sculta_parts.CLI_ENV, str(_fail_cli(tmp_path)))
        with pytest.raises(ScultaPartError):
            sculta_parts.generate_part("pa-tower")
        # 失败路径也必须释放并发槽
        monkeypatch.setenv(sculta_parts.CLI_ENV, str(_success_cli(tmp_path)))
        assert sculta_parts.generate_part("pa-tower")["triangles"] == 1

    def test_cli_missing_before_generation(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv(sculta_parts.CLI_ENV, raising=False)
        monkeypatch.setattr(sculta_parts, "_DEFAULT_CLI", tmp_path / "none")
        monkeypatch.setattr(sculta_parts.shutil, "which", lambda name: None)
        with pytest.raises(ScultaPartError) as exc_info:
            sculta_parts.generate_part("first-layer")
        assert exc_info.value.reason == "cli_not_found"

    def test_parameter_error_happens_before_cli_lookup(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            sculta_parts,
            "find_cli",
            lambda: (_ for _ in ()).throw(AssertionError("不应查找 CLI")),
        )
        with pytest.raises(ScultaPartError) as exc_info:
            sculta_parts.generate_part("temp-tower", {"segments": 99})
        assert exc_info.value.reason == "invalid_params"


# --------------------------------------------------------------------------- API

class TestScultaApi:
    def test_routes_registered_in_app(self) -> None:
        from app.main import app

        paths = {getattr(route, "path", "") for route in app.routes}
        assert "/sculta/parts" in paths
        assert "/sculta/parts/generate" in paths

    def test_list_parts_endpoint(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        cli = _write_script(tmp_path / "sculta.sh", "#!/bin/sh\necho 'sculta 0.4.7'\n")
        monkeypatch.setenv(sculta_parts.CLI_ENV, str(cli))
        payload = asyncio.run(list_sculta_parts())
        assert payload["available"] is True
        assert payload["version"] == "0.4.7"
        assert len(payload["parts"]) == 7

    def test_generate_endpoint_returns_stl(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        fixture = _minimal_stl(triangles=4)
        cli = _success_cli(tmp_path, fixture=fixture)
        monkeypatch.setenv(sculta_parts.CLI_ENV, str(cli))

        response = asyncio.run(
            generate_sculta_part(
                GenerateScultaPartIn(
                    part_id="temp-tower", params={"segments": 6}
                )
            )
        )
        assert response.status_code == 200
        assert response.media_type == "model/stl"
        assert response.body == fixture
        assert response.headers["content-disposition"] == (
            'attachment; filename="temp-tower-custom.stl"'
        )
        assert response.headers["x-sculta-triangles"] == "4"
        assert response.headers["x-sculta-size"] == str(len(fixture))
        assert float(response.headers["x-sculta-elapsed"]) >= 0

    @pytest.mark.parametrize(
        ("reason", "status"),
        [
            ("part_not_found", 404),
            ("invalid_params", 422),
            ("cli_not_found", 503),
            ("busy", 409),
            ("timeout", 504),
            ("failed", 502),
            ("output_missing", 502),
            ("output_invalid", 502),
        ],
    )
    def test_error_mapping(
        self, monkeypatch: pytest.MonkeyPatch, reason: str, status: int
    ) -> None:
        def boom(*args, **kwargs):
            raise ScultaPartError(reason, f"error-{reason}")

        monkeypatch.setattr(sculta_parts, "generate_part", boom)
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(
                generate_sculta_part(GenerateScultaPartIn(part_id="temp-tower"))
            )
        assert exc_info.value.status_code == status
        assert exc_info.value.detail == f"error-{reason}"

    def test_real_validation_errors_through_endpoint(self) -> None:
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(generate_sculta_part(GenerateScultaPartIn(part_id="nope")))
        assert exc_info.value.status_code == 404

        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(
                generate_sculta_part(
                    GenerateScultaPartIn(part_id="temp-tower", params={"segments": 99})
                )
            )
        assert exc_info.value.status_code == 422
