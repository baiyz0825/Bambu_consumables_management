"""只读解析 Bambu Studio 3MF（zip / OPC）。

职责边界：只读、只解析，不写包、不改文件；写包语义在
:mod:`app.plate_merger`（合盘）中，本模块供后续任务共用：

- 层索引增强（T2-2）：``LayerAction`` / ``GcodeHeader.total_layers``；
- 精确耗材用量（T2-3）：``SliceInfo.filaments`` / ``GcodeHeader``；
- 真实几何渲染（T3-2）：``MeshData`` / ``BuildItem.transform``；
- 风险检查（T4-4）：``SliceInfo.warnings`` / ``Plate``。

包内关键成员（实测结构，02.00 ~ 02.05 一致）：

- ``3D/3dmodel.model``：模型树 + ``<build><item transform>`` 放置；
- ``3D/Objects/object_N.model``：部件几何（mesh），经 ``<component p:path>`` 引用；
- ``Metadata/model_settings.config``：盘列表与盘资源（gcode_file / 缩略图）；
- ``Metadata/project_settings.config``：扁平 JSON（layer_height / filament_* / printer_model）;
- ``Metadata/slice_info.config``：每盘时长 / 重量 / 耗材用量 / 警告；
- ``Metadata/custom_gcode_per_layer.xml``：每盘层动作（换料、暂停等）；
- ``Metadata/plate_N.gcode``：切片后才有，头部注释含时长 / 层数 / 用量。

实现只用标准库（zipfile + ElementTree + json），与 :mod:`app.plate_merger` 同一取向。
"""

from __future__ import annotations

import json
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from .errors import MalformedContentError, MissingMemberError, ThreeMFParseError
from .models import (
    NS_PRODUCTION,
    BuildItem,
    ComponentRef,
    Filament,
    FilamentUsage,
    GcodeHeader,
    LayerAction,
    MeshData,
    ModelObject,
    Part,
    Plate,
    SliceInfo,
    SliceObject,
    SliceWarning,
    ThreeMFProject,
    _to_float,
)

#: 主模型成员名（Bambu 约定固定路径）
MODEL_MEMBER = "3D/3dmodel.model"

#: 子模型成员名模式（3D/Objects/object_N.model）
_OBJECT_MEMBER_RE = re.compile(r"^3D/Objects/object_(\d+)\.model$", re.IGNORECASE)

#: 盘 G-code 成员名模式（Metadata/plate_N.gcode）
_PLATE_GCODE_RE = re.compile(r"^Metadata/plate_(\d+)\.gcode$", re.IGNORECASE)

#: G-code 头部读取量上限：头部 + CONFIG_BLOCK 通常 < 64KB，留余量
_GCODE_HEAD_LIMIT = 256 * 1024

#: 时长解析："2h 3m 11s" / "3m 11s" / "45s"
_TIME_PART_RE = re.compile(r"(\d+)\s*h|\b(\d+)\s*m(?:in)?\b|\b(\d+)\s*s\b", re.IGNORECASE)


# --------------------------------------------------------------------------- 工具
def _local(tag: Any) -> str:
    """取标签/属性的本地名（剥离 ``{namespace}`` 前缀）。"""
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _iter_children(element: ET.Element, name: str):
    """按本地名迭代子元素（兼容带命名空间与无命名空间两种写法）。"""
    for child in element:
        if _local(child.tag) == name:
            yield child


def _find_first(element: ET.Element, name: str) -> ET.Element | None:
    for child in _iter_children(element, name):
        return child
    return None


def _attr(element: ET.Element, name: str) -> str | None:
    """按本地名读属性（兼容 ``{ns}path`` 与 ``path``）。"""
    for key, value in element.attrib.items():
        if _local(key) == name:
            return value
    return None


def _read_member(archive: zipfile.ZipFile, member: str) -> bytes | None:
    """按成员名读字节；大小写不敏感回退；不存在返回 None。"""
    names = archive.namelist()
    if member in names:
        return archive.read(member)
    lowered = {name.lower(): name for name in names}
    actual = lowered.get(member.lower())
    if actual is None:
        return None
    return archive.read(actual)


