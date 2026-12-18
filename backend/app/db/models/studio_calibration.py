"""Bambu Studio 校准结果写回记录（T7-4）。

每次通过 ``POST /studio/calibrations/write`` 把校准结果（喷嘴温度、流量
系数、压力提前量等）写回 Studio 耗材预设时登记一条记录：

- ``before_json`` / ``after_json``：写回前后各字段的标量值（便于审计与展示）；
- ``backup_file``：写回前强制生成的备份文件名（回滚依据）；
- ``rolled_back_at`` / ``rollback_snapshot_file``：回滚完成时间与回滚前自动
  生成的快照（即回滚操作也可以再次恢复）。

预设正文本身仍完全由 Studio 的 JSON 文件承载，本表只做应用侧审计，
不替代备份文件。
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import JSON, Float, Index, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import text

from app.db.base import Base
from app.db.types import UTCDateTime


class StudioCalibration(Base):
    __tablename__ = "studio_calibrations"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(), primary_key=True, default=uuid.uuid4)

    category: Mapped[str] = mapped_column(Text, nullable=False, default="filament")
    preset_name: Mapped[str] = mapped_column(Text, nullable=False)
    preset_file: Mapped[str] = mapped_column(Text, nullable=False)

    #: temperature / flow / pressure_advance / combined / other
    calibration_type: Mapped[str] = mapped_column(Text, nullable=False, default="other")
    before_json: Mapped[dict] = mapped_column(JSON, nullable=False, server_default=text("'{}'"))
    after_json: Mapped[dict] = mapped_column(JSON, nullable=False, server_default=text("'{}'"))

    backup_file: Mapped[str] = mapped_column(Text, nullable=False)
    preset_mtime: Mapped[float | None] = mapped_column(Float, nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)

    rolled_back_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    rollback_snapshot_file: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=datetime.utcnow)


Index(
    "ix_studio_calibrations_preset",
    StudioCalibration.category,
    StudioCalibration.preset_name,
)
Index("ix_studio_calibrations_created_at", StudioCalibration.created_at)
