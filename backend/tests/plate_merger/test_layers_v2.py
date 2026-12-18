"""层索引 v2（事件收集 / 换盘边界 / 层耗时 / API 增强字段）测试。

v1 基础切层行为在 :mod:`tests.plate_merger.test_layers`；
本文件覆盖 T2-2 新增的输出结构，全部遵循向后兼容约定：
``layers`` 数组的行形状（``[z, x_min, x_max, y_min, y_max]``）不变。
"""

from __future__ import annotations

import json
import os
import zipfile

import pytest

from app.api.routers.plate_merger import _build_layer_payload
from app.plate_merger.layers import (
    MODE_LAYER_CHANGE,
    MODE_Z,
    LayerActionRecord,
    LayerIndex,
    PlateChangeRecord,
    compute_layer_times,
    plate_starts,
)

#: 外层真实样例：真实 Bambu 切片（单盘、含 ; CHANGE_LAYER / ; Z_HEIGHT / M73）
_REAL_SLICE = "/Users/baiyz/Documents/code/3d-printer-cut/samples/拖鞋架子2.5.3.61gcode.3mf"
#: 外层真实样例：厂商多盘换盘测试文件（;开始换盘 标记，无切层注释）
_REAL_SWAP_TEST = "/Users/baiyz/Documents/code/3d-printer-cut/samples/10盘换盘测试文件 00-10-13.3mf"


def _write_gcode_3mf(path, gcode: str, *, name: str = "Metadata/plate_1.gcode") -> None:
    """构造只含一份盘 G-code 的最小 3MF（层索引测试不需要其余元数据）。"""
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(name, gcode)


# --------------------------------------------------------------------- 事件收集
def test_build_with_events_matches_build_layers() -> None:
    """事件模式与纯构建模式必须产出完全一致的层索引。"""
    gcode = (
        ";LAYER_CHANGE\n;Z:0.2\nG1 X10 Y10\n"
        ";LAYER_CHANGE\n;Z:0.4\nG1 X20 Y20\n"
        "M73 P5 R10\nT1\n"
    )

    plain = LayerIndex.build(gcode)
    with_events, events = LayerIndex.build_with_events(gcode)

    assert with_events == plain
    assert with_events.mode == MODE_LAYER_CHANGE
    assert with_events.len == 2
    assert events.m73_remaining_min == [(2, 10.0)]
    assert events.tool_changes == [(2, 1)]


def test_build_with_events_splits_bambu_markers_with_space() -> None:
    """Bambu 的 ``; CHANGE_LAYER``（分号后带空格）也要按注释切层。

    这是基线失败项 ``test_build_splits_bambu_change_layer_and_z_height_markers``
    对应的回归：真实样例里全部是该写法，漏掉会把 175 层误判成 Z 降级的 126 层。
    """
    gcode = "; CHANGE_LAYER\n; Z_HEIGHT: 0.2\nG1 X10 Y10\n; CHANGE_LAYER\n; Z_HEIGHT: 0.4\nG1 X20 Y20\n"

    index, events = LayerIndex.build_with_events(gcode)

    assert index.mode == MODE_LAYER_CHANGE
    assert index.len == 2
    assert [item.z_mm for item in index.layers] == pytest.approx([0.2, 0.4])
    assert events.actions == []
    assert events.plate_changes == []


def test_build_with_events_ignores_config_lines_containing_marker_keywords() -> None:
    """配置块内嵌的 ``; layer_change_gcode = ...`` 不能被切成空层。"""
    gcode = (
        "; CONFIG_BLOCK_START\n"
        "; layer_change_gcode = ; layer num/total_layer_count: {n}/[c]\\nM73 L{n}\n"
        "; CONFIG_BLOCK_END\n"
        "; CHANGE_LAYER\n"
        "; Z_HEIGHT: 0.2\n"
        "G1 X10 Y10\n"
    )

    index, _ = LayerIndex.build_with_events(gcode)

    assert index.mode == MODE_LAYER_CHANGE
    assert index.len == 1