def _parse_xml_member(archive: zipfile.ZipFile, member: str, *, required: bool) -> ET.Element | None:
    """读取并解析包内 XML 成员。

    :raises MissingMemberError: ``required=True`` 且成员缺失。
    :raises MalformedContentError: 成员存在但 XML 非法 / 非文本。
    """
    data = _read_member(archive, member)
    if data is None:
        if required:
            raise MissingMemberError(f"缺少关键成员 {member}", detail={"member": member})
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MalformedContentError(
            f"{member} 不是合法 UTF-8 文本", detail={"member": member, "reason": str(exc)}
        ) from exc
    try:
        return ET.fromstring(text)
    except ET.ParseError as exc:
        raise MalformedContentError(
            f"{member} 不是合法 XML", detail={"member": member, "reason": str(exc)}
        ) from exc


def _parse_transform(raw: str | None) -> tuple[float, ...] | None:
    """解析 4x3 行优先变换（12 个数）；缺失或数量不对返回 None。"""
    if raw is None:
        return None
    try:
        values = tuple(float(part) for part in raw.split())
    except ValueError:
        return None
    return values if len(values) == 12 else None


def _parse_bool(raw: str | None) -> bool | None:
    if raw is None:
        return None
    return raw.strip().lower() in {"true", "1", "yes"}


def _parse_duration_seconds(text: str | None) -> float | None:
    """把 "2h 3m 11s" 形式的时长转成秒；无法识别返回 None。"""
    if not text:
        return None
    seconds = 0.0
    matched = False
    for hours, minutes, secs in _TIME_PART_RE.findall(text):
        value = float(hours or minutes or secs)
        if hours:
            seconds += value * 3600
        elif minutes:
            seconds += value * 60
        else:
            seconds += value
        matched = True
    return seconds if matched else None


# --------------------------------------------------------------------------- 模型树
@dataclass(frozen=True)
class ModelTree:
    """``3D/3dmodel.model`` 的解析中间结果。"""

    #: 模型单位（``<model unit=...>``）
    unit: str | None = None
    #: 模型级 ``<metadata name=...>`` 键值
    metadata: dict[str, str] = field(default_factory=dict)
    #: ``<resources>`` 内的对象
    objects: tuple[ModelObject, ...] = ()
    #: ``<build><item>`` 放置项
    build_items: tuple[BuildItem, ...] = ()


def parse_mesh(mesh_element: ET.Element, *, member: str) -> MeshData:
    """解析 ``<mesh>``：顶点 + 三角形。

    :raises MalformedContentError: 顶点 / 三角形属性缺失或不是数字（视为损坏）。
    """
    vertices: list[tuple[float, float, float]] = []
    vertices_element = _find_first(mesh_element, "vertices")
    if vertices_element is not None:
        for vertex in _iter_children(vertices_element, "vertex"):
            try:
                vertices.append(
                    (float(_attr(vertex, "x")), float(_attr(vertex, "y")), float(_attr(vertex, "z")))
                )
            except (TypeError, ValueError) as exc:
                raise MalformedContentError(
                    f"{member} 中存在非法顶点", detail={"member": member, "reason": str(exc)}
                ) from exc

    triangles: list[tuple[int, int, int]] = []
    triangles_element = _find_first(mesh_element, "triangles")
    if triangles_element is not None:
        for triangle in _iter_children(triangles_element, "triangle"):
            try:
                triangles.append(
                    (int(_attr(triangle, "v1")), int(_attr(triangle, "v2")), int(_attr(triangle, "v3")))
                )
            except (TypeError, ValueError) as exc:
                raise MalformedContentError(
                    f"{member} 中存在非法三角形", detail={"member": member, "reason": str(exc)}
                ) from exc

    return MeshData(vertices=tuple(vertices), triangles=tuple(triangles))


