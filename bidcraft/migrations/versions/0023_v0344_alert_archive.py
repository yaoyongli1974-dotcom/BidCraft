"""v0.34.4 Phase 4：告警历史长期归档。

近期 alert_events 仍按既有上限裁剪；裁剪前先把事件写入本表并校验 SHA256，
归档失败则禁止裁剪。只新增表，不删除任何历史告警数据。

Revision ID: 0023_v0344_alert_archive
Revises: 0022_v0344_alert_outbox
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "0023_v0344_alert_archive"
down_revision = "0022_v0344_alert_outbox"
branch_labels = None
depends_on = None

TABLE = "alert_archive"
INDEXES: tuple[tuple[str, tuple[str, ...], bool], ...] = (
    ("ix_alert_archive_event_id", ("event_id",), True),
    ("ix_alert_archive_fp_created", ("fingerprint", "created_at"), False),
    ("ix_alert_archive_batch", ("archive_batch_id",), False),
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
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("event_id", sa.String(64), nullable=False),
            sa.Column("fingerprint", sa.String(32), nullable=False, server_default=""),
            sa.Column("event_type", sa.String(32), nullable=False, server_default=""),
            sa.Column("severity", sa.String(24), nullable=False, server_default=""),
            sa.Column("message", sa.String(512), nullable=False, server_default=""),
            sa.Column("metric", sa.String(128), nullable=False, server_default=""),
            sa.Column("value", sa.Float(), nullable=False, server_default="0.0"),
            sa.Column("threshold", sa.Float(), nullable=False, server_default="0.0"),
            sa.Column("labels", sa.JSON(), nullable=False),
            sa.Column("notification_status", sa.String(24), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("archived_at", sa.DateTime(), nullable=True),
            sa.Column("archive_batch_id", sa.String(64), nullable=False, server_default=""),
            sa.Column("archive_checksum", sa.String(64), nullable=False, server_default=""),
        )
    existing = _indexes(bind)
    for name, columns, unique in INDEXES:
        if name not in existing:
            op.create_index(name, TABLE, list(columns), unique=unique)


def downgrade() -> None:
    """归档表删除即丢失历史，需在 Release Notes 中提示先备份；不级联删除业务数据。"""

    bind = op.get_bind()
    if TABLE not in _tables(bind):
        return
    existing = _indexes(bind)
    for name, _columns, _unique in INDEXES:
        if name in existing:
            op.drop_index(name, table_name=TABLE)
    op.drop_table(TABLE)