def test_build_with_events_z_fallback_layer_numbers_align() -> None:
    """降级切层时事件层号同样按打开顺序编号。"""
    gcode = (
        "G90\n"
        "G1 Z0.2\nG1 X1 Y1\n"
        "M73 P1 R9\n"
        "G1 Z0.4\nG1 X2 Y2\n"
        "T3\n"
        "G1 Z0.6\nG1 X3 Y3\n"
    )

    index, events = LayerIndex.build_with_events(gcode)

    assert index.mode == MODE_Z
    assert index.len == 3
    # M73 出现在层 1 内（Z0.4 之前），T3 同理在层 2 内
    assert events.m73_remaining_min == [(1, 9.0)]
    assert events.tool_changes == [(2, 3)]


# --------------------------------------------------------------------- 动作
def test_build_with_events_collects_pause_color_custom_actions() -> None:
    gcode = (
        ";LAYER_CHANGE\n;Z:0.2\n"
        "G1 X10 Y10\n"
        "; PAUSE_PRINTING\n"
        "; COLOR_CHANGE, T2, #FF00FF\n"
        "; CUSTOM_GCODE: M400 U1\n"
        ";LAYER_CHANGE\n;Z:0.4\n"
        "; PAUSE\n"
        "; COLOR_CHANGE\n"
    )

    _, events = LayerIndex.build_with_events(gcode)

    assert events.actions == [
        LayerActionRecord(layer=1, type="pause"),
        LayerActionRecord(layer=1, type="color_change", extruder=2, color="#FF00FF"),
        LayerActionRecord(layer=1, type="custom", gcode="M400 U1"),
        LayerActionRecord(layer=2, type="pause"),
        LayerActionRecord(layer=2, type="color_change"),
    ]


def test_build_with_events_tolerates_config_lookalikes_and_garbage() -> None:
    """含关键字的配置行、残缺 / 非法动作行一律跳过，绝不抛异常。"""
    gcode = (
        "; machine_pause_gcode = M400 U1\n"
        "; template_custom_gcode = \n"
        "; color_change_gcode = M620.2\n"
        "; PAUSE_PRINTING\n"
        "; CUSTOM_GCODE\n"
    )

    _, events = LayerIndex.build_with_events(gcode)

    assert events.actions == [
        LayerActionRecord(layer=0, type="pause"),
        LayerActionRecord(layer=0, type="custom"),
    ]


# --------------------------------------------------------------------- 换盘边界
def test_build_with_events_multi_plate_swap_markers() -> None:
    """合盘注入的 ``;start change plate`` + ``M117 Plate n/total`` 识别为换盘边界。

    标记来源：``merger.build_swap_block`` → ``render_swap_code`` 的 start_flag，
    默认值 ``MergeOptions.swap_start_flag = ";start change plate"``（models.py）；
    ``M117 Plate 2/3`` 来自 ``PlateDisplay.M117`` 分支。
    """
    gcode = (
        ";LAYER_CHANGE\n;Z:0.2\nG1 X10 Y10\n"
        ";LAYER_CHANGE\n;Z:0.4\nG1 X20 Y20\n"
        ";start change plate\n"
        "M400 ; 等待运动完成\n"
        "M117 Plate 2/3\n"
        ";end change plate\n"
        ";LAYER_CHANGE\n;Z:0.6\nG1 X30 Y30\n"
        ";start change plate\n"
        "M117 Plate 3/3\n"
        ";LAYER_CHANGE\n;Z:0.8\nG1 X40 Y40\n"
    )

    index, events = LayerIndex.build_with_events(gcode)

    assert index.len == 4
    assert events.plate_changes == [
        PlateChangeRecord(layer=2, plate_index=2),
        PlateChangeRecord(layer=3, plate_index=3),
    ]
    assert plate_starts(events, index.len) == [(1, None), (3, 2), (4, 3)]


