"""v0.34.3 Phase 3：支付对账持久化扫描游标。

旧实现固定取创建时间最早的 5000 条作为候选池，超出池子的订单在多 Worker
或持续新增订单场景下可能永久得不到扫描。本迁移建立一张轻量表，按过滤条件
(scope) 持久化 keyset 游标 (last_created_at, last_order_id) 与轮次 (cycle)，
确保重启和跨 Worker 后扫描仍能继续推进。

升级幂等：模型可能已被 ``create_all`` 建出，按名字判存后跳过。

Revision ID: 0020_reconciliation_scan_cursor
Revises: 0019_alert_lifecycle
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "0020_reconciliation_scan_cursor"
down_revision = "0019_alert_lifecycle"
branch_labels = None
depends_on = None

TABLE = "reconciliation_scan_cursors"
INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ix_reconciliation_scan_cursors_updated_at", ("updated_at",)),
)


def _tables(bind) -> set[str]:
    return set(inspect(bind).get_table_names())


def _indexes(bind) -> set[str]:
    if TABLE not in _tables(bind):
        return set()
    return {item["name"] for item in inspect(bind).get_indexes(TABLE) if item.get("name")}


def upgrade() -> None:
    bind = op.get_bind()
    if TABLE not in _tables(bind):
        op.create_table(
            TABLE,
            sa.Column("scope", sa.String(120), primary_key=True),
            sa.Column("last_created_at", sa.DateTime(), nullable=True),
            sa.Column("last_order_id", sa.String(64), nullable=True),
            sa.Column("cycle", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
    existing = _indexes(bind)
    for name, columns in INDEXES:
        if name not in existing:
            op.create_index(name, TABLE, list(columns))


def downgrade() -> None:
    bind = op.get_bind()
    if TABLE not in _tables(bind):
        return
    existing = _indexes(bind)
    for name, _columns in INDEXES:
        if name in existing:
            op.drop_index(name, table_name=TABLE)
    op.drop_table(TABLE)