def _parse_object_element(
    element: ET.Element,
    *,
    member: str,
    normalize_component_path: bool,
) -> ModelObject:
    """解析一个 ``<object>`` 元素（主模型或子模型文件内均可）。"""
    raw_attributes = {str(key): str(value) for key, value in element.attrib.items()}
    object_id_raw = _attr(element, "id")
    object_id = int(object_id_raw) if object_id_raw and object_id_raw.lstrip("-").isdigit() else None

    mesh_element = _find_first(element, "mesh")
    mesh = parse_mesh(mesh_element, member=member) if mesh_element is not None else None

    components: list[ComponentRef] = []
    components_element = _find_first(element, "components")
    if components_element is not None:
        for component in _iter_children(components_element, "component"):
            path = _attr(component, "path") or _attr(component, f"{{{NS_PRODUCTION}}}path")
            if path is None:
                continue
            if normalize_component_path:
                path = _normalize_member_path(path)
            objectid_raw = _attr(component, "objectid")
            components.append(
                ComponentRef(
                    path=path,
                    object_id=(int(objectid_raw) if objectid_raw and objectid_raw.isdigit() else None),
                    transform=_parse_transform(_attr(component, "transform")),
                )
            )

    return ModelObject(
        object_id=object_id if object_id is not None else -1,
        name=_attr(element, "name"),
        type=_attr(element, "type"),
        extruder=(int(_attr(element, "extruder")) if _attr(element, "extruder") else None),
        mesh=mesh,
        components=tuple(components),
        raw_attributes=raw_attributes,
    )


def _normalize_member_path(path: str) -> str:
    """把 ``p:path`` 引用规范化为包内成员名。

    Bambu 写法为 ``/Objects/object_1.model``（相对 ``3D/`` 目录），
    规范化为 ``3D/Objects/object_1.model``；已带 ``3D/`` 前缀则原样保留。
    """
    trimmed = path.strip().lstrip("/")
    if trimmed.lower().startswith("3d/"):
        return trimmed
    return f"3D/{trimmed}"


def parse_model_tree(archive: zipfile.ZipFile) -> ModelTree:
    """解析主模型 ``3D/3dmodel.model``（模型元数据 + 对象树 + build item）。

    :raises MissingMemberError: 成员缺失（未切片工程 3MF 也必然有此文件）。
    :raises MalformedContentError: XML 非法。
    """
    root = _parse_xml_member(archive, MODEL_MEMBER, required=True)
    assert root is not None
    metadata = {
        str(_attr(node, "name")): (node.text or "")
        for node in _iter_children(root, "metadata")
        if _attr(node, "name") is not None
    }

    resources = _find_first(root, "resources")
    objects: list[ModelObject] = []
    if resources is not None:
        for element in _iter_children(resources, "object"):
            objects.append(
                _parse_object_element(element, member=MODEL_MEMBER, normalize_component_path=True)
            )

    build_items: list[BuildItem] = []
    build = _find_first(root, "build")
    if build is not None:
        for item in _iter_children(build, "item"):
            raw_attributes = {str(key): str(value) for key, value in item.attrib.items()}
            object_id_raw = _attr(item, "objectid")
            build_items.append(
                BuildItem(
                    object_id=int(object_id_raw) if object_id_raw and object_id_raw.isdigit() else -1,
                    transform=_parse_transform(_attr(item, "transform")),
                    transform_raw=_attr(item, "transform"),
                    print_sequence=_attr(item, "print_sequence"),
                    raw_attributes=raw_attributes,
                )
            )

    return ModelTree(unit=_attr(root, "unit"), metadata=metadata, objects=tuple(objects), build_items=tuple(build_items))


def parse_parts(archive: zipfile.ZipFile) -> tuple[Part, ...]:
    """解析全部子模型几何（``3D/Objects/object_N.model``）。

    每个带 mesh 的 ``<object>`` 产生一个 :class:`Part`；子模型文件级
    ``<metadata>`` 与对象属性原样保留。主模型内直接内嵌 mesh 的对象
    由 :func:`parse_model_tree` 覆盖，不在本函数范围。
    """
    parts: list[Part] = []
    for name in archive.namelist():
        if not _OBJECT_MEMBER_RE.match(name):
            continue
        root = _parse_xml_member(archive, name, required=False)
        if root is None:
            continue
        file_metadata = {
            str(_attr(node, "name")): (node.text or "")
            for node in _iter_children(root, "metadata")
            if _attr(node, "name") is not None
        }
        resources = _find_first(root, "resources")
        if resources is None:
            continue
        for element in _iter_children(resources, "object"):
            parsed = _parse_object_element(element, member=name, normalize_component_path=False)
            if parsed.mesh is None and not parsed.components:
                continue
            parts.append(
                Part(
                    object_id=parsed.object_id if parsed.object_id != -1 else None,
                    name=parsed.name,
                    source_member=name,
                    mesh=parsed.mesh,
                    extruder=parsed.extruder,
                    raw_attributes=parsed.raw_attributes,
                    raw_metadata=file_metadata,
                )
            )
    return tuple(parts)


