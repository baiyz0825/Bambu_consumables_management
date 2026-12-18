"""Bambu Studio 校准结果写回记录表

Revision ID: 0013_studio_calibrations
Revises: 0012_merged_artifacts
Create Date: 2026-12-19 16:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0013_studio_calibrations"
down_revision: Union[str, None] = "0012_merged_artifacts"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "studio_calibrations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("category", sa.Text(), nullable=False, server_default="filament"),
        sa.Column("preset_name", sa.Text(), nullable=False),
        sa.Column("preset_file", sa.Text(), nullable=False),
        sa.Column("calibration_type", sa.Text(), nullable=False, server_default="other"),
        sa.Column("before_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("after_json", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("backup_file", sa.Text(), nullable=False),
        sa.Column("preset_mtime", sa.Float(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("rolled_back_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rollback_snapshot_file", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_studio_calibrations_preset",
        "studio_calibrations",
        ["category", "preset_name"],
    )
    op.create_index(
        "ix_studio_calibrations_created_at",
        "studio_calibrations",
        ["created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_studio_calibrations_created_at", table_name="studio_calibrations")
    op.drop_index("ix_studio_calibrations_preset", table_name="studio_calibrations")
    op.drop_table("studio_calibrations")
