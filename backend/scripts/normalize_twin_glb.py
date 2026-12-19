"""把 GLB 中的占位节点名替换为 GLB mesh 名，供数字孪生锚点契约识别。

CAD（例如 cascadio 从 STEP 转换）常把装配节点命名为 ``NAUO1`` / ``Node0``，
真正的部件名保留在同文件 ``meshes[i].name`` 中。前端 GLTFLoader 加载后会用
节点名覆盖 mesh 名，导致 `model-manifest.js` 的锚点正则无法命中。

本脚本只改写 GLB JSON 块里的 ``nodes[].name``：
- 默认只处理占位名（NAUO* / Node* / mesh_* / 空名）；
- 保留节点层级、矩阵、几何与 BIN 块原样不动；
- JSON 块重新按 glTF 规范补空格对齐到 4 字节。

用法：
    python3 backend/scripts/normalize_twin_glb.py frontend/public/models/a1.glb
    python3 backend/scripts/normalize_twin_glb.py model.glb --dry-run
    python3 backend/scripts/normalize_twin_glb.py model.glb --out model.named.glb
"""

from __future__ import annotations

import argparse
import json
import re
import struct
import sys
from pathlib import Path

GLB_MAGIC = b"glTF"
GLB_VERSION = 2
JSON_CHUNK_TYPE = 0x4E4F534A
PLACEHOLDER_NODE = re.compile(r"^(?:NAUO\d+|Node\d+|node_\d+|mesh_\d+|)$", re.IGNORECASE)


def _parse_glb(data: bytes) -> tuple[dict, bytes]:
    if len(data) < 20:
        raise ValueError("GLB 文件过短")
    magic, version, total_length = struct.unpack_from("<4sII", data, 0)
    if magic != GLB_MAGIC or version != GLB_VERSION:
        raise ValueError("不是 glTF 2.0 二进制文件")
    if total_length != len(data):
        raise ValueError(f"GLB 长度字段不一致：{total_length} != {len(data)}")

    json_length, chunk_type = struct.unpack_from("<II", data, 12)
    if chunk_type != JSON_CHUNK_TYPE:
        raise ValueError("首个 GLB 块不是 JSON")
    json_end = 20 + json_length
    if json_end > len(data):
        raise ValueError("GLB JSON 块越界")

    document = json.loads(data[20:json_end].decode("utf-8"))
    rest = data[json_end:]
    if rest:
        if len(rest) < 8:
            raise ValueError("GLB BIN 块头部不完整")
        bin_length, bin_type = struct.unpack_from("<II", rest, 0)
        if bin_type != 0x004E4942 or bin_length != len(rest) - 8:
            raise ValueError("GLB BIN 块长度或类型不合法")
    return document, rest


def _sanitize_name(name: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z_\-\u4e00-\u9fff]+", "_", name.strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if cleaned and cleaned[0].isdigit():
        cleaned = f"N_{cleaned}"
    return cleaned


def normalize_names(document: dict, *, force: bool = False) -> list[tuple[str, str]]:
    nodes = document.get("nodes") or []
    meshes = document.get("meshes") or []
    used: set[str] = set()
    changes: list[tuple[str, str]] = []

    for node in nodes:
        if not isinstance(node, dict):
            continue
        old_name = str(node.get("name") or "")
        mesh_index = node.get("mesh")
        candidate = ""

        if isinstance(mesh_index, int) and 0 <= mesh_index < len(meshes):
            mesh = meshes[mesh_index] if isinstance(meshes[mesh_index], dict) else {}
            candidate = _sanitize_name(str(mesh.get("name") or ""))

        if not candidate:
            candidate = _sanitize_name(old_name)
        if not candidate:
            continue

        should_rename = force or PLACEHOLDER_NODE.fullmatch(old_name) is not None
        if not should_rename:
            used.add(old_name)

    # 第二遍处理重名；放在 rename 判定后，避免此前添加的旧名误占新候选名。
    for node in nodes:
        if not isinstance(node, dict):
            continue
        old_name = str(node.get("name") or "")
        if not (force or PLACEHOLDER_NODE.fullmatch(old_name) is not None):
            continue
        mesh_index = node.get("mesh")
        candidate = ""
        if isinstance(mesh_index, int) and 0 <= mesh_index < len(meshes):
            mesh = meshes[mesh_index] if isinstance(meshes[mesh_index], dict) else {}
            candidate = _sanitize_name(str(mesh.get("name") or ""))
        if not candidate:
            candidate = _sanitize_name(old_name)
        if not candidate:
            continue

        new_name = candidate
        suffix = 2
        while new_name in used:
            new_name = f"{candidate}_{suffix}"
            suffix += 1
        used.add(new_name)
        if new_name != old_name:
            node["name"] = new_name
            changes.append((old_name, new_name))

    return changes


def _write_glb(document: dict, rest: bytes, out_path: Path) -> None:
    json_bytes = json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    json_bytes += b" " * ((-len(json_bytes)) % 4)
    total_length = 12 + 8 + len(json_bytes) + len(rest)
    header = struct.pack("<4sII", GLB_MAGIC, GLB_VERSION, total_length)
    json_header = struct.pack("<II", len(json_bytes), JSON_CHUNK_TYPE)

    tmp_path = out_path.with_name(f".{out_path.name}.tmp")
    tmp_path.write_bytes(header + json_header + json_bytes + rest)
    tmp_path.replace(out_path)


def main() -> int:
    parser = argparse.ArgumentParser(description="规范化 GLB 节点名（CAD 占位名 → mesh 名）")
    parser.add_argument("glb", type=Path, help="输入 GLB 文件")
    parser.add_argument("--out", type=Path, default=None, help="输出路径（默认原地覆盖）")
    parser.add_argument("--force", action="store_true", help="覆盖所有带 mesh 的节点名")
    parser.add_argument("--dry-run", action="store_true", help="只打印将发生的改名")
    args = parser.parse_args()

    if not args.glb.is_file():
        print(f"[error] 文件不存在：{args.glb}", file=sys.stderr)
        return 1

    try:
        document, rest = _parse_glb(args.glb.read_bytes())
        changes = normalize_names(document, force=args.force)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"[error] 读取/解析失败：{exc}", file=sys.stderr)
        return 1

    for old_name, new_name in changes:
        print(f"  {old_name or '<empty>'} → {new_name}")
    print(f"节点改名：{len(changes)} 个")

    if args.dry_run:
        print("[dry-run] 未写入文件")
        return 0

    out_path = args.out or args.glb
    out_path.parent.mkdir(parents=True, exist_ok=True)
    _write_glb(document, rest, out_path)
    print(f"已写入：{out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