# --------------------------------------------------------------------------- 盘列表
def parse_plates(archive: zipfile.ZipFile) -> tuple[Plate, ...]:
    """解析 ``Metadata/model_settings.config`` 的盘列表。

    :raises MalformedContentError: 成员存在但 XML 非法。
    """
    root = _parse_xml_member(archive, "Metadata/model_settings.config", required=False)
    if root is None:
        return ()

    plates: list[Plate] = []
    for order, plate_element in enumerate(_iter_children(root, "plate"), start=1):
        raw: dict[str, str] = {}
        for node in _iter_children(plate_element, "metadata"):
            key = _attr(node, "key")
            if key is not None:
                raw[key] = _attr(node, "value") or ""

        name = raw.get("plater_name")
        plates.append(
            Plate(
                index=int(raw["plater_id"]) if raw.get("plater_id", "").isdigit() else order,
                name=name if name else None,
                locked=_parse_bool(raw.get("locked")),
                gcode_file=raw.get("gcode_file") or None,
                thumbnail_file=raw.get("thumbnail_file") or None,
                thumbnail_no_light_file=raw.get("thumbnail_no_light_file") or None,
                top_file=raw.get("top_file") or None,
                pick_file=raw.get("pick_file") or None,
                pattern_bbox_file=raw.get("pattern_bbox_file") or None,
                raw_metadata=raw,
            )
        )
    return tuple(plates)


# --------------------------------------------------------------------------- 项目设置
def parse_project_settings(archive: zipfile.ZipFile) -> dict[str, str]:
    """解析 ``Metadata/project_settings.config``（扁平 JSON）。

    数组值以逗号拼接为字符串保留；顶层非对象结构视为损坏。

    :raises MalformedContentError: JSON 非法或根节点不是对象。
    """
    data = _read_member(archive, "Metadata/project_settings.config")
    if data is None:
        return {}
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MalformedContentError(
            "project_settings.config 不是合法 JSON",
            detail={"member": "Metadata/project_settings.config", "reason": str(exc)},
        ) from exc
    if not isinstance(parsed, dict):
        raise MalformedContentError(
            "project_settings.config 根节点不是对象",
            detail={"member": "Metadata/project_settings.config"},
        )
    settings: dict[str, str] = {}
    for key, value in parsed.items():
        if isinstance(value, list):
            settings[str(key)] = ",".join(str(item) for item in value)
        else:
            settings[str(key)] = "" if value is None else str(value)
    return settings


def derive_filaments(settings: dict[str, str]) -> tuple[Filament, ...]:
    """从 project_settings 的耗材数组按槽位对齐派生 :class:`Filament` 列表。

    各数组长度可能不一致（不同版本字段增减），逐槽位取值，缺失为 None。
    """
    def column(key: str) -> list[str | None]:
        raw = settings.get(key)
        if not raw:
            return []
        return [part if part else None for part in raw.split(",")]

    colours = column("filament_colour")
    types = column("filament_type")
    densities = column("filament_density")
    diameters = column("filament_diameter")
    tray_ids = column("filament_ids")

    length = max(len(colours), len(types), len(densities), len(diameters), len(tray_ids))
    return tuple(
        Filament(
            slot=index + 1,
            colour=colours[index] if index < len(colours) else None,
            type=types[index] if index < len(types) else None,
            density=densities[index] if index < len(densities) else None,
            diameter=diameters[index] if index < len(diameters) else None,
            tray_id=tray_ids[index] if index < len(tray_ids) else None,
        )
        for index in range(length)
    )


