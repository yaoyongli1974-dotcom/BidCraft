"""企业智能模板中心（P1-02）：bid_templates / bid_template_versions 两张新表。

``create_all`` 可能已按当前模型建出表，故 upgrade/downgrade 全部用
``inspect`` 判存，重复执行为空操作；SQLite 与 PostgreSQL 通用（无方言
专属 DDL）。downgrade 只删除本次新增的两张表（级联由数据库外键约束承担）。

Revision ID: 0027_template_center
Revises: 0026_delivery_quality
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "0027_template_center"
down_revision = "0026_delivery_quality"
branch_labels = None
depends_on = None

TEMPLATES_TABLE = "bid_templates"
VERSIONS_TABLE = "bid_template_versions"

TEMPLATES_INDEXES: tuple[tuple[str, tuple[str, ...], bool], ...] = (
    ("ix_bid_templates_owner_id", ("owner_id",), False),
    ("ix_bid_templates_review_status", ("review_status",), False),
    ("ix_bid_templates_scope_owner", ("scope", "owner_id"), False),
    ("ix_bid_templates_enterprise", ("enterprise_id",), False),
)
VERSIONS_INDEXES: tuple[tuple[str, tuple[str, ...], bool], ...] = (
    ("ix_template_versions_template_id", ("template_id",), False),
    ("ix_template_versions_template_created", ("template_id", "created_at"), False),
)
VERSIONS_UNIQUE = "uq_template_version"


def _tables(bind) -> set[str]:
    return set(inspect(bind).get_table_names())


def _indexes(bind, table: str) -> set[str]:
    if table not in _tables(bind):
        return set()
    return {
        item["name"]
        for item in inspect(bind).get_indexes(table)
        if item.get("name")
    }


def _uniques(bind, table: str) -> set[str]:
    if table not in _tables(bind):
        return set()
    return {
        item["name"]
        for item in inspect(bind).get_unique_constraints(table)
        if item.get("name")
    }


def upgrade() -> None:
    bind = op.get_bind()
    tables = _tables(bind)
    if TEMPLATES_TABLE not in tables:
        op.create_table(
            TEMPLATES_TABLE,
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("name", sa.String(120), nullable=False),
            sa.Column("scope", sa.String(16), nullable=False, server_default="personal"),
            sa.Column("enterprise_id", sa.String(36), nullable=True),
            sa.Column("owner_id", sa.String(36), nullable=False),
            sa.Column("industry", sa.String(40), nullable=False, server_default=""),
            sa.Column("category", sa.String(80), nullable=False, server_default=""),
            sa.Column("tender_type", sa.String(40), nullable=False, server_default=""),
            sa.Column("region", sa.String(80), nullable=False, server_default=""),
            sa.Column("scoring_method", sa.String(80), nullable=False, server_default=""),
            sa.Column("source", sa.String(24), nullable=False, server_default="upload"),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("created_by", sa.String(80), nullable=False, server_default=""),
            sa.Column("review_status", sa.String(16), nullable=False, server_default="draft"),
            sa.Column("applicable_scope", sa.String(255), nullable=False, server_default=""),
            sa.Column("use_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("file_sha256", sa.String(64), nullable=False, server_default=""),
            sa.Column("stored_path", sa.String(1000), nullable=False, server_default=""),
            sa.Column("filename", sa.String(255), nullable=False, server_default=""),
            sa.Column("size", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("parent_id", sa.String(36), nullable=True),
            sa.Column("meta", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(
                ["enterprise_id"], ["enterprises.id"], ondelete="CASCADE"
            ),
            sa.ForeignKeyConstraint(["owner_id"], ["users.id"]),
        )
    if VERSIONS_TABLE not in tables:
        op.create_table(
            VERSIONS_TABLE,
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("template_id", sa.String(36), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("file_path", sa.String(1000), nullable=False, server_default=""),
            sa.Column("file_sha256", sa.String(64), nullable=False, server_default=""),
            sa.Column("filename", sa.String(255), nullable=False, server_default=""),
            sa.Column("size", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("meta", sa.JSON(), nullable=True),
            sa.Column("created_by", sa.String(80), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("note", sa.String(255), nullable=False, server_default=""),
            sa.ForeignKeyConstraint(
                ["template_id"],
                [f"{TEMPLATES_TABLE}.id"],
                ondelete="CASCADE",
            ),
            sa.UniqueConstraint("template_id", "version", name=VERSIONS_UNIQUE),
        )
    existing = _indexes(bind, TEMPLATES_TABLE)
    for name, columns, unique in TEMPLATES_INDEXES:
        if name not in existing:
            op.create_index(name, TEMPLATES_TABLE, list(columns), unique=unique)
    existing = _indexes(bind, VERSIONS_TABLE)
    for name, columns, unique in VERSIONS_INDEXES:
        if name not in existing:
            op.create_index(name, VERSIONS_TABLE, list(columns), unique=unique)


def downgrade() -> None:
    """删除模板中心两张表；模板物理文件由调用方在应用层清理，历史审计保留。"""

    bind = op.get_bind()
    tables = _tables(bind)
    if VERSIONS_TABLE in tables:
        existing_uniques = _uniques(bind, VERSIONS_TABLE)
        if VERSIONS_UNIQUE in existing_uniques:
            # SQLite 历史库上唯一约束通常随表删除，这里仅当显式存在才移除。
            try:
                op.drop_constraint(VERSIONS_UNIQUE, VERSIONS_TABLE, type_="unique")
            except Exception:  # noqa: BLE001, S110 - SQLite 无独立约束对象时忽略
                pass
        existing = _indexes(bind, VERSIONS_TABLE)
        for name, _columns, _unique in reversed(VERSIONS_INDEXES):
            if name in existing:
                op.drop_index(name, table_name=VERSIONS_TABLE)
        op.drop_table(VERSIONS_TABLE)
    if TEMPLATES_TABLE in tables:
        existing = _indexes(bind, TEMPLATES_TABLE)
        for name, _columns, _unique in reversed(TEMPLATES_INDEXES):
            if name in existing:
                op.drop_index(name, table_name=TEMPLATES_TABLE)
        op.drop_table(TEMPLATES_TABLE)
