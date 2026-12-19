"""投标结果记录表（P1-05 经营数据分析）：bid_outcomes。

项目本身没有中标/未中标字段，未录入的结果**不得**被推断。本迁移新增一张
按项目唯一的结果表：result（won/lost/failed/cancelled）+ 结构化失标原因 +
合同金额 + 记录人/时间。``create_all`` 可能已按当前模型建出表与索引，
upgrade/downgrade 全部用 ``inspect`` 判存，重复执行为空操作；SQLite 与
PostgreSQL 双方言通用（无方言专属 DDL）。downgrade 只删除本次新增的表。

Revision ID: 0029_bid_outcomes
Revises: 0028_bid_workflow
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "0029_bid_outcomes"
down_revision = "0028_bid_workflow"
branch_labels = None
depends_on = None

TABLE = "bid_outcomes"

#: 与 models.BidOutcome 一一对应：文本列带空串/默认值，金额与企业维度可空。
#: 唯一性由索引 ``ix_bid_outcomes_project_id``（unique）承担，与 create_all 的
#: DDL 完全一致，避免同名列上同时出现「唯一约束 + 唯一索引」两套对象。
COLUMNS = (
    sa.Column("id", sa.String(36), primary_key=True),
    sa.Column("project_id", sa.String(36), nullable=False),
    sa.Column("enterprise_id", sa.String(36), nullable=True),
    sa.Column("result", sa.String(16), nullable=False, server_default="lost"),
    sa.Column("reason_code", sa.String(40), nullable=False, server_default=""),
    sa.Column("reason_text", sa.Text(), nullable=False, server_default=""),
    sa.Column("contract_amount", sa.Float(), nullable=True),
    sa.Column("recorded_by", sa.String(80), nullable=False, server_default=""),
    sa.Column("recorded_at", sa.DateTime(), nullable=True),
    sa.Column("note", sa.Text(), nullable=False, server_default=""),
)
COLUMN_NAMES = tuple(column.name for column in COLUMNS)

INDEXES: tuple[tuple[str, tuple[str, ...], bool], ...] = (
    ("ix_bid_outcomes_project_id", ("project_id",), True),
    ("ix_bid_outcomes_enterprise", ("enterprise_id",), False),
    ("ix_bid_outcomes_result", ("result",), False),
)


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
    if TABLE not in tables:
        op.create_table(
            TABLE,
            *COLUMNS,
            sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        )
    # 列/索引分别判存：模型先于迁移建表（create_all）时也补齐缺的索引。
    existing = _columns(bind, TABLE)
    for column in COLUMNS:
        if column.name not in existing:
            op.add_column(TABLE, column)
    have = _indexes(bind, TABLE)
    for name, columns, unique in INDEXES:
        if name not in have:
            op.create_index(name, TABLE, list(columns), unique=unique)


def downgrade() -> None:
    bind = op.get_bind()
    tables = _tables(bind)
    if TABLE not in tables:
        return
    have = _indexes(bind, TABLE)
    # 逆序删除，保持与 upgrade 对称；索引先于表删除（SQLite 不允许孤儿索引）。
    for name, _columns_spec, _unique in reversed(INDEXES):
        if name in have:
            op.drop_index(name, table_name=TABLE)
    op.drop_table(TABLE)
