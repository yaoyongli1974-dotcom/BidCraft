"""最终交付候选表（v0.35.3 P1-02）：final_deliveries。

一次 ``purpose=final`` 交付一行：不可变候选 → 独立质检 → 最终门禁 → 原子发布。
唯一约束：``(project_id, active_key)``（同一项目同时只允许一条进行中的最终
交付，active_key 仅非终态为 'active'）与 ``(project_id, version)``（交付版本
不重复）。全部列可空默认，历史数据无影响；downgrade 只删本表。

幂等：``create_all`` 已建表时 upgrade 为空操作（inspect 判存）；SQLite 与
PostgreSQL 通用。Revision ID: 0032_final_deliveries（Revises: 0031_anonymization_fk_integrity）。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "0032_final_deliveries"
down_revision = "0031_anonymization_fk_integrity"
branch_labels = None
depends_on = None

TABLE = "final_deliveries"


def _tables(bind) -> set[str]:
    return set(inspect(bind).get_table_names())


def upgrade() -> None:
    bind = op.get_bind()
    if TABLE in _tables(bind):
        return
    op.create_table(
        TABLE,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(36),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("status", sa.String(20), nullable=False, server_default="generating"),
        sa.Column("file_format", sa.String(12), nullable=False, server_default="docx"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("active_key", sa.String(12), nullable=True),
        sa.Column("filename", sa.String(255), nullable=False, server_default=""),
        sa.Column("sha256", sa.String(64), nullable=False, server_default=""),
        sa.Column("size", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("candidate_path", sa.String(500), nullable=False, server_default=""),
        sa.Column("published_path", sa.String(500), nullable=False, server_default=""),
        sa.Column("published_sha256", sa.String(64), nullable=False, server_default=""),
        sa.Column(
            "artifact_id",
            sa.String(36),
            sa.ForeignKey("delivery_artifacts.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "quality_report_id",
            sa.String(36),
            sa.ForeignKey("quality_reports.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "qa_check_id",
            sa.String(36),
            sa.ForeignKey("delivery_qa_checks.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("anonymization_sha256", sa.String(64), nullable=True),
        sa.Column("forced", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("force_reason", sa.Text(), nullable=False, server_default=""),
        sa.Column("rejection_reason", sa.Text(), nullable=False, server_default=""),
        sa.Column("actor", sa.String(80), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("approved_at", sa.DateTime(), nullable=True),
        sa.Column("published_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("project_id", "active_key", name="uq_final_delivery_active"),
        sa.UniqueConstraint("project_id", "version", name="uq_final_delivery_version"),
    )
    op.create_index(
        "ix_final_deliveries_project_status", TABLE, ["project_id", "status"]
    )
    op.create_index("ix_final_deliveries_project_id", TABLE, ["project_id"])


def downgrade() -> None:
    bind = op.get_bind()
    if TABLE not in _tables(bind):
        return
    op.drop_index("ix_final_deliveries_project_status", table_name=TABLE)
    op.drop_index("ix_final_deliveries_project_id", table_name=TABLE)
    op.drop_table(TABLE)
