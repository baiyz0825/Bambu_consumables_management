"""app.threemf 只读解析模块的测试。

主用**合成 fixture**：测试内用 zipfile 程序化构造最小 Bambu 3MF
（3dmodel.model + Objects + model_settings + project_settings +
slice_info + custom_gcode_per_layer + plate_N.gcode），逐项断言解析输出。

外层真实样例（/samples/*.3mf）存在时附带可选校验（skipif，非必需通过项）。
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from app.threemf import (
    MalformedContentError,
    MissingMemberError,
    ThreeMFParseError,
    parse,
    parse_gcode_header,
)
from app.threemf.parser import _parse_duration_seconds, parse_layer_actions, parse_slice_infos

# --------------------------------------------------------------------------- fixture 工具

CONTENT_TYPES_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>'
)

RELS_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>'
)


def minimal_model(
    *,
    objects_xml: str = "",
    build_xml: str = "",
    extra_metadata: str = "",
) -> str:
    """生成最小 3dmodel.model 文本。"""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<model unit="millimeter" xml:lang="en-US" '
        'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
        'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021" '
        'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" '
        'requiredextensions="p">'
        f'{extra_metadata}'
        f'<resources>{objects_xml}</resources>'
        f'<build>{build_xml}</build>'
        '</model>'
    )


def mesh_xml(vertices: list[tuple[float, float, float]], triangles: list[tuple[int, int, int]]) -> str:
    vertex_part = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in vertices)
    triangle_part = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in triangles)
    return f"<mesh><vertices>{vertex_part}</vertices><triangles>{triangle_part}</triangles></mesh>"


def object_model_file(object_name: str, mesh: str, *, object_id: int = 1, name: str | None = None) -> str:
    name_attr = f' name="{name}"' if name else ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<model unit="millimeter" '
        'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
        f'<metadata name="Title">Fixture {object_name}</metadata>'
        f'<resources><object id="{object_id}" type="model"{name_attr}>{mesh}</object></resources>'
        "<build/>"
        "</model>"
    )


def model_settings_xml(plates: list[dict[str, str]]) -> str:
    plate_parts = []
    for meta in plates:
        items = "".join(f'<metadata key="{k}" value="{v}"/>' for k, v in meta.items())
        plate_parts.append(f"<plate>{items}</plate>")
    return '<?xml version="1.0" encoding="UTF-8"?><config>' + "".join(plate_parts) + "</config>"


def slice_info_xml(plates: list[str]) -> str:
    return '<?xml version="1.0" encoding="UTF-8"?><config>' + "".join(plates) + "</config>"


def slice_plate_xml(
    *,
    index: int,
    prediction: str,
    weight: str,
    filaments: list[str],
    objects: list[str] | None = None,
    warnings: list[str] | None = None,
    extra: str = "",
) -> str:
    obj_part = "".join(objects or [])
    warning_part = "".join(warnings or [])
    return (
        f'<plate><metadata key="index" value="{index}"/>'
        f'<metadata key="prediction" value="{prediction}"/>'
        f'<metadata key="weight" value="{weight}"/>'
        f'<metadata key="first_layer_time" value="120.5"/>'
        f'<metadata key="printer_model_id" value="X1C"/>'
        f'<metadata key="nozzle_diameters" value="0.4"/>'
        f'<metadata key="outside" value="false"/>'
        f'<metadata key="support_used" value="true"/>'
        f"{extra}"
        f"{obj_part}{filament_part(filaments)}{warning_part}</plate>"
    )


def filament_part(filaments: list[str]) -> str:
    return "".join(filaments)


def filament_xml(fid: int, *, type_: str, color: str, used_m: str, used_g: str) -> str:
    return (
        f'<filament id="{fid}" tray_info_idx="P25570cf" type="{type_}" color="{color}" '
        f'used_m="{used_m}" used_g="{used_g}" used_for_object="true" used_for_support="false"/>'
    )


def custom_gcode_xml(plates: list[tuple[int, list[str]]]) -> str:
    plate_parts = []
    for index, layers in plates:
        layer_part = "".join(layers)
        plate_parts.append(f'<plate index="{index}">{layer_part}</plate>')
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<custom_gcode_per_layer>{"".join(plate_parts)}</custom_gcode_per_layer>'
    )


def gcode_text(*, layer_count: int = 175, config: str = "layer_height = 0.2") -> str:
    return (
        "; HEADER_BLOCK_START\n"
        "; BambuStudio 02.05.03.61\n"
        "; model printing time: 1h 56m 50s; total estimated time: 2h 3m 11s\n"
        f"; total layer number: {layer_count}\n"
        "; total filament length [mm] : 16016.18\n"
        "; total filament weight [g] : 48.92\n"
        "; max_z_height: 35.00\n"
        "; filament: 1,3\n"
        "; HEADER_BLOCK_END\n"
        "\n"
        "; CONFIG_BLOCK_START\n"
        f"; {config}\n"
        "; nozzle_diameter = 0.4\n"
        "; printer_model = X1C\n"
        "; CONFIG_BLOCK_END\n"
        "\n"
        "; EXECUTABLE_BLOCK_START\n"
        "G28\n"
        "; EXECUTABLE_BLOCK_END\n"
    )


def build_3mf(
    path: Path,
    *,
    members: dict[str, str | bytes],
) -> Path:
    """按给定成员写字节写出一个 3MF（测试专用，非解析语义）。"""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return path


def default_members(
    *,
    with_objects: bool = True,
    plate_count: int = 2,
    with_slice_info: bool = True,
    with_custom_gcode: bool = True,
    with_gcode: bool = True,
) -> dict[str, str | bytes]:
    """构造一份结构完整、可被完整解析的最小多盘 3MF 成员表。"""
    settings = json.dumps(
        {
            "layer_height": "0.2",
            "nozzle_diameter": "0.4",
            "printer_model": "X1C",
            "filament_colour": ["#F6DA5A", "#161616", "#FFFFFF"],
            "filament_type": ["PETG", "PETG", "PLA"],
            "filament_density": ["1.27", "1.27", "1.24"],
            "filament_diameter": ["1.75", "1.75", "1.75"],
            "filament_ids": ["P25570cf", "P25570cf", "G99.9"],
        }
    )

    plates_meta = [
        {
            "plater_id": str(index),
            "plater_name": "MyPlate" if index == 1 else "",
            "locked": "false",
            "gcode_file": f"Metadata/plate_{index}.gcode",
            "thumbnail_file": f"Metadata/plate_{index}.png",
        }
        for index in range(1, plate_count + 1)
    ]

    members: dict[str, str | bytes] = {
        "[Content_Types].xml": CONTENT_TYPES_XML,
        "_rels/.rels": RELS_XML,
        "Metadata/project_settings.config": settings,
        "Metadata/model_settings.config": model_settings_xml(plates_meta),
    }

    objects_xml = ""
    if with_objects:
        # 顶层对象 1：component 引用子模型；对象 2：直接内嵌 mesh
        objects_xml = (
            '<object id="1" name="top1" type="model">'
            '<components><component p:path="/Objects/object_1.model" objectid="1" '
            'transform="1 0 0 0 1 0 0 0 1 10 20 30"/></components>'
            "</object>"
            f'<object id="2" type="model">{mesh_xml([(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)], [(0, 1, 2)])}</object>'
        )
        members["3D/Objects/object_1.model"] = object_model_file(
            "object_1", mesh_xml([(0.0, 0.0, 0.0), (5.0, 0.0, 0.0), (0.0, 5.0, 0.0), (0.0, 0.0, 3.0)], [(0, 1, 2), (0, 2, 3)]), name="part-a"
        )
    build_xml = "".join(
        f'<item objectid="{index}" transform="1 0 0 0 1 0 0 0 1 {index * 100} 0 0" print_sequence="by object"/>'
        for index in range(1, plate_count + 1)
    )
    members["3D/3dmodel.model"] = minimal_model(
        objects_xml=objects_xml,
        build_xml=build_xml,
        extra_metadata=(
            '<metadata name="Application">BambuStudio-02.05.03.61</metadata>'
            '<metadata name="Title">合成样例</metadata>'
            '<metadata name="CreationDate">2026-12-18</metadata>'
        ),
    )

    if with_slice_info:
        members["Metadata/slice_info.config"] = slice_info_xml(
            [
                slice_plate_xml(
                    index=1,
                    prediction="7391",
                    weight="48.92",
                    filaments=[
                        filament_xml(1, type_="PETG", color="#F6DA5A", used_m="16.02", used_g="48.92"),
                        filament_xml(3, type_="PLA", color="#FFFFFF", used_m="2.00", used_g="0.67"),
                    ],
                    objects=['<object identify_id="152" name="____01" skipped="false" />'],
                    warnings=['<warning msg="bed_temperature_too_high_than_filament" level="3" error_code ="1000C001"  />'],
                ),
                slice_plate_xml(
                    index=2,
                    prediction="7390",
                    weight="10.00",
                    filaments=[filament_xml(2, type_="PETG", color="#161616", used_m="3.28", used_g="10.00")],
                ),
            ]
        )

    if with_custom_gcode:
        members["Metadata/custom_gcode_per_layer.xml"] = custom_gcode_xml(
            [
                (
                    1,
                    [
                        '<layer top_z="0.2" type="1" extruder="1" color="#F6DA5A" extra="" gcode="M600"/>',
                        '<layer top_z="4.0" type="2" extruder="3" color="#FFFFFF" extra="x" gcode="M400"/>',
                    ],
                ),
                (2, ['<layer top_z="0.2" type="1" extruder="2" color="#161616" extra="" gcode=""/>']),
            ]
        )

    if with_gcode:
        for index in range(1, plate_count + 1):
            members[f"Metadata/plate_{index}.gcode"] = gcode_text()

    return members


# --------------------------------------------------------------------------- 主解析
class TestParseFullProject:
    """完整合成工程：多盘 + 多对象 + 全部元数据成员。"""

    @pytest.fixture()
    def project(self, tmp_path: Path):
        path = build_3mf(tmp_path / "full.3mf", members=default_members())
        return parse(path)

    def test_basic_metadata(self, project) -> None:
        assert project.application == "BambuStudio-02.05.03.61"
        assert project.title == "合成样例"
        assert project.creation_date == "2026-12-18"
        assert project.unit == "millimeter"

    def test_plates(self, project) -> None:
        assert [plate.index for plate in project.plates] == [1, 2]
        first = project.plates[0]
        assert first.name == "MyPlate"
        assert project.plates[1].name is None  # 空串归一化为 None
        assert first.locked is False
        assert first.gcode_file == "Metadata/plate_1.gcode"
        assert first.thumbnail_file == "Metadata/plate_1.png"
        assert first.raw_metadata["plater_id"] == "1"

    def test_geometry_and_build_items(self, project) -> None:
        assert [obj.object_id for obj in project.objects] == [1, 2]
        assert len(project.build_items) == 2
        assert project.build_items[0].object_id == 1
        assert project.build_items[0].transform == (1.0, 0, 0, 0, 1.0, 0, 0, 0, 1.0, 100.0, 0, 0)
        assert project.build_items[0].print_sequence == "by object"

        # component 引用解析为 3D/Objects 路径
        assert project.objects[0].components[0].path == "3D/Objects/object_1.model"
        assert project.objects[0].components[0].object_id == 1

        # parts：子模型 mesh + 主模型内嵌 mesh
        by_member = {part.source_member: part for part in project.parts}
        sub = by_member["3D/Objects/object_1.model"]
        assert sub.name == "part-a"
        assert sub.mesh is not None
        assert len(sub.mesh.vertices) == 4
        assert sub.mesh.vertices[3] == (0.0, 0.0, 3.0)
        assert len(sub.mesh.triangles) == 2
        embedded = by_member["3D/3dmodel.model"]
        assert embedded.object_id == 2
        assert len(embedded.mesh.vertices) == 3

    def test_project_settings_and_filaments(self, project) -> None:
        assert project.project_settings["layer_height"] == "0.2"
        assert project.layer_height == 0.2
        assert project.nozzle_diameter == "0.4"
        assert project.printer_model == "X1C"
        assert [f.colour for f in project.filaments] == ["#F6DA5A", "#161616", "#FFFFFF"]
        assert [f.type for f in project.filaments] == ["PETG", "PETG", "PLA"]
        assert project.filaments[2].tray_id == "G99.9"
        assert project.filament_colours == ("#F6DA5A", "#161616", "#FFFFFF")

    def test_slice_info(self, project) -> None:
        info = project.plates[0].slice_info
        assert info is not None
        assert info.plate_index == 1
        assert info.prediction_seconds == 7391.0
        assert info.weight_g == 48.92
        assert info.first_layer_time_seconds == 120.5
        assert info.printer_model == "X1C"
        assert info.outside is False
        assert info.support_used is True
        assert len(info.objects) == 1
        assert info.objects[0].identify_id == "152"
        assert info.objects[0].skipped is False
        assert [usage.filament_id for usage in info.filaments] == [1, 3]
        assert info.filaments[0].used_m == 16.02
        assert info.filaments[0].used_g == 48.92
        assert info.filaments[0].used_for_support is False
        assert info.warnings[0].msg == "bed_temperature_too_high_than_filament"
        assert info.warnings[0].error_code == "1000C001"

    def test_custom_gcode_per_layer(self, project) -> None:
        actions = project.plates[0].layer_actions
        assert len(actions) == 2
        assert actions[0].top_z == 0.2
        # type 只保留原始字符串，不解读枚举
        assert actions[0].type == "1"
        assert actions[0].extruder == 1
        assert actions[0].gcode == "M600"
        assert project.plates[1].layer_actions[0].extruder == 2

    def test_gcode_header(self, project) -> None:
        header = project.plates[0].gcode_header
        assert header is not None
        assert header.plate_index == 1
        # 1h 56m 50s = 7010s；2h 3m 11s = 7391s
        assert header.model_printing_time_seconds == 7010.0
        assert header.total_estimated_time_seconds == 7391.0
        assert header.total_layers == 175
        assert header.total_filament_length_mm == 16016.18
        assert header.total_filament_weight_g == 48.92
        assert header.max_z_height == 35.0
        assert header.filament_ids == (1, 3)
        assert header.layer_height == 0.2
        assert header.nozzle_diameter == "0.4"
        assert header.printer_model == "X1C"

    def test_item_plate_association(self, project) -> None:
        # item 数 == 盘数 → 按顺序关联
        assert project.plates[0].object_ids == (1,)
        assert project.plates[1].object_ids == (2,)


# --------------------------------------------------------------------------- 缺失 / 边界
class TestOptionalMembers:
    """含/不含 slice_info、custom_gcode_per_layer、plate_N.gcode 的组合。"""

    def test_without_slice_info(self, tmp_path: Path) -> None:
        path = build_3mf(
            tmp_path / "no_slice.3mf", members=default_members(with_slice_info=False)
        )
        project = parse(path)
        assert project.plates[0].slice_info is None

    def test_without_custom_gcode(self, tmp_path: Path) -> None:
        path = build_3mf(
            tmp_path / "no_cgcode.3mf", members=default_members(with_custom_gcode=False)
        )
        project = parse(path)
        assert project.plates[0].layer_actions == ()

    def test_without_gcode_unsliced(self, tmp_path: Path) -> None:
        """未切片项目：无盘 G-code → gcode_header 为 None，不报错。"""
        members = default_members(with_gcode=False, with_slice_info=False, with_custom_gcode=False)
        path = build_3mf(tmp_path / "unsliced.3mf", members=members)
        project = parse(path)
        assert project.plates[0].gcode_header is None
        assert project.plates[0].slice_info is None

    def test_gcode_member_missing_but_others_present(self, tmp_path: Path) -> None:
        members = default_members()
        del members["Metadata/plate_2.gcode"]
        path = build_3mf(tmp_path / "partial_gcode.3mf", members=members)
        project = parse(path)
        assert project.plates[0].gcode_header is not None
        assert project.plates[1].gcode_header is None

    def test_without_objects_directory(self, tmp_path: Path) -> None:
        """切片后的 gcode.3mf：resources 为空、无 Objects 目录仍可解析。"""
        members = default_members(with_objects=False)
        path = build_3mf(tmp_path / "no_objects.3mf", members=members)
        project = parse(path)
        assert project.parts == ()
        assert project.objects == ()
        assert len(project.build_items) == 2


class TestErrors:
    """损坏 zip / 缺关键文件 / 内容损坏。"""

    def test_missing_3dmodel(self, tmp_path: Path) -> None:
        members = default_members()
        del members["3D/3dmodel.model"]
        path = build_3mf(tmp_path / "no_model.3mf", members=members)
        with pytest.raises(MissingMemberError) as excinfo:
            parse(path)
        assert "3D/3dmodel.model" in str(excinfo.value)
        assert excinfo.value.detail["member"] == "3D/3dmodel.model"

    def test_corrupted_zip(self, tmp_path: Path) -> None:
        path = tmp_path / "bad.zip"
        path.write_bytes(b"PK\x03\x04 this is not a zip at all")
        with pytest.raises(MalformedContentError) as excinfo:
            parse(path)
        assert excinfo.value.detail["path"] == str(path)

    def test_missing_file(self, tmp_path: Path) -> None:
        with pytest.raises(ThreeMFParseError):
            parse(tmp_path / "nope.3mf")

    def test_bad_project_settings_json(self, tmp_path: Path) -> None:
        members = default_members()
        members["Metadata/project_settings.config"] = "{not json"
        path = build_3mf(tmp_path / "bad_settings.3mf", members=members)
        with pytest.raises(MalformedContentError) as excinfo:
            parse(path)
        assert excinfo.value.detail["member"] == "Metadata/project_settings.config"

    def test_bad_model_xml(self, tmp_path: Path) -> None:
        members = default_members()
        members["3D/3dmodel.model"] = "<model><unclosed>"
        path = build_3mf(tmp_path / "bad_model.3mf", members=members)
        with pytest.raises(MalformedContentError):
            parse(path)

    def test_bad_vertex_raises(self, tmp_path: Path) -> None:
        members = default_members()
        members["3D/Objects/object_1.model"] = object_model_file(
            "object_1", mesh_xml([("x", 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)], [(0, 1, 2)])  # type: ignore[list-item]
        )
        path = build_3mf(tmp_path / "bad_mesh.3mf", members=members)
        with pytest.raises(MalformedContentError) as excinfo:
            parse(path)
        assert excinfo.value.detail["member"] == "3D/Objects/object_1.model"

    def test_malformed_transform_kept_raw(self, tmp_path: Path) -> None:
        members = default_members()
        members["3D/3dmodel.model"] = minimal_model(
            objects_xml='<object id="1" type="model">'
            '<components><component p:path="/Objects/object_1.model" objectid="1"/></components>'
            "</object>",
            build_xml='<item objectid="1" transform="1 2 3"/>',
        )
        path = build_3mf(tmp_path / "bad_transform.3mf", members=members)
        project = parse(path)
        assert project.build_items[0].transform is None
        assert project.build_items[0].transform_raw == "1 2 3"
        assert project.objects[0].components[0].transform is None


class TestUnitFunctions:
    """子函数的独立行为。"""

    def test_duration_seconds(self) -> None:
        assert _parse_duration_seconds("2h 3m 11s") == 7391.0
        assert _parse_duration_seconds("1h 56m 50s") == 7010.0
        assert _parse_duration_seconds("45s") == 45.0
        assert _parse_duration_seconds("3m") == 180.0
        assert _parse_duration_seconds("garbage") is None
        assert _parse_duration_seconds("") is None

    def test_parse_gcode_header_direct(self, tmp_path: Path) -> None:
        path = build_3mf(tmp_path / "g.3mf", members={"Metadata/plate_1.gcode": gcode_text()})
        with zipfile.ZipFile(path) as archive:
            header = parse_gcode_header(archive, 1)
        assert header is not None
        assert header.total_layers == 175

    def test_parse_gcode_header_absent(self, tmp_path: Path) -> None:
        path = build_3mf(tmp_path / "empty.3mf", members={"3D/3dmodel.model": minimal_model()})
        with zipfile.ZipFile(path) as archive:
            assert parse_gcode_header(archive, 1) is None

    def test_layer_actions_unattributed_layers(self, tmp_path: Path) -> None:
        """无 <plate> 分节的写法：动作归到 None 键，不挂到任何盘。"""
        members = default_members()
        members["Metadata/custom_gcode_per_layer.xml"] = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<custom_gcode_per_layer><layer top_z="1.0" type="9" gcode="M25"/></custom_gcode_per_layer>'
        )
        path = build_3mf(tmp_path / "flat_cgcode.3mf", members=members)
        project = parse(path)
        assert project.plates[0].layer_actions == ()
        with zipfile.ZipFile(path) as archive:
            grouped = parse_layer_actions(archive)
        assert None in grouped
        assert grouped[None][0].type == "9"


# --------------------------------------------------------------------------- 真实样例（可选）
SAMPLES_DIR = Path("/Users/baiyz/Documents/code/3d-printer-cut/samples")
REAL_SAMPLES = sorted(SAMPLES_DIR.glob("*.3mf")) if SAMPLES_DIR.is_dir() else []


@pytest.mark.skipif(not REAL_SAMPLES, reason="外层 samples 目录没有真实 3MF 样例")
class TestRealSamples:
    """真实样例可选校验：能解析、关键结构非空（不作为必需通过项）。"""

    def test_real_sample_parses(self) -> None:
        project = parse(REAL_SAMPLES[0])
        assert project.path == REAL_SAMPLES[0]
        assert project.plates, "真实样例应至少解析出一个盘"
        assert project.project_settings, "真实样例应包含 project_settings"
        first = project.plates[0]
        # 已切片样例应有时长；未切片样例此处允许为 None
        if first.gcode_header is not None:
            assert first.gcode_header.total_layers is None or first.gcode_header.total_layers > 0
