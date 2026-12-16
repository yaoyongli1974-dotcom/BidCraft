"""投标里程碑与任务协作（P1-04）：bid_milestones / bid_tasks 两张新表。

``create_all`` 可能已按当前模型建出表，故 upgrade/downgrade 全部用
``inspect`` 判存，重复执行为空操作；SQLite 与 PostgreSQL 通用（无方言
专属 DDL）。downgrade 先删子表（bid_tasks 持有对 bid_milestones 的外键），
再删主表。

Revision ID: 0028_bid_workflow
Revises: 0027_template_center
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "0028_bid_workflow"
down_revision = "0027_template_center"
branch_labels = None
depends_on = None

MILESTONES_TABLE = "bid_milestones"
TASKS_TABLE = "bid_tasks"

MILESTONE_INDEXES: tuple[tuple[str, tuple[str, ...], bool], ...] = (
    ("ix_bid_milestones_project_position", ("project_id", "position"), False),
    ("ix_bid_milestones_status", ("status",), False),
)
TASK_INDEXES: tuple[tuple[str, tuple[str, ...], bool], ...] = (
    ("ix_bid_tasks_project_status", ("project_id", "status"), False),
    ("ix_bid_tasks_milestone", ("milestone_id",), False),
)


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


def upgrade() -> None:
    bind = op.get_bind()
    tables = _tables(bind)
    if MILESTONES_TABLE not in tables:
        op.create_table(
            MILESTONES_TABLE,
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("project_id", sa.String(36), nullable=False),
            sa.Column("key", sa.String(60), nullable=False, server_default=""),
            sa.Column("name", sa.String(120), nullable=False),
            sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
            sa.Column("requirements", sa.JSON(), nullable=True),
            sa.Column("conditions", sa.JSON(), nullable=True),
            sa.Column("owner_id", sa.String(36), nullable=True),
            sa.Column("due_at", sa.DateTime(), nullable=True),
            sa.Column("completed_at", sa.DateTime(), nullable=True),
            sa.Column("completed_by", sa.String(80), nullable=False, server_default=""),
            sa.Column("note", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(
                ["project_id"],
                ["projects.id"],
                ondelete="CASCADE",
            ),
        )
    if TASKS_TABLE not in tables:
        op.create_table(
            TASKS_TABLE,
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("project_id", sa.String(36), nullable=False),
            sa.Column("milestone_id", sa.String(36), nullable=True),
            sa.Column("title", sa.String(200), nullable=False),
            sa.Column("description", sa.Text(), nullable=False),
            sa.Column("assignee_id", sa.String(36), nullable=True),
            sa.Column("collaborators", sa.JSON(), nullable=True),
            sa.Column("due_at", sa.DateTime(), nullable=True),
            sa.Column("status", sa.String(16), nullable=False, server_default="open"),
            sa.Column("priority", sa.String(16), nullable=False, server_default="normal"),
            sa.Column("attachments", sa.JSON(), nullable=True),
            sa.Column("rectifications", sa.JSON(), nullable=True),
            sa.Column("created_by", sa.String(80), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.Column("completed_at", sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(
                ["project_id"],
                ["projects.id"],
                ondelete="CASCADE",
            ),
            sa.ForeignKeyConstraint(
                ["milestone_id"],
                [f"{MILESTONES_TABLE}.id"],
                ondelete="SET NULL",
            ),
        )
    existing = _indexes(bind, MILESTONES_TABLE)
    for name, columns, unique in MILESTONE_INDEXES:
        if name not in existing:
            op.create_index(name, MILESTONES_TABLE, list(columns), unique=unique)
    existing = _indexes(bind, TASKS_TABLE)
    for name, columns, unique in TASK_INDEXES:
        if name not in existing:
            op.create_index(name, TASKS_TABLE, list(columns), unique=unique)


def downgrade() -> None:
    """删除里程碑/任务两张表；附件物理文件由应用层删除项目时统一清理。"""

    bind = op.get_bind()
    tables = _tables(bind)
    # 先删子表再删主表，避免遗留外键引用。
    if TASKS_TABLE in tables:
        existing = _indexes(bind, TASKS_TABLE)
        for name, _columns, _unique in reversed(TASK_INDEXES):
            if name in existing:
                op.drop_index(name, table_name=TASKS_TABLE)
        op.drop_table(TASKS_TABLE)
    if MILESTONES_TABLE in tables:
        existing = _indexes(bind, MILESTONES_TABLE)
        for name, _columns, _unique in reversed(MILESTONE_INDEXES):
            if name in existing:
                op.drop_index(name, table_name=MILESTONES_TABLE)
        op.drop_table(MILESTONES_TABLE)
