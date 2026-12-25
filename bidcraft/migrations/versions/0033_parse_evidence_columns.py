"""字段级解析证据列（v0.35.5 PR#30 加固）：Fact/清单表新增 evidence JSON。

用途：把每条模型/规则解析证据（来源文件 id/哈希、分片、页码、引文、校验结论）
随台账持久化，重解析/删除重建后仍可追溯；历史行保持 NULL，读取端按 {} 兼容，
不伪造来源。SQLite/PostgreSQL 通用，upgrade/downgrade 均按实际列集合幂等执行。

Revision ID: 0033_parse_evidence_columns
Revises: 0032_final_deliveries
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "0033_parse_evidence_columns"
down_revision = "0032_final_deliveries"
branch_labels = None
depends_on = None

TABLES = (
    "facts",
    "materials",
    "parameters",
    "scoring_items",
    "requirements",
    "risks",
)


def _existing(bind, table: str) -> set[str]:
    if table not in set(inspect(bind).get_table_names()):
        return set()
    return {column["name"] for column in inspect(bind).get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    for table in TABLES:
        if "evidence" not in _existing(bind, table):
            op.add_column(table, sa.Column("evidence", sa.JSON(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    for table in reversed(TABLES):
        if "evidence" in _existing(bind, table):
            op.drop_column(table, "evidence")