# --------------------------------------------------------------------------- slice_info
def parse_slice_infos(archive: zipfile.ZipFile) -> dict[int, SliceInfo]:
    """解析 ``Metadata/slice_info.config``，返回 盘号 → :class:`SliceInfo`。

    盘号取自 ``<metadata key="index">``，缺失时按出现顺序 1..N 补位。

    :raises MalformedContentError: 成员存在但 XML 非法。
    """
    root = _parse_xml_member(archive, "Metadata/slice_info.config", required=False)
    if root is None:
        return {}

    infos: dict[int, SliceInfo] = {}
    for order, plate_element in enumerate(_iter_children(root, "plate"), start=1):
        raw: dict[str, str] = {}
        for node in _iter_children(plate_element, "metadata"):
            key = _attr(node, "key")
            if key is not None:
                raw[key] = _attr(node, "value") or ""

        objects = tuple(
            SliceObject(
                identify_id=_attr(node, "identify_id"),
                name=_attr(node, "name"),
                skipped=_parse_bool(_attr(node, "skipped")),
            )
            for node in _iter_children(plate_element, "object")
        )

        filaments = tuple(
            FilamentUsage(
                filament_id=(int(_attr(node, "id")) if (_attr(node, "id") or "").isdigit() else None),
                tray_info_idx=_attr(node, "tray_info_idx"),
                type=_attr(node, "type"),
                color=_attr(node, "color"),
                used_m=_to_float(_attr(node, "used_m")),
                used_g=_to_float(_attr(node, "used_g")),
                used_for_object=_parse_bool(_attr(node, "used_for_object")),
                used_for_support=_parse_bool(_attr(node, "used_for_support")),
                raw_attributes={str(key): str(value) for key, value in node.attrib.items()},
            )
            for node in _iter_children(plate_element, "filament")
        )

        warnings = tuple(
            SliceWarning(
                msg=_attr(node, "msg"),
                level=_attr(node, "level"),
                error_code=_attr(node, "error_code"),
            )
            for node in _iter_children(plate_element, "warning")
        )

        index = int(raw["index"]) if raw.get("index", "").isdigit() else order
        infos[index] = SliceInfo(
            plate_index=index,
            prediction_seconds=_to_float(raw.get("prediction")),
            weight_g=_to_float(raw.get("weight")),
            first_layer_time_seconds=_to_float(raw.get("first_layer_time")),
            outside=_parse_bool(raw.get("outside")),
            support_used=_parse_bool(raw.get("support_used")),
            pause_count=(int(raw["pause_count"]) if raw.get("pause_count", "").isdigit() else None),
            printer_model=raw.get("printer_model_id") or None,
            nozzle_diameters=raw.get("nozzle_diameters") or None,
            objects=objects,
            filaments=filaments,
            warnings=warnings,
            raw_metadata=raw,
        )
    return infos


# --------------------------------------------------------------------------- 层动作
def parse_layer_actions(archive: zipfile.ZipFile) -> dict[int | None, tuple[LayerAction, ...]]:
    """解析 ``Metadata/custom_gcode_per_layer.xml``。

    返回 盘号 → 动作列表；无法归属到盘的动作用键 ``None`` 收集。
    文件缺失返回空 dict（未做换料 / 暂停的项目没有该文件）。

    ``<layer type=...>`` 的 type 只保留**原始字符串** —— 不同资料对
    枚举含义的解释存在冲突，待真实文件确认后再引入枚举（见模型注释）。

    :raises MalformedContentError: 成员存在但 XML 非法。
    """
    root = _parse_xml_member(archive, "Metadata/custom_gcode_per_layer.xml", required=False)
    if root is None:
        return {}

    grouped: dict[int | None, list[LayerAction]] = {}
    for plate_element in _iter_children(root, "plate"):
        plate_raw = _attr(plate_element, "index") or _attr(plate_element, "plate_id") or _attr(
            plate_element, "id"
        )
        plate_index = int(plate_raw) if plate_raw and plate_raw.isdigit() else None
        for layer in _iter_children(plate_element, "layer"):
            grouped.setdefault(plate_index, []).append(_parse_layer_element(layer, plate_index))

    # 兼容「无 <plate> 分节、<layer> 直接挂在根上」的写法
    if not grouped:
        for layer in _iter_children(root, "layer"):
            grouped.setdefault(None, []).append(_parse_layer_element(layer, None))

    return {index: tuple(actions) for index, actions in grouped.items()}


