"""v0.34.4 Phase 1/2：持久化调度退避状态 + 原子扫描租约。

不删除/重建 0020 已有游标数据：仅在原表上追加可空/带安全默认值的列，
并新增一张按 (scope, order_id) 粒度的调度状态表（游标是 scope 级，无法
承载每笔订单的失败退避，故这是不同职责而非重复表）。

Revision ID: 0021_v0344_schedule_lease
Revises: 0020_reconciliation_scan_cursor
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "0021_v0344_schedule_lease"
down_revision = "0020_reconciliation_scan_cursor"
branch_labels = None
depends_on = None

CURSOR = "reconciliation_scan_cursors"
SCHEDULE = "reconciliation_schedule_state"
LEASE_COLUMNS: tuple[tuple[str, sa.types.TypeEngine, object], ...] = (
    ("lease_owner", sa.String(80), ""),
    ("lease_token", sa.String(64), ""),
    ("lease_expires_at", sa.DateTime(), None),
    ("lease_generation", sa.Integer(), 0),
    ("lease_acquired_at", sa.DateTime(), None),
)


def _tables(bind) -> set[str]:
    return set(inspect(bind).get_table_names())


def _columns(bind, table: str) -> set[str]:
    if table not in _tables(bind):
        return set()
    return {item["name"] for item in inspect(bind).get_columns(table)}


def _indexes(bind, table: str) -> set[str]:
    if table not in _tables(bind):
        return set()
    return {item["name"] for item in inspect(bind).get_indexes(table) if item.get("name")}


def upgrade() -> None:
    bind = op.get_bind()
    if CURSOR in _tables(bind):
        existing = _columns(bind, CURSOR)
        for name, type_, default in LEASE_COLUMNS:
            if name not in existing:
                op.add_column(
                    CURSOR,
                    sa.Column(name, type_, nullable=True, server_default=sa.literal(default)),
                )
    if SCHEDULE not in _tables(bind):
        op.create_table(
            SCHEDULE,
            sa.Column("scope", sa.String(120), primary_key=True),
            sa.Column("order_id", sa.String(64), primary_key=True),
            sa.Column("failure_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("next_retry_at", sa.DateTime(), nullable=True),
            sa.Column("last_failure_at", sa.DateTime(), nullable=True),
            sa.Column("last_failure_class", sa.String(64), nullable=True),
            sa.Column("last_failure_reason", sa.String(256), nullable=True),
            sa.Column("last_success_at", sa.DateTime(), nullable=True),
            sa.Column("schedule_updated_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
        )
    index = "ix_reconciliation_schedule_next_retry"
    if index not in _indexes(bind, SCHEDULE):
        op.create_index(index, SCHEDULE, ["scope", "next_retry_at"])


def downgrade() -> None:
    """只删除本轮新增字段/表；0020 游标及其扫描位置完整保留。"""

    bind = op.get_bind()
    index = "ix_reconciliation_schedule_next_retry"
    if index in _indexes(bind, SCHEDULE):
        op.drop_index(index, table_name=SCHEDULE)
    if SCHEDULE in _tables(bind):
        op.drop_table(SCHEDULE)
    if CURSOR in _tables(bind):
        existing = _columns(bind, CURSOR)
        for name, _type, _default in reversed(LEASE_COLUMNS):
            if name in existing:
                op.drop_column(CURSOR, name)
