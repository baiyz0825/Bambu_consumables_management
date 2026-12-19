"""``backend/scripts/normalize_twin_glb.py`` 的单元测试。

用程序化构造的最小 GLB 覆盖：占位节点名改写、合法名称保留、重名避让、
BIN 块原样保留、非法 GLB 报错、CLI dry-run 与落盘。
"""

from __future__ import annotations

import importlib.util
import json
import struct
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "normalize_twin_glb.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("normalize_twin_glb_under_test", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


normalize_twin_glb = _load_module()


def _build_glb(nodes: list[dict], meshes: list[dict], bin_bytes: bytes = b"") -> bytes:
    document = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": list(range(len(nodes)))}],
        "nodes": nodes,
        "meshes": meshes,
    }
    json_bytes = json.dumps(document, separators=(",", ":")).encode("utf-8")
    json_bytes += b" " * ((-len(json_bytes)) % 4)

    chunks = [struct.pack("<II", len(json_bytes), 0x4E4F534A) + json_bytes]
    if bin_bytes:
        padded = bin_bytes + b"\x00" * ((-len(bin_bytes)) % 4)
        chunks.append(struct.pack("<II", len(padded), 0x004E4942) + padded)
    body = b"".join(chunks)
    return struct.pack("<4sII", b"glTF", 2, 12 + len(body)) + body


def test_normalize_names_renames_placeholders_and_preserves_bin(tmp_path: Path) -> None:
    original = _build_glb(
        nodes=[
            {"name": "NAUO1", "mesh": 0, "children": [2]},
            {"name": "NAUO2", "mesh": 1},
            {"name": "", "mesh": 0},
        ],
        meshes=[
            {"name": "Bambulab_A1_Toolhead"},
            {"name": "Bambulab_A1_X_axis"},
        ],
        bin_bytes=b"\x01\x02\x03\x04\x05\x06\x07\x08",
    )
    src = tmp_path / "input.glb"
    dst = tmp_path / "output.glb"
    src.write_bytes(original)

    document, rest = normalize_twin_glb._parse_glb(src.read_bytes())
    changes = normalize_twin_glb.normalize_names(document)

    assert changes == [
        ("NAUO1", "Bambulab_A1_Toolhead"),
        ("NAUO2", "Bambulab_A1_X_axis"),
        ("", "Bambulab_A1_Toolhead_2"),
    ]
    assert [node["name"] for node in document["nodes"]] == [
        "Bambulab_A1_Toolhead",
        "Bambulab_A1_X_axis",
        "Bambulab_A1_Toolhead_2",
    ]
    assert document["nodes"][0]["children"] == [2]
    assert rest == struct.pack("<II", 8, 0x004E4942) + b"\x01\x02\x03\x04\x05\x06\x07\x08"

    normalize_twin_glb._write_glb(document, rest, dst)
    rebuilt_doc, rebuilt_rest = normalize_twin_glb._parse_glb(dst.read_bytes())
    assert [node["name"] for node in rebuilt_doc["nodes"]] == [node["name"] for node in document["nodes"]]
    assert rebuilt_rest == rest


def test_normalize_names_keeps_valid_names_and_avoids_collisions() -> None:
    document = {
        "nodes": [
            {"name": "Bambulab_A1_Toolhead", "mesh": 0},
            {"name": "dup", "mesh": 1},
            {"name": "Node0", "mesh": 2},
            {"name": "mesh_2", "mesh": 3},
        ],
        "meshes": [
            {"name": "Other_Mesh_Name"},
            {"name": "dup"},
            {"name": "dup"},
            {"name": "dup"},
        ],
    }

    changes = normalize_twin_glb.normalize_names(document)

    assert changes == [("Node0", "dup_2"), ("mesh_2", "dup_3")]
    assert [node["name"] for node in document["nodes"]] == [
        "Bambulab_A1_Toolhead",
        "dup",
        "dup_2",
        "dup_3",
    ]


def test_normalize_names_force_and_idempotent() -> None:
    document = {
        "nodes": [{"name": "Bambulab_A1_display", "mesh": 0}],
        "meshes": [{"name": "screen!!"}],
    }
    assert normalize_twin_glb.normalize_names(document) == []
    assert document["nodes"][0]["name"] == "Bambulab_A1_display"

    forced = normalize_twin_glb.normalize_names(document, force=True)
    assert forced == [("Bambulab_A1_display", "screen")]
    assert normalize_twin_glb.normalize_names(document, force=True) == []


@pytest.mark.parametrize(
    "payload",
    [
        b"glTF",
        b"xxxx" + struct.pack("<II", 2, 12),
        struct.pack("<4sII", b"glTF", 1, 12),
        struct.pack("<4sII", b"glTF", 2, 999),
        struct.pack("<4sII", b"glTF", 2, 20) + struct.pack("<II", 0, 0x004E4942),
    ],
)
def test_parse_glb_rejects_invalid_files(payload: bytes) -> None:
    with pytest.raises(ValueError):
        normalize_twin_glb._parse_glb(payload)


def test_cli_dry_run_does_not_modify_and_real_run_renames(tmp_path: Path) -> None:
    src = tmp_path / "model.glb"
    original = _build_glb(
        nodes=[{"name": "NAUO1", "mesh": 0}],
        meshes=[{"name": "Bambulab_A1_Toolhead"}],
    )
    src.write_bytes(original)

    dry = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), str(src), "--dry-run"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert dry.returncode == 0
    assert "NAUO1 → Bambulab_A1_Toolhead" in dry.stdout
    assert src.read_bytes() == original

    real = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), str(src)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert real.returncode == 0
    document, _ = normalize_twin_glb._parse_glb(src.read_bytes())
    assert document["nodes"][0]["name"] == "Bambulab_A1_Toolhead"
