"""文档脱敏（P0-01）：anonymization_jobs / anonymization_findings 两张新表。

``create_all`` 可能已按当前模型建出表，故 upgrade/downgrade 全部用
``inspect`` 判存，重复执行为空操作；SQLite 与 PostgreSQL 通用（无方言
专属 DDL）。downgrade 只删除本次新增的两张表。

Revision ID: 0025_anonymization
Revises: 0024_personnel_cert_fields
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "0025_anonymization"
down_revision = "0024_personnel_cert_fields"
branch_labels = None
depends_on = None

JOBS_TABLE = "anonymization_jobs"
FINDINGS_TABLE = "anonymization_findings"

JOBS_COLUMNS = (
    sa.Column("id", sa.String(36), primary_key=True),
    sa.Column(
        "project_id",
        sa.String(36),
        sa.ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    sa.Column("source_kind", sa.String(20), nullable=False, server_default="upload"),
    sa.Column("source_file_id", sa.String(36), nullable=False, server_default=""),
    sa.Column("source_filename", sa.String(255), nullable=False, server_default=""),
    sa.Column("source_stored_path", sa.String(1000), nullable=False, server_default=""),
    sa.Column("source_sha256", sa.String(64), nullable=False, server_default=""),
    sa.Column("source_size", sa.Integer(), nullable=False, server_default="0"),
    sa.Column("status", sa.String(20), nullable=False, server_default="queued", index=True),
    sa.Column("message", sa.Text(), nullable=False),
    sa.Column("findings", sa.JSON(), nullable=True),
    sa.Column("counts", sa.JSON(), nullable=True),
    sa.Column("unchecked", sa.JSON(), nullable=True),
    sa.Column("rules_version", sa.String(40), nullable=False, server_default=""),
    sa.Column("custom_terms", sa.JSON(), nullable=True),
    sa.Column("sanitized_stored_path", sa.String(1000), nullable=False, server_default=""),
    sa.Column("sanitized_filename", sa.String(255), nullable=False, server_default=""),
    sa.Column("sanitized_sha256", sa.String(64), nullable=False, server_default=""),
    sa.Column("residual", sa.JSON(), nullable=True),
    sa.Column("validation", sa.JSON(), nullable=True),
    sa.Column("report", sa.JSON(), nullable=True),
    sa.Column("report_markdown", sa.Text(), nullable=False),
    sa.Column("passed", sa.Boolean(), nullable=False, server_default=sa.false()),
    sa.Column("created_by", sa.String(80), nullable=False, server_default=""),
    sa.Column("applied_by", sa.String(80), nullable=False, server_default=""),
    sa.Column("applied_at", sa.DateTime(), nullable=True),
    sa.Column("created_at", sa.DateTime(), nullable=True),
    sa.Column("updated_at", sa.DateTime(), nullable=True),
)

FINDING_COLUMNS = (
    sa.Column("id", sa.String(36), primary_key=True),
    sa.Column(
        "job_id",
        sa.String(36),
        sa.ForeignKey("anonymization_jobs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    sa.Column(
        "project_id",
        sa.String(36),
        sa.ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    ),
    sa.Column("finding_id", sa.String(40), nullable=False, server_default=""),
    sa.Column("category", sa.String(40), nullable=False, server_default=""),
    sa.Column("risk", sa.String(12), nullable=False, server_default="medium"),
    sa.Column("action", sa.String(16), nullable=False, server_default="replace"),
    sa.Column("matched_text", sa.Text(), nullable=False),
    sa.Column("placeholder", sa.String(120), nullable=False, server_default=""),
    sa.Column("location", sa.String(255), nullable=False, server_default=""),
    sa.Column("occurrences", sa.Integer(), nullable=False, server_default="1"),
    sa.Column("rule_label", sa.String(120), nullable=False, server_default=""),
    sa.Column("context", sa.Text(), nullable=False),
    sa.Column("verdict", sa.String(16), nullable=False, server_default="pending", index=True),
    sa.Column("note", sa.Text(), nullable=False),
    sa.Column("confirmed_by", sa.String(80), nullable=True),
    sa.Column("confirmed_at", sa.DateTime(), nullable=True),
    sa.Column("created_at", sa.DateTime(), nullable=True),
)

JOBS_INDEXES = (
    ("ix_anonymization_jobs_project_status", ["project_id", "status"]),
)
FINDING_INDEXES = (
    ("ix_anonymization_findings_job_risk", ["job_id", "risk"]),
)


def _tables(bind) -> set[str]:
    return set(inspect(bind).get_table_names())


def _columns(bind, table: str) -> set[str]:
    if table not in _tables(bind):
        return set()
    return {column["name"] for column in inspect(bind).get_columns(table)}


def _indexes(bind, table: str) -> set[str]:
    if table not in _tables(bind):
        return set()
    return {
        item["name"]
        for item in inspect(bind).get_indexes(table)
        if item.get("name")
    }


def _reorder(columns: tuple[sa.Column, ...]) -> list[sa.Column]:
    """创建不绑定的列副本，避免修改/复用模块级 Column 对象。"""

    cloned: list[sa.Column] = []
    for column in columns:
        # 复用列对象会导致同一个 Column 被多次 attach 到不同 Table（SQLAlchemy 1.4+
        # 废弃 Column.copy）。改用 _copy() 克隆列并保留外键目标，保持与 ORM 一致。
        copy = column._copy()  # noqa: SLF001 - 迁移脚本内部使用官方克隆实现
        for fk in column.foreign_keys:
            copy.append_foreign_key(
                sa.ForeignKey(
                    fk.target_fullname,
                    name=fk.name,
                    ondelete=fk.ondelete,
                    onupdate=fk.onupdate,
                )
            )
        cloned.append(copy)
    return cloned


def upgrade() -> None:
    bind = op.get_bind()
    tables = _tables(bind)
    if JOBS_TABLE not in tables:
        op.create_table(JOBS_TABLE, *_reorder(JOBS_COLUMNS))
        for name, columns in JOBS_INDEXES:
            if name not in _indexes(bind, JOBS_TABLE):
                op.create_index(name, JOBS_TABLE, list(columns))
    if FINDINGS_TABLE not in tables:
        op.create_table(FINDINGS_TABLE, *_reorder(FINDING_COLUMNS))
        for name, columns in FINDING_INDEXES:
            if name not in _indexes(bind, FINDINGS_TABLE):
                op.create_index(name, FINDINGS_TABLE, list(columns))


def downgrade() -> None:
    bind = op.get_bind()
    # 先删子表再删主表，避免遗留外键引用。
    if FINDINGS_TABLE in _tables(bind):
        for name, _columns_ in reversed(FINDING_INDEXES):
            if name in _indexes(bind, FINDINGS_TABLE):
                op.drop_index(name, table_name=FINDINGS_TABLE)
        op.drop_table(FINDINGS_TABLE)
    if JOBS_TABLE in _tables(bind):
        for name, _columns_ in reversed(JOBS_INDEXES):
            if name in _indexes(bind, JOBS_TABLE):
                op.drop_index(name, table_name=JOBS_TABLE)
        op.drop_table(JOBS_TABLE)
