"""v0.35.0 P0-02：最终交付文件独立质检（delivery artifacts / checks / waivers）。

新增三张表 + ``quality_reports`` 四列（artifact_id / artifact_sha256 / source /
previous_report_id）。``create_all`` 可能已按当前模型建出表与列，因此
upgrade/downgrade 一律用 ``inspect`` 判存，重复执行为空操作；SQLite 与
PostgreSQL 双方言通用（无方言专属 DDL）。

``quality_reports`` 的历史行保持 NULL：读取端把 NULL 解释为项目过程质量报告，
不会被文件级质检报告串味。downgrade 只移除本次新增的表与列，不删既有报告。

Revision ID: 0026_delivery_quality
Revises: 0025_anonymization
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "0026_delivery_quality"
down_revision = "0025_anonymization"
branch_labels = None
depends_on = None

ARTIFACTS_TABLE = "delivery_artifacts"
CHECKS_TABLE = "delivery_qa_checks"
WAIVERS_TABLE = "delivery_qa_waivers"
REPORTS_TABLE = "quality_reports"

ARTIFACT_INDEXES = (("ix_delivery_artifacts_project_id", ["project_id"]),)
CHECK_INDEXES = (
    ("ix_delivery_qa_checks_project_id", ["project_id"]),
    ("ix_delivery_qa_checks_artifact_id", ["artifact_id"]),
)
WAIVER_INDEXES = (
    ("ix_delivery_qa_waivers_project_id", ["project_id"]),
    ("ix_delivery_qa_waivers_check_id", ["check_id"]),
)

# 与 models.DeliveryArtifact / DeliveryQaCheck / DeliveryQaWaiver 一一对应。
ARTIFACT_COLUMNS = (
    sa.Column("id", sa.String(36), primary_key=True),
    sa.Column("project_id", sa.String(36), nullable=False),
    sa.Column("filename", sa.String(255), nullable=False, server_default=""),
    sa.Column("stored_path", sa.String(500), nullable=False, server_default=""),
    sa.Column("sha256", sa.String(64), nullable=False, server_default=""),
    sa.Column("size", sa.Integer(), nullable=False, server_default="0"),
    sa.Column("file_format", sa.String(12), nullable=False, server_default="docx"),
    sa.Column("source_delivery_id", sa.String(36), nullable=True),
    sa.Column("uploaded_by", sa.String(80), nullable=False, server_default=""),
    sa.Column("created_at", sa.DateTime(), nullable=True),
)

CHECK_COLUMNS = (
    sa.Column("id", sa.String(36), primary_key=True),
    sa.Column("project_id", sa.String(36), nullable=False),
    sa.Column("artifact_id", sa.String(36), nullable=False),
    sa.Column("artifact_sha256", sa.String(64), nullable=False, server_default=""),
    sa.Column("status", sa.String(16), nullable=False, server_default="unchecked"),
    sa.Column("report_type", sa.String(20), nullable=False, server_default="full"),
    sa.Column("report_id", sa.String(36), nullable=True),
    sa.Column("error", sa.Text(), nullable=False),
    sa.Column("created_by", sa.String(80), nullable=False, server_default=""),
    sa.Column("created_at", sa.DateTime(), nullable=True),
    sa.Column("updated_at", sa.DateTime(), nullable=True),
)

WAIVER_COLUMNS = (
    sa.Column("id", sa.String(36), primary_key=True),
    sa.Column("project_id", sa.String(36), nullable=False),
    sa.Column("check_id", sa.String(36), nullable=False),
    sa.Column("reason", sa.Text(), nullable=False),
    sa.Column("waived_by", sa.String(80), nullable=False, server_default=""),
    sa.Column("waived_at", sa.DateTime(), nullable=True),
)

# quality_reports 的扩展列：全部可空，历史行保持 NULL（向后兼容）。
REPORT_COLUMNS = (
    sa.Column("artifact_id", sa.String(36), nullable=True),
    sa.Column("artifact_sha256", sa.String(64), nullable=True),
    sa.Column("source", sa.String(16), nullable=True),
    sa.Column("previous_report_id", sa.String(36), nullable=True),
)
REPORT_COLUMN_NAMES = tuple(column.name for column in REPORT_COLUMNS)


def _tables(bind) -> set[str]:
    return set(inspect(bind).get_table_names())


def _indexes(bind, table: str) -> set[str]:
    if table not in _tables(bind):
        return set()
    return {item["name"] for item in inspect(bind).get_indexes(table) if item.get("name")}


def _columns(bind, table: str) -> set[str]:
    if table not in _tables(bind):
        return set()
    return {column["name"] for column in inspect(bind).get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    tables = _tables(bind)
    if ARTIFACTS_TABLE not in tables:
        op.create_table(
            ARTIFACTS_TABLE,
            *ARTIFACT_COLUMNS,
            sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(
                ["source_delivery_id"], ["deliveries.id"], ondelete="SET NULL"
            ),
        )
    if CHECKS_TABLE not in tables:
        op.create_table(
            CHECKS_TABLE,
            *CHECK_COLUMNS,
            sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(
                ["artifact_id"], [f"{ARTIFACTS_TABLE}.id"], ondelete="CASCADE"
            ),
            sa.ForeignKeyConstraint(
                ["report_id"], [f"{REPORTS_TABLE}.id"], ondelete="SET NULL"
            ),
        )
    if WAIVERS_TABLE not in tables:
        op.create_table(
            WAIVERS_TABLE,
            *WAIVER_COLUMNS,
            sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(
                ["check_id"], [f"{CHECKS_TABLE}.id"], ondelete="CASCADE"
            ),
        )
    for table, indexes in (
        (ARTIFACTS_TABLE, ARTIFACT_INDEXES),
        (CHECKS_TABLE, CHECK_INDEXES),
        (WAIVERS_TABLE, WAIVER_INDEXES),
    ):
        existing = _indexes(bind, table)
        for name, columns in indexes:
            if name not in existing:
                op.create_index(name, table, columns)

    if REPORTS_TABLE in tables:
        existing = _columns(bind, REPORTS_TABLE)
        for column in REPORT_COLUMNS:
            if column.name not in existing:
                op.add_column(REPORTS_TABLE, column)


def downgrade() -> None:
    bind = op.get_bind()
    tables = _tables(bind)
    # 逆序：先删引用方（waivers → checks → artifacts），再删 quality_reports 扩展列。
    for table, indexes in (
        (WAIVERS_TABLE, WAIVER_INDEXES),
        (CHECKS_TABLE, CHECK_INDEXES),
        (ARTIFACTS_TABLE, ARTIFACT_INDEXES),
    ):
        if table not in tables:
            continue
        existing = _indexes(bind, table)
        for name, _columns_tuple in indexes:
            if name in existing:
                op.drop_index(name, table_name=table)
        op.drop_table(table)
    existing_columns = _columns(bind, REPORTS_TABLE)
    for name in reversed(REPORT_COLUMN_NAMES):
        if name in existing_columns:
            op.drop_column(REPORTS_TABLE, name)
