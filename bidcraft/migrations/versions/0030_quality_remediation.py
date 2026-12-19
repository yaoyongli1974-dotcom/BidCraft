"""质量 finding 整改闭环列（P0-03）：指派 / 截止 / 证据 / 历史 / 重开留痕。

``quality_findings`` 新增六列，全部可空：历史行保持 NULL（读取端按空值兼容），
既有状态流转（open/handled/ignored/resolved）与 ``update_finding`` 语义不变。

* ``assignee_id``：指派给项目成员（应用层引用 ``users.id``；删除用户不连带删除 finding，报告快照/审计仍可追溯）。
* ``due_at``：整改截止时间。
* ``evidence_files``：JSON 列表，只存文件基名 + sha256 等元数据。
* ``history``：JSON 列表，append-only 的整改/重开/指派/证据历史。
* ``reopened_at`` / ``reopened_by``：最近一次重开留痕。

``create_all`` 可能已按当前模型建出列，故 upgrade/downgrade 全部用 ``inspect``
判存，重复执行为空操作；SQLite 与 PostgreSQL 通用（ADD COLUMN 内联 REFERENCES
在双方言都合法）。downgrade 只移除本次新增列。

Revision ID: 0030_quality_remediation
Revises: 0029_bid_outcomes
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "0030_quality_remediation"
down_revision = "0029_bid_outcomes"
branch_labels = None
depends_on = None

FINDINGS_TABLE = "quality_findings"
INDEX_NAME = "ix_quality_findings_assignee_id"

#: 与 models.QualityFinding 一一对应：全部可空（历史行保持 NULL）。
FINDING_COLUMNS = (
    # 注意：SQLite 不支持 ALTER TABLE ADD COLUMN 内联外键约束，列按普通
    # VARCHAR(36) 添加（用户删除时由应用层把 assignee_id 置 NULL）。
    sa.Column("assignee_id", sa.String(36), nullable=True),
    sa.Column("due_at", sa.DateTime(), nullable=True),
    sa.Column("evidence_files", sa.JSON(), nullable=True),
    sa.Column("history", sa.JSON(), nullable=True),
    sa.Column("reopened_at", sa.DateTime(), nullable=True),
    sa.Column("reopened_by", sa.String(80), nullable=True),
)
FINDING_NAMES = tuple(column.name for column in FINDING_COLUMNS)


def _columns(bind) -> set[str]:
    """只在本表存在时读取列集合，避免空库上 inspect 抛错。"""

    if FINDINGS_TABLE not in set(inspect(bind).get_table_names()):
        return set()
    return {column["name"] for column in inspect(bind).get_columns(FINDINGS_TABLE)}


def _indexes(bind) -> set[str]:
    if FINDINGS_TABLE not in set(inspect(bind).get_table_names()):
        return set()
    return {
        item["name"] for item in inspect(bind).get_indexes(FINDINGS_TABLE) if item.get("name")
    }


def upgrade() -> None:
    bind = op.get_bind()
    existing = _columns(bind)
    for column in FINDING_COLUMNS:
        if column.name not in existing:
            op.add_column(FINDINGS_TABLE, column)
    if FINDINGS_TABLE in set(inspect(bind).get_table_names()) and INDEX_NAME not in _indexes(bind):
        op.create_index(INDEX_NAME, FINDINGS_TABLE, ["assignee_id"])


def downgrade() -> None:
    bind = op.get_bind()
    existing = _columns(bind)
    if INDEX_NAME in _indexes(bind):
        op.drop_index(INDEX_NAME, table_name=FINDINGS_TABLE)
    # 逆序删除，保持与 upgrade 对称；只删本次新增列。
    drop = [name for name in reversed(FINDING_NAMES) if name in existing]
    if drop:
        # SQLite 不能在带外键约束的表上直接 DROP COLUMN，统一走 batch 重建表
        # （SQLite/PG 通用；PG 上等价于普通 ALTER TABLE DROP COLUMN）。
        with op.batch_alter_table(FINDINGS_TABLE, recreate="always") as batch:
            for name in drop:
                batch.drop_column(name)
