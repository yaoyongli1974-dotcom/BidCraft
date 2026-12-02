"""人员台账补充证书结构化字段（证书名称/发证机关/有效期/证据）。

人员证书与资质证书共用「上传识别 → 人工校正」流程，需要在 ``personnel``
上保存识别后的关键字段。可空日期与空字符串默认值保证旧库平滑升级；
``create_all`` 可能已按当前模型建出列，故 upgrade/downgrade 全部用
``inspect`` 判存，重复执行为空操作。downgrade 只移除本次新增列。

Revision ID: 0024_personnel_cert_fields
Revises: 0023_v0344_alert_archive
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "0024_personnel_cert_fields"
down_revision = "0023_v0344_alert_archive"
branch_labels = None
depends_on = None

PERSONNEL_TABLE = "personnel"

# 与 models.Personnel 一一对应：文本列带空串默认值，日期列可空。
PERSONNEL_COLUMNS = (
    sa.Column("cert_name", sa.String(120), nullable=False, server_default=""),
    sa.Column("issuer", sa.String(120), nullable=False, server_default=""),
    sa.Column("valid_from", sa.DateTime(), nullable=True),
    sa.Column("valid_to", sa.DateTime(), nullable=True),
    sa.Column("evidence", sa.JSON(), nullable=True),
)
PERSONNEL_NAMES = tuple(column.name for column in PERSONNEL_COLUMNS)


def _columns(bind) -> set[str]:
    """只在本表存在时读取列集合，避免空库上 inspect 抛错。"""

    if PERSONNEL_TABLE not in set(inspect(bind).get_table_names()):
        return set()
    return {column["name"] for column in inspect(bind).get_columns(PERSONNEL_TABLE)}


def upgrade() -> None:
    bind = op.get_bind()
    existing = _columns(bind)
    for column in PERSONNEL_COLUMNS:
        if column.name not in existing:
            op.add_column(PERSONNEL_TABLE, column)


def downgrade() -> None:
    bind = op.get_bind()
    existing = _columns(bind)
    # 逆序删除，保持与 upgrade 对称；只删本次新增列。
    for name in reversed(PERSONNEL_NAMES):
        if name in existing:
            op.drop_column(PERSONNEL_TABLE, name)
