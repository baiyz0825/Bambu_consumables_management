"""统一 3MF 解析与领域模型（只读）。

用法::

    from app.threemf import parse, ThreeMFParseError

    try:
        project = parse("sample.3mf")
    except ThreeMFParseError as exc:
        ...

设计原则与 :mod:`app.plate_merger` 一致：标准库实现、只读、
失败抛工程内异常；领域模型见 :mod:`app.threemf.models`。
"""

from .errors import MalformedContentError, MissingMemberError, ThreeMFParseError
from .models import (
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
)
from .parser import parse, parse_gcode_header

__all__ = [
    "BuildItem",
    "ComponentRef",
    "Filament",
    "FilamentUsage",
    "GcodeHeader",
    "LayerAction",
    "MalformedContentError",
    "MeshData",
    "MissingMemberError",
    "ModelObject",
    "Part",
    "Plate",
    "SliceInfo",
    "SliceObject",
    "SliceWarning",
    "ThreeMFProject",
    "ThreeMFParseError",
    "parse",
    "parse_gcode_header",
]