def test_build_with_events_vendor_cn_swap_markers_without_m117() -> None:
    """厂商换盘套件产物（外层样例格式）用 ``;开始换盘``，无 M117 → 盘号留空。"""
    gcode = (
        ";LAYER_CHANGE\n;Z:0.2\nG1 X10 Y10\n"
        ";开始换盘\n"
        "G1 Y264 F1500\n"
        ";换盘结束\n"
        ";LAYER_CHANGE\n;Z:0.4\nG1 X20 Y20\n"
    )

    index, events = LayerIndex.build_with_events(gcode)

    assert events.plate_changes == [PlateChangeRecord(layer=1, plate_index=None)]
    assert plate_starts(events, index.len) == [(1, None), (2, None)]


def test_plate_starts_ignores_boundary_outside_layers_and_duplicates() -> None:
    """层号越界 / 首层之前 / 同块重复标记都不产生额外边界。"""
    from app.plate_merger.layers import LayerEvents

    collected = LayerEvents(
        plate_changes=[
            PlateChangeRecord(layer=0),  # 首层之前 → 忽略
            PlateChangeRecord(layer=2),  # 有效边界
            PlateChangeRecord(layer=2, plate_index=None),  # 同块重复 → 忽略
            PlateChangeRecord(layer=99),  # 越界 → 忽略
        ]
    )

    assert plate_starts(collected, layer_count=3) == [(1, None), (3, None)]

    # 层数为 0 时没有边界可言
    assert plate_starts(LayerEvents(), layer_count=0) == []


# --------------------------------------------------------------------- 层耗时
def test_compute_layer_times_from_m73_remaining() -> None:
    """相邻层 R 差即该层耗时；间隔层均摊；最后一层用剩余量兜底。"""
    # 层 1 起 R=10min，层 2 起 R=9min，层 3 起 R=8.5min → 跨度 2 层均摊
    times, estimated = compute_layer_times(
        3,
        [(1, 10.0), (2, 9.0), (3, 8.5)],
        None,
    )

    assert estimated is False
    # 层1 = (10-9)*60 = 60；层2 = (9-8.5)*60 = 30；
    # 层 3 是最后一个报点：剩余 8.5min 兜底给层 3
    assert times == pytest.approx([60.0, 30.0, 510.0])


def test_compute_layer_times_falls_back_to_header_total() -> None:
    """没有 M73 时按头部总量线性均摊，并标记为估算值。"""
    times, estimated = compute_layer_times(4, [], 800.0)

    assert estimated is True
    assert times == pytest.approx([200.0, 200.0, 200.0, 200.0])

    # 完全没有来源：每层 None
    times_none, estimated_none = compute_layer_times(2, [], None)
    assert times_none == [None, None]
    assert estimated_none is True


def test_compute_layer_times_rescales_to_header_total() -> None:
    """M73 是整分钟、逐层取整会累积偏差；头部总量可信时按比例对总量。"""
    times, estimated = compute_layer_times(2, [(1, 10.0), (2, 5.0)], 900.0)

    assert estimated is False
    # M73 原始：层1 = 300s，层2 = 300s，合计 600s；对齐到 900s
    assert times == pytest.approx([450.0, 450.0])
    assert sum(times) == pytest.approx(900.0)


def test_compute_layer_times_empty_index() -> None:
    assert compute_layer_times(0, [(1, 5.0)], 100.0) == ([], True)


# --------------------------------------------------------------------- API payload
_MULTIPLE_PLATE_GCODE = (
    "; HEADER_BLOCK_START\n"
    "; model printing time: 1h 0m 0s; total estimated time: 1h 5m 0s\n"
    "; HEADER_BLOCK_END\n"
    ";LAYER_CHANGE\n;Z:0.2\nT0\nG1 X10 Y10\n"
    ";LAYER_CHANGE\n;Z:0.4\nG1 X20 Y20\n"
    ";start change plate\n"
    "M117 Plate 2/2\n"
    ";LAYER_CHANGE\n;Z:0.6\nT1\nG1 X30 Y30\n"
)


