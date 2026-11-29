"""v0.34.4 Phase 3：告警通知持久化 Outbox。

Event ID 在告警事件写入的同一事务中生成并持久化；重试/重放沿用同一 ID，
使接收端可用 Event ID 做幂等键。只新增表，不修改/删除 alert_states、
alert_events 的既有数据。

Revision ID: 0022_v0344_alert_outbox
Revises: 0021_v0344_schedule_lease
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "0022_v0344_alert_outbox"
down_revision = "0021_v0344_schedule_lease"
branch_labels = None
depends_on = None

TABLE = "alert_outbox"
INDEXES: tuple[tuple[str, tuple[str, ...], bool], ...] = (
    ("ix_alert_outbox_event_id", ("event_id",), True),
    ("ix_alert_outbox_status_next_retry", ("status", "next_retry_at"), False),
    ("ix_alert_outbox_claim", ("claimed_by", "claim_expires_at"), False),
)


def _tables(bind) -> set[str]:
    return set(inspect(bind).get_table_names())


def _indexes(bind) -> set[str]:
    if TABLE not in _tables(bind):
        return set()
    return {item["name"] for item in inspect(bind).get_indexes(TABLE) if item.get("name")}


def upgrade() -> None:
    bind = op.get_bind()
    events = "alert_events"
    if events in _tables(bind):
        columns = {item["name"] for item in inspect(bind).get_columns(events)}
        if "event_id" not in columns:
            # 历史行为 NULL，不影响既有事件；新事件在同一事务中写入稳定 UUID。
            op.add_column(events, sa.Column("event_id", sa.String(64), nullable=True))
        index = "ix_alert_events_event_id"
        existing = {item["name"] for item in inspect(bind).get_indexes(events)}
        if index not in existing:
            op.create_index(index, events, ["event_id"], unique=True)
    if TABLE not in _tables(bind):
        op.create_table(
            TABLE,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("event_id", sa.String(64), nullable=False),
            sa.Column("fingerprint", sa.String(32), nullable=False, server_default=""),
            sa.Column("event_type", sa.String(32), nullable=False, server_default="FIRING"),
            sa.Column("payload", sa.JSON(), nullable=False),
            sa.Column("status", sa.String(24), nullable=False, server_default="PENDING"),
            sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("next_retry_at", sa.DateTime(), nullable=True),
            sa.Column("claimed_by", sa.String(80), nullable=False, server_default=""),
            sa.Column("claim_token", sa.String(64), nullable=False, server_default=""),
            sa.Column("claim_expires_at", sa.DateTime(), nullable=True),
            sa.Column("last_attempt_at", sa.DateTime(), nullable=True),
            sa.Column("delivered_at", sa.DateTime(), nullable=True),
            sa.Column("last_http_status", sa.Integer(), nullable=True),
            sa.Column("last_error_class", sa.String(64), nullable=True),
            sa.Column("last_error_summary", sa.String(256), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
        )
    existing = _indexes(bind)
    for name, columns, unique in INDEXES:
        if name not in existing:
            op.create_index(name, TABLE, list(columns), unique=unique)


def downgrade() -> None:
    """删除 Outbox 表（只含投递状态，不保留业务事实）；告警事件/状态不受影响。"""

    bind = op.get_bind()
    if TABLE not in _tables(bind):
        return
    existing = _indexes(bind)
    for name, _columns, _unique in INDEXES:
        if name in existing:
            op.drop_index(name, table_name=TABLE)
    op.drop_table(TABLE)
    events = "alert_events"
    if events in _tables(bind):
        event_indexes = {item["name"] for item in inspect(bind).get_indexes(events)}
        if "ix_alert_events_event_id" in event_indexes:
            op.drop_index("ix_alert_events_event_id", table_name=events)
        event_columns = {item["name"] for item in inspect(bind).get_columns(events)}
        if "event_id" in event_columns:
            op.drop_column(events, "event_id")
