"""v0.34.3 Phase 4：告警状态与事件持久化。

进程内 ``_ALERT_STATES`` 无法跨 Worker/重启共享，导致同一告警被重复通知。
本迁移建立两张有界表：

- ``alert_states``：fingerprint 为主键（天然唯一），保存生命周期、通知结果与
  租约（owner + expiry）；条件 UPDATE 保证同一时刻只有一个 Worker 负责通知。
- ``alert_events``：FIRING/REPEAT/RESOLVED/NOTIFICATION_FAILED/ACKNOWLEDGED
  流水，按 fingerprint + id 建复合索引，读取端按 id 分页并由写入端限流裁剪。

与 0012/0018 一致写成幂等：``create_all`` 可能已按当前模型建出表与索引，
此时 upgrade/downgrade 按名字判存后跳过，重复执行为空操作。

Revision ID: 0019_alert_lifecycle
Revises: 0018_file_checksums
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "0019_alert_lifecycle"
down_revision = "0018_file_checksums"
branch_labels = None
depends_on = None

STATE_TABLE = "alert_states"
EVENT_TABLE = "alert_events"

STATE_INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ix_alert_states_status", ("status",)),
    ("ix_alert_states_last_seen", ("last_seen",)),
    ("ix_alert_states_last_notified_at", ("last_notified_at",)),
    ("ix_alert_states_lease", ("notification_owner", "notification_lease_until")),
)

EVENT_INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ix_alert_events_fingerprint", ("fingerprint",)),
    ("ix_alert_events_event_type", ("event_type",)),
    ("ix_alert_events_created_at", ("created_at",)),
    ("ix_alert_events_fp_id", ("fingerprint", "id")),
)


def _tables(bind) -> set[str]:
    return set(inspect(bind).get_table_names())


def _indexes(bind, table: str) -> set[str]:
    if table not in _tables(bind):
        return set()
    return {item["name"] for item in inspect(bind).get_indexes(table) if item.get("name")}


def upgrade() -> None:
    bind = op.get_bind()
    tables = _tables(bind)
    if STATE_TABLE not in tables:
        op.create_table(
            STATE_TABLE,
            sa.Column("fingerprint", sa.String(32), primary_key=True),
            sa.Column("name", sa.String(128), nullable=False),
            sa.Column("severity", sa.String(24), nullable=False),
            sa.Column("metric", sa.String(128), nullable=False),
            sa.Column("status", sa.String(16), nullable=False),
            sa.Column("message", sa.String(512), nullable=False),
            sa.Column("value", sa.Float(), nullable=False),
            sa.Column("threshold", sa.Float(), nullable=False),
            sa.Column("labels", sa.JSON(), nullable=False),
            sa.Column("first_seen", sa.DateTime(), nullable=False),
            sa.Column("last_seen", sa.DateTime(), nullable=False),
            sa.Column("last_notified_at", sa.DateTime(), nullable=True),
            sa.Column("ack_by", sa.String(80), nullable=False),
            sa.Column("ack_at", sa.DateTime(), nullable=True),
            sa.Column("notification_owner", sa.String(80), nullable=False),
            sa.Column("notification_lease_until", sa.DateTime(), nullable=True),
            sa.Column("notification_status", sa.String(32), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
    if EVENT_TABLE not in tables:
        op.create_table(
            EVENT_TABLE,
            sa.Column(
                "id", sa.Integer(), primary_key=True, autoincrement=True
            ),
            sa.Column("fingerprint", sa.String(32), nullable=False),
            sa.Column("name", sa.String(128), nullable=False),
            sa.Column("severity", sa.String(24), nullable=False),
            sa.Column("event_type", sa.String(32), nullable=False),
            sa.Column("message", sa.String(512), nullable=False),
            sa.Column("metric", sa.String(128), nullable=False),
            sa.Column("value", sa.Float(), nullable=False),
            sa.Column("threshold", sa.Float(), nullable=False),
            sa.Column("notification_owner", sa.String(80), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
    for table, definitions in (
        (STATE_TABLE, STATE_INDEXES),
        (EVENT_TABLE, EVENT_INDEXES),
    ):
        existing = _indexes(bind, table)
        for name, columns in definitions:
            if name not in existing:
                op.create_index(name, table, list(columns), unique=False)


def downgrade() -> None:
    bind = op.get_bind()
    for table, definitions in (
        (EVENT_TABLE, EVENT_INDEXES),
        (STATE_TABLE, STATE_INDEXES),
    ):
        if table not in _tables(bind):
            continue
        existing = _indexes(bind, table)
        for name, _columns in definitions:
            if name in existing:
                op.drop_index(name, table_name=table)
        op.drop_table(table)