def test_payload_schema_v2_fields(tmp_path) -> None:
    """v2 增强字段：换盘边界 / 耗材 / 耗时 / 动作，且 layers 形状不变。"""
    package = tmp_path / "multi.3mf"
    _write_gcode_3mf(package, _MULTIPLE_PLATE_GCODE)

    payload = _build_layer_payload(package)

    assert payload["schema_version"] == 2
    # 旧结构完全兼容
    assert payload["count"] == 3
    assert payload["layers"] == [
        [0.2, 10.0, 10.0, 10.0, 10.0],
        [0.4, 20.0, 20.0, 20.0, 20.0],
        [0.6, 30.0, 30.0, 30.0, 30.0],
    ]
    assert payload["bbox"] == [10.0, 30.0, 10.0, 30.0]
    assert payload["out_of_bounds"] == 0

    # 换盘边界
    assert payload["plate_index"] == 1
    assert payload["plate_count"] == 2
    assert payload["plate_start_layers"] == [1, 3]
    assert payload["plate_changes"] == [{"layer_index": 3, "plate_index": 2, "z": 0.6}]

    # 层内动作：扁平列表带 layer_index，layer_meta 与 layers 对齐
    assert payload["layer_actions"] == []
    assert len(payload["layer_meta"]) == 3
    assert [meta["is_plate_change"] for meta in payload["layer_meta"]] == [True, False, True]
    assert [meta["filament_index"] for meta in payload["layer_meta"]] == [0, 0, 1]

    # 无 M73；且是合盘产物（头部总量只覆盖首盘，不可用）→ 每层耗时留空
    assert all(meta["time_estimated"] is True for meta in payload["layer_meta"])
    assert all(meta["time_s"] is None for meta in payload["layer_meta"])
    assert all(meta["cum_time_s"] is None for meta in payload["layer_meta"])

    assert json.dumps(payload)  # 可 JSON 序列化


def test_payload_single_plate_uses_header_total(tmp_path) -> None:
    """单盘产物：头部总量可信，无 M73 时按层数线性均摊。"""
    gcode = (
        "; HEADER_BLOCK_START\n"
        "; total estimated time: 1h 5m 0s\n"
        "; HEADER_BLOCK_END\n"
        ";LAYER_CHANGE\n;Z:0.2\nG1 X10 Y10\n"
        ";LAYER_CHANGE\n;Z:0.4\nG1 X20 Y20\n"
        ";LAYER_CHANGE\n;Z:0.6\nG1 X30 Y30\n"
    )
    package = tmp_path / "single.3mf"
    _write_gcode_3mf(package, gcode)

    payload = _build_layer_payload(package)

    assert payload["plate_count"] == 1
    assert payload["plate_changes"] == []
    assert [meta["time_s"] for meta in payload["layer_meta"]] == pytest.approx([1300.0] * 3)
    assert payload["layer_meta"][2]["cum_time_s"] == pytest.approx(3900.0)
    assert all(meta["time_estimated"] is True for meta in payload["layer_meta"])


def test_payload_m73_times_and_actions(tmp_path) -> None:
    """M73 剩余时间 → 逐层精确耗时；动作注释归到所在层。"""
    gcode = (
        ";LAYER_CHANGE\n;Z:0.2\nG1 X10 Y10\nM73 P0 R10\n"
        "; PAUSE_PRINTING\n"
        ";LAYER_CHANGE\n;Z:0.4\nG1 X20 Y20\nM73 P1 R7\n"
    )
    package = tmp_path / "m73.3mf"
    _write_gcode_3mf(package, gcode)

    payload = _build_layer_payload(package)

    assert payload["layer_actions"] == [
        {"layer_index": 1, "type": "pause", "extruder": None, "color": None}
    ]
    assert payload["layer_meta"][0]["actions"] == [
        {"type": "pause", "extruder": None, "color": None}
    ]
    assert payload["layer_meta"][1]["actions"] == []

    times = [meta["time_s"] for meta in payload["layer_meta"]]
    cums = [meta["cum_time_s"] for meta in payload["layer_meta"]]
    assert times[0] == pytest.approx(180.0)  # (10-7)*60
    assert cums[1] == pytest.approx(sum(times))
    assert all(meta["time_estimated"] is False for meta in payload["layer_meta"])