def _parse_layer_element(layer: ET.Element, plate_index: int | None) -> LayerAction:
    extruder_raw = _attr(layer, "extruder")
    return LayerAction(
        plate_index=plate_index,
        top_z=_to_float(_attr(layer, "top_z")),
        type=_attr(layer, "type"),
        extruder=(int(extruder_raw) if extruder_raw and extruder_raw.isdigit() else None),
        color=_attr(layer, "color"),
        extra=_attr(layer, "extra"),
        gcode=_attr(layer, "gcode"),
    )


# --------------------------------------------------------------------------- 盘 G-code 头
def parse_gcode_header(
    archive: zipfile.ZipFile, plate_index: int, *, member: str | None = None
) -> GcodeHeader | None:
    """解析 ``Metadata/plate_N.gcode`` 头部（HEADER_BLOCK + CONFIG_BLOCK）。

    成员不存在（未切片项目）返回 ``None``，**不抛异常**。
    成员存在但头部注释缺失时返回全 None 字段的 :class:`GcodeHeader`。

    :raises MalformedContentError: 成员存在但读取失败。
    """
    if member is None:
        member = f"Metadata/plate_{plate_index}.gcode"
    data = _read_member(archive, member)
    if data is None:
        return None
    head = data[:_GCODE_HEAD_LIMIT].decode("utf-8", errors="replace")

    header_values: dict[str, str] = {}
    config_values: dict[str, str] = {}
    block: dict[str, str] | None = None
    for raw_line in head.splitlines():
        line = raw_line.strip()
        if line.startswith("; HEADER_BLOCK_START"):
            block = header_values
            continue
        if line.startswith("; HEADER_BLOCK_END"):
            block = None
            continue
        if line.startswith("; CONFIG_BLOCK_START"):
            block = config_values
            continue
        if line.startswith("; CONFIG_BLOCK_END"):
            block = None
            continue
        if block is None or not line.startswith(";"):
            continue

        # 去掉前导 "; "（CONFIG_BLOCK 内嵌 G-code 行如 ";===== A1" 不含分隔符，天然跳过）
        stripped = line[1:].strip()
        for separator in (" = ", ": "):
            if separator not in stripped:
                continue
            key, _, rest = stripped.partition(separator)
            block.setdefault(key.strip().lower(), rest.strip())
            # HEADER_BLOCK 的组合行需要拆分：
            # "; model printing time: 1h 56m 50s; total estimated time: 2h 3m 11s"
            if separator == ": " and ";" in rest:
                _first, _, tail = rest.partition(";")
                block[key.strip().lower()] = _first.strip()
                for segment in tail.split(";"):
                    segment = segment.strip()
                    if ": " in segment:
                        sub_key, _, sub_value = segment.partition(": ")
                        block.setdefault(sub_key.strip().lower(), sub_value.strip())
            break

    filament_ids: tuple[int, ...] | None = None
    raw_filament = header_values.get("filament")
    if raw_filament:
        ids = tuple(int(part) for part in re.findall(r"\d+", raw_filament))
        filament_ids = ids if ids else None

    return GcodeHeader(
        plate_index=plate_index,
        model_printing_time_seconds=_parse_duration_seconds(header_values.get("model printing time")),
        total_estimated_time_seconds=_parse_duration_seconds(header_values.get("total estimated time")),
        total_layers=(
            int(header_values["total layer number"]) if _is_int(header_values.get("total layer number")) else None
        ),
        total_filament_length_mm=_to_float(_clean_number(header_values.get("total filament length [mm]"))),
        total_filament_volume_cm3=_to_float(_clean_number(header_values.get("total filament volume [cm^3]"))),
        total_filament_weight_g=_to_float(_clean_number(header_values.get("total filament weight [g]"))),
        max_z_height=_to_float(_clean_number(header_values.get("max_z_height"))),
        filament_ids=filament_ids,
        layer_height=_to_float(_clean_number(config_values.get("layer_height"))),
        nozzle_diameter=_clean_number(config_values.get("nozzle_diameter")),
        printer_model=config_values.get("printer_model"),
    )


