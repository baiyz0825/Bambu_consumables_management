"""Bambu Studio 3MF 的只读领域模型。

命名约定与 :mod:`app.plate_merger.models` 一致：全部使用 **frozen dataclass**，
只承载解析结果，不含业务逻辑；后续任务（层索引 T2-2、耗材用量 T2-3、
真实几何渲染 T3-2、风险检查 T4-4）都在这些模型之上工作。

通用原则：

1. 字段带中文 docstring 说明来源与语义；
2. Bambu 各版本字段可能缺失 —— 缺失一律 ``None`` / 空元组，**不臆造默认值**；
3. 数值能转则转（``used_m`` 等），转不了的保留原始字符串（见 ``raw_*`` 字段）；
4. 枚举类取值（如 ``LayerAction.type``）保留**原始字符串**，不解读 ——
   不同资料对取值含义的解释存在冲突，待真实文件样本确认后再引入枚举。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

#: 3MF 核心命名空间（3dmodel.model / object_N.model）
NS_CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
#: Bambu 扩展命名空间
NS_BAMBU = "http://schemas.bambulab.com/package/2021"
#: 生产扩展命名空间（component 的 p:path 引用）
NS_PRODUCTION = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"


@dataclass(frozen=True)
class MeshData:
    """网格几何：顶点与三角形索引。

    来源：``<mesh><vertices><vertex x y z/>`` 与 ``<mesh><triangles><triangle v1 v2 v3/>``。
    """

    #: 顶点列表，每个元素为 (x, y, z)，单位与模型 unit 一致（通常毫米）
    vertices: tuple[tuple[float, float, float], ...] = ()
    #: 三角形列表，每个元素为 (v1, v2, v3) —— 指向 vertices 的 0-based 索引
    triangles: tuple[tuple[int, int, int], ...] = ()


@dataclass(frozen=True)
class Part:
    """对象内的几何部件。

    对应 ``3D/Objects/object_N.model`` 中一个带 ``<mesh>`` 的 ``<object>``；
    一个 ModelObject 可通过 ``<component>`` 引用多个 Part。
    """

    #: 部件在子模型文件内的 object id
    object_id: int | None = None
    #: 部件名称（``<object name=...>``，可能为空）
    name: str | None = None
    #: 所在包内成员名，如 ``3D/Objects/object_1.model``
    source_member: str | None = None
    #: 几何数据；无 mesh 时为 None
    mesh: MeshData | None = None
    #: 部件级 extruder（1-based）；该版本文件未必提供
    extruder: int | None = None
    #: ``<object>`` 上未识别的其它属性原样保留
    raw_attributes: dict[str, str] = field(default_factory=dict)
    #: 子模型文件内的 ``<metadata>`` 键值原样保留
    raw_metadata: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ComponentRef:
    """对象对子模型的引用（``<component p:path="/Objects/object_1.model" .../>``）。"""

    #: 引用的包内成员名（已规范化为 ``3D/Objects/...`` 路径形态）
    path: str
    #: 被引用子模型内的 object id（``objectid`` 属性）
    object_id: int | None = None
    #: component 级变换（12 个数，4x3 行优先）；缺失或无法解析时为 None
    transform: tuple[float, ...] | None = None


@dataclass(frozen=True)
class ModelObject:
    """主模型 ``3D/3dmodel.model`` ``<resources>`` 中的一个 ``<object>``。

    Bambu Studio 约定：每盘一个顶层 object，内含若干 ``<component>``
    分别指向 ``3D/Objects/object_N.model`` 的具体几何。
    """

    #: object id（``<build><item objectid=...>`` 通过它引用）
    object_id: int
    #: 对象名称（部分版本写入 ``name`` 属性；可能为 None）
    name: str | None = None
    #: 3MF 对象类型（``type`` 属性，如 "model"）；可能为 None
    type: str | None = None
    #: 对象级 extruder（1-based）；仅部分文件提供
    extruder: int | None = None
    #: 对象自身直接携带的网格（少见；Bambu 常规是 component 引用）
    mesh: MeshData | None = None
    #: 对子模型 / 其它对象的 ``<component>`` 引用
    components: tuple[ComponentRef, ...] = ()
    #: 未识别属性原样保留
    raw_attributes: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class BuildItem:
    """``<build><item .../>``：一次放置。

    注意：Bambu Studio 约定 item 顺序与盘序一致（第 i 个 item ≈ 第 i 盘），
    但规范本身不保证 —— 归属判定留给调用方（见 :class:`Plate` 的注释）。
    """

    #: 引用的主模型 object id
    object_id: int
    #: 4x3 行优先变换矩阵（12 个数，先线性后平移）；缺失或无法解析时为 None
    transform: tuple[float, ...] | None = None
    #: 原始 transform 字符串（解析失败时用于排查）
    transform_raw: str | None = None
    #: 打印序列标记（如 "by object"）；缺失时为 None
    print_sequence: str | None = None
    #: 未识别属性原样保留
    raw_attributes: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Filament:
    """全局耗材定义（由 ``project_settings.config`` 的耗材数组按槽位对齐派生）。"""

    #: 槽位号（1-based，对应数组下标 + 1）
    slot: int
    #: 颜色（``filament_colour[N]``，如 "#F6DA5A"）
    colour: str | None = None
    #: 材料类型（``filament_type[N]``，如 "PETG"）
    type: str | None = None
    #: 密度（``filament_density[N]``，g/cm^3；原始字符串）
    density: str | None = None
    #: 直径（``filament_diameter[N]``，mm；原始字符串）
    diameter: str | None = None
    #: 耗材 ID / tray 信息（``filament_ids[N]``；缺失时为 None）
    tray_id: str | None = None


@dataclass(frozen=True)
class FilamentUsage:
    """单盘切片后的耗材用量（``slice_info.config`` 的 ``<filament .../>``）。"""

    #: slice_info 内的 ``id`` 属性（槽位编号；与全局槽位的对应关系保留原样，不做换算）
    filament_id: int | None = None
    #: 耗材索引（``tray_info_idx``，如 "P25570cf"）
    tray_info_idx: str | None = None
    #: 材料类型（如 "PETG"）
    type: str | None = None
    #: 颜色（如 "#F6DA5A"）
    color: str | None = None
    #: 用量长度（mm）
    used_m: float | None = None
    #: 用量重量（g）
    used_g: float | None = None
    #: 是否用于模型本体
    used_for_object: bool | None = None
    #: 是否用于支撑
    used_for_support: bool | None = None
    #: 未识别属性原样保留
    raw_attributes: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class SliceObject:
    """slice_info 中登记的单个对象（``<object identify_id name skipped/>``）。"""

    #: Bambu 的 identify_id（切片器内部对象标识）
    identify_id: str | None = None
    #: 对象名称
    name: str | None = None
    #: 是否被跳过（不打印）
    skipped: bool | None = None


@dataclass(frozen=True)
class SliceWarning:
    """切片警告（``<warning msg level error_code/>``）。"""

    #: 警告标识（如 "bed_temperature_too_high_than_filament"）
    msg: str | None = None
    #: 级别（原始字符串）
    level: str | None = None
    #: 错误码（如 "1000C001"）
    error_code: str | None = None


@dataclass(frozen=True)
class SliceInfo:
    """单盘的切片结果元数据（``Metadata/slice_info.config`` 的一个 ``<plate>``）。"""

    #: 盘号（``<metadata key="index">``）
    plate_index: int | None = None
    #: 预计打印总时长（秒，``prediction``）
    prediction_seconds: float | None = None
    #: 预计耗材总重量（g，``weight``）
    weight_g: float | None = None
    #: 首层打印时长（秒，``first_layer_time``）
    first_layer_time_seconds: float | None = None
    #: 是否为「外部」标记（``outside``）
    outside: bool | None = None
    #: 是否使用了支撑（``support_used``）
    support_used: bool | None = None
    #: 暂停次数（``pause_count``；部分版本不写此键，缺失为 None）
    pause_count: int | None = None
    #: 打印机型号（``printer_model_id``）
    printer_model: str | None = None
    #: 喷嘴直径串（``nozzle_diameters``，可能多个，原样保留）
    nozzle_diameters: str | None = None
    #: 对象清单
    objects: tuple[SliceObject, ...] = ()
    #: 耗材用量清单
    filaments: tuple[FilamentUsage, ...] = ()
    #: 切片警告
    warnings: tuple[SliceWarning, ...] = ()
    #: 其余 ``<metadata key value>`` 原样保留（新版本会新增字段）
    raw_metadata: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class LayerAction:
    """单层动作（``Metadata/custom_gcode_per_layer.xml`` 的一个 ``<layer .../>``）。

    ``type`` 枚举说明：不同资料对取值含义的解释存在冲突（如
    "pause" / " filament_change" / "toolchange" 等具体集合未有权威定义），
    这里**只保留原始字符串**，枚举待按真实文件确认后再引入。
    """

    #: 所属盘号；该文件按盘分节（``<plate index=...>``），无法归属时为 None
    plate_index: int | None = None
    #: 层顶 Z 高度（mm，``top_z``）
    top_z: float | None = None
    #: 动作类型的**原始值**（枚举含义待确认，不做解读）
    type: str | None = None
    #: 该层动作使用的 extruder（1-based，``extruder``）
    extruder: int | None = None
    #: 颜色（``color``）
    color: str | None = None
    #: 附加标记（``extra``，含义待确认）
    extra: str | None = None
    #: 注入的 G-code 原文（``gcode``，通常为多行转义文本）
    gcode: str | None = None


@dataclass(frozen=True)
class GcodeHeader:
    """盘 G-code 头部（``Metadata/plate_N.gcode`` 的 HEADER_BLOCK + CONFIG_BLOCK）。"""

    #: 所属盘号 N
    plate_index: int
    #: 模型打印时长（秒；``model printing time``）
    model_printing_time_seconds: float | None = None
    #: 总预估时长（秒；``total estimated time``，含换料等）
    total_estimated_time_seconds: float | None = None
    #: 总层数（``total layer number``）
    total_layers: int | None = None
    #: 总耗材长度（mm，``total filament length [mm]``）
    total_filament_length_mm: float | None = None
    #: 总耗材体积（cm^3，``total filament volume [cm^3]``）
    total_filament_volume_cm3: float | None = None
    #: 总耗材重量（g，``total filament weight [g]``）
    total_filament_weight_g: float | None = None
    #: 模型最大 Z 高度（mm，``max_z_height``）
    max_z_height: float | None = None
    #: 使用的槽位列表（``filament: 1,2``；空则 None）
    filament_ids: tuple[int, ...] | None = None
    #: 层高（CONFIG_BLOCK 的 ``layer_height``）
    layer_height: float | None = None
    #: 喷嘴直径（CONFIG_BLOCK 的 ``nozzle_diameter``；原始字符串）
    nozzle_diameter: str | None = None
    #: 打印机型号（CONFIG_BLOCK 的 ``printer_model``）
    printer_model: str | None = None


@dataclass(frozen=True)
class Plate:
    """一个打印盘。

    ``<build><item>`` 与盘的归属：Bambu Studio 常规是「每盘一个顶层 item、
    顺序一致」，但 3MF 规范不保证。因此这里**只在 item 数与盘数一致时**
    按顺序关联到 :attr:`object_ids`，否则留空 —— 不臆造归属。
    """

    #: 盘号（1-based，来自 model_settings 的 ``plater_id`` / slice_info 的 ``index``）
    index: int
    #: 盘名称（``plater_name``，可能为空串 → None）
    name: str | None = None
    #: 是否锁定（``locked``）
    locked: bool | None = None
    #: 盘 G-code 成员名（``gcode_file``，如 "Metadata/plate_1.gcode"；未切片为 None）
    gcode_file: str | None = None
    #: 缩略图成员名（``thumbnail_file``）
    thumbnail_file: str | None = None
    #: 无光照缩略图成员名（``thumbnail_no_light_file``）
    thumbnail_no_light_file: str | None = None
    #: 顶视图成员名（``top_file``）
    top_file: str | None = None
    #: 拾取图成员名（``pick_file``）
    pick_file: str | None = None
    #: 摆放包围盒成员名（``pattern_bbox_file``，如 "Metadata/plate_1.json"）
    pattern_bbox_file: str | None = None
    #: 归属此盘的主模型 object id（仅在 item 数与盘数一致时按顺序填充，否则为空）
    object_ids: tuple[int, ...] = ()
    #: 切片信息；未切片项目为 None
    slice_info: SliceInfo | None = None
    #: 盘 G-code 头部；G-code 成员不存在（未切片）时为 None
    gcode_header: GcodeHeader | None = None
    #: 本盘的层动作（custom_gcode_per_layer；该文件缺失时为空）
    layer_actions: tuple[LayerAction, ...] = ()
    #: model_settings 中本盘其余 ``<metadata key value>`` 原样保留
    raw_metadata: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ThreeMFProject:
    """一个 Bambu Studio 3MF 工程的完整只读视图。"""

    #: 源文件路径
    path: Path
    #: 生成应用（``<metadata name="Application">``，如 "BambuStudio-02.05.03.61"）
    application: str | None = None
    #: 标题（``<metadata name="Title">``）
    title: str | None = None
    #: 创建日期（``<metadata name="CreationDate">``，原样字符串）
    creation_date: str | None = None
    #: 模型单位（``<model unit=...>``，通常 "millimeter"）
    unit: str | None = None
    #: 盘列表（来自 model_settings.config；该文件缺失时为空）
    plates: tuple[Plate, ...] = ()
    #: 主模型对象树（3dmodel.model 的 ``<resources>``）
    objects: tuple[ModelObject, ...] = ()
    #: 放置项（``<build><item>``）
    build_items: tuple[BuildItem, ...] = ()
    #: 全部几何部件（来自 3D/Objects/*.model，含直接内嵌 mesh 的对象）
    parts: tuple[Part, ...] = ()
    #: 项目设置扁平 JSON（project_settings.config；缺失/损坏时为空 dict）
    project_settings: dict[str, str] = field(default_factory=dict)
    #: 全局耗材定义（由 project_settings 派生）
    filaments: tuple[Filament, ...] = ()

    # ------------------------------------------------------------ 便捷视图
    @property
    def layer_height(self) -> float | None:
        """层高（project_settings 的 ``layer_height``，原始字符串转 float）。"""
        return _to_float(self.project_settings.get("layer_height"))

    @property
    def nozzle_diameter(self) -> str | None:
        """喷嘴直径（project_settings 的 ``nozzle_diameter``，原样字符串）。"""
        return self.project_settings.get("nozzle_diameter")

    @property
    def printer_model(self) -> str | None:
        """打印机型号（project_settings 的 ``printer_model``）。"""
        return self.project_settings.get("printer_model")

    @property
    def filament_colours(self) -> tuple[str | None, ...]:
        """全部槽位的颜色（含 None 占位，顺序 = 槽位顺序）。"""
        return tuple(item.colour for item in self.filaments)

    @property
    def filament_types(self) -> tuple[str | None, ...]:
        """全部槽位的材料类型（含 None 占位，顺序 = 槽位顺序）。"""
        return tuple(item.type for item in self.filaments)


def _to_float(value: str | None) -> float | None:
    """宽松转 float；失败返回 None（不抛异常，坏值不该让整个解析挂掉）。"""
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        return None