def test_payload_multi_plate_header_total_not_used_for_all_plates(tmp_path) -> None:
    """合盘产物头部仍是首盘头部：多盘时不拿首盘总量线性均摊全文件。"""
    gcode = (
        "; HEADER_BLOCK_START\n"
        "; total estimated time: 1h 0m 0s\n"
        "; HEADER_BLOCK_END\n"
        ";LAYER_CHANGE\n;Z:0.2\nG1 X10 Y10\n"
        ";start change plate\nM117 Plate 2/2\n"
        ";LAYER_CHANGE\n;Z:0.4\nG1 X20 Y20\n"
    )
    package = tmp_path / "merged.3mf"
    _write_gcode_3mf(package, gcode)

    payload = _build_layer_payload(package)

    assert payload["plate_count"] == 2
    # 没有可信总量也没有 M73：每层耗时为 None，而不是错误的首盘均摊值
    assert all(meta["time_s"] is None for meta in payload["layer_meta"])
    assert all(meta["time_estimated"] is True for meta in payload["layer_meta"])


def test_payload_plate_markers_without_layers(tmp_path) -> None:
    """没有可解析层时 plate_count 为 0，边界字段为空。"""
    package = tmp_path / "empty.3mf"
    _write_gcode_3mf(package, ";start change plate\nM117 Plate 2/2\n")

    payload = _build_layer_payload(package)

    assert payload["count"] == 0
    assert payload["plate_count"] == 0
    assert payload["plate_start_layers"] == []
    assert payload["plate_changes"] == []
    assert payload["layer_meta"] == []
    assert payload["bbox"] is None


# --------------------------------------------------------------------- 真实样例
@pytest.mark.skipif(
    not os.path.isfile(_REAL_SLICE),
    reason="外层真实样例不存在",
)
def test_real_sample_layer_count_matches_header_and_m73_times() -> None:
    """真实 Bambu 切片：注释切层层数与头部一致，M73 耗时对齐头部总量。"""
    from app.threemf import parse_gcode_header

    with zipfile.ZipFile(_REAL_SLICE) as archive:
        gcode = archive.read("Metadata/plate_1.gcode").decode("utf-8", "replace")
        header = parse_gcode_header(archive, 1, member="Metadata/plate_1.gcode")

    index, events = LayerIndex.build_with_events(gcode)

    # 基线回归验证：修复前误走 Z 降级，只能切出 126 层
    assert index.mode == MODE_LAYER_CHANGE
    assert index.len == header.total_layers == 175
    assert plate_starts(events, index.len) == [(1, None)]

    times, estimated = compute_layer_times(
        index.len, events.m73_remaining_min, header.total_estimated_time_seconds
    )
    assert estimated is False
    # R 逐层取整仍有少量偏差，但不应超过头部总量的 2%
    assert sum(times) == pytest.approx(header.total_estimated_time_seconds, rel=0.02)


@pytest.mark.skipif(
    not os.path.isfile(_REAL_SWAP_TEST),
    reason="外层真实样例不存在",
)
def test_real_sample_swap_test_file_detects_plate_markers() -> None:
    """厂商多盘换盘测试文件：``;开始换盘`` 标记被全部识别（无 M117，盘号留空）。"""
    with zipfile.ZipFile(_REAL_SWAP_TEST) as archive:
        gcode = archive.read("Metadata/plate_1.gcode").decode("utf-8", "replace")

    _, events = LayerIndex.build_with_events(gcode)

    # 该文件实际包含 8 个换盘块
    assert len(events.plate_changes) == 8
    assert all(record.plate_index is None for record in events.plate_changes)
    # 厂商文件没有切层注释，层索引走 Z 降级
    assert LayerIndex.build(gcode).mode == MODE_Z