def _is_int(value: str | None) -> bool:
    return bool(value) and value.strip().lstrip("-").isdigit()


def _clean_number(value: str | None) -> str | None:
    """去掉数字后的尾注（Bambu 有的字段会带单位或多余冒号）。"""
    if value is None:
        return None
    return value.strip().rstrip(":").strip()


# --------------------------------------------------------------------------- 入口
def parse(path: Path | str) -> ThreeMFProject:
    """解析一个 3MF 文件，返回完整只读领域模型。

    :raises ThreeMFParseError: 文件不存在 / 不是合法 ZIP / 缺少关键成员
        （``3D/3dmodel.model``）/ 成员内容损坏。未切片项目（无盘 G-code、
        无 slice_info、无 custom_gcode_per_layer）**正常解析**，对应字段为 None。
    """
    resolved = Path(path)
    if not resolved.is_file():
        raise ThreeMFParseError("3MF 文件不存在", detail={"path": str(resolved)})
    try:
        archive = zipfile.ZipFile(resolved)
    except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError) as exc:
        raise MalformedContentError(
            "无法作为 ZIP / 3MF 打开", detail={"path": str(resolved), "reason": type(exc).__name__}
        ) from exc

    try:
        tree = parse_model_tree(archive)
        plate_stubs = parse_plates(archive)
        sub_parts = parse_parts(archive)
        settings = parse_project_settings(archive)
        slice_infos = parse_slice_infos(archive)
        layer_actions = parse_layer_actions(archive)

        # 主模型内直接内嵌 mesh 的对象也纳入 parts（保证 parts 是完整几何目录）
        embedded_parts = tuple(
            Part(
                object_id=obj.object_id if obj.object_id >= 0 else None,
                name=obj.name,
                source_member=MODEL_MEMBER,
                mesh=obj.mesh,
                extruder=obj.extruder,
                raw_attributes=obj.raw_attributes,
            )
            for obj in tree.objects
            if obj.mesh is not None
        )

        # build item ↔ 盘归属：Bambu 常规是「每盘一个顶层 item、顺序一致」，
        # 但 3MF 规范不保证 —— 仅在 item 数与盘数一致时按顺序关联，否则留空。
        object_ids_by_plate: dict[int, tuple[int, ...]] = {}
        if len(tree.build_items) == len(plate_stubs):
            for plate, item in zip(plate_stubs, tree.build_items):
                if item.object_id >= 0:
                    object_ids_by_plate[plate.index] = (item.object_id,)

        plates: list[Plate] = []
        for plate in plate_stubs:
            gcode_member = plate.gcode_file or f"Metadata/plate_{plate.index}.gcode"
            plates.append(
                Plate(
                    index=plate.index,
                    name=plate.name,
                    locked=plate.locked,
                    gcode_file=plate.gcode_file,
                    thumbnail_file=plate.thumbnail_file,
                    thumbnail_no_light_file=plate.thumbnail_no_light_file,
                    top_file=plate.top_file,
                    pick_file=plate.pick_file,
                    pattern_bbox_file=plate.pattern_bbox_file,
                    object_ids=object_ids_by_plate.get(plate.index, ()),
                    slice_info=slice_infos.get(plate.index),
                    gcode_header=parse_gcode_header(archive, plate.index, member=gcode_member),
                    layer_actions=layer_actions.get(plate.index, ()),
                    raw_metadata=plate.raw_metadata,
                )
            )

        return ThreeMFProject(
            path=resolved,
            application=tree.metadata.get("Application") or None,
            title=tree.metadata.get("Title") or None,
            creation_date=tree.metadata.get("CreationDate") or None,
            unit=tree.unit,
            plates=tuple(plates),
            objects=tree.objects,
            build_items=tree.build_items,
            parts=embedded_parts + sub_parts,
            project_settings=settings,
            filaments=derive_filaments(settings),
        )
    finally:
        archive.close()
