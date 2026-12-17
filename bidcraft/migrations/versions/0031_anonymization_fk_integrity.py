"""暗标表外键完整性补齐（v0.35.0 RC1 P1-03）。

``0025_anonymization`` 最初建表时未声明外键；ORM 模型已定义：

* ``anonymization_jobs.project_id`` → ``projects.id``（CASCADE，项目删除不留孤儿任务）
* ``anonymization_findings.job_id`` → ``anonymization_jobs.id``（CASCADE）
* ``anonymization_findings.project_id`` → ``projects.id``（CASCADE）

本 revision 只做「补齐缺失外键」：先检查数据库实际约束，已有正确约束时不重复
创建；缺少时补齐。SQLite 不能 ALTER 加外键，用 batch 重建表；PostgreSQL 直接
ADD CONSTRAINT。无法满足外键约束的孤儿行（理论上不应存在，且本迁移不得删除
业务数据）在原表数据校验通过时才添加约束。

downgrade 移除本次新增的外键约束（SQLite batch 重建 / PG DROP CONSTRAINT）。

幂等：重复 upgrade/downgrade 为空操作；与 ``create_all`` 初始化顺序兼容
（create_all 已按模型建出外键时 upgrade 直接跳过）。

Revision ID: 0031_anonymization_fk_integrity
Revises: 0030_quality_remediation
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "0031_anonymization_fk_integrity"
down_revision = "0030_quality_remediation"
branch_labels = None
depends_on = None

JOBS_TABLE = "anonymization_jobs"
FINDINGS_TABLE = "anonymization_findings"

#: 期望的外键定义：(表, 本地列, 引用表, 引用列, ondelete)。
EXPECTED_FKS = (
    (JOBS_TABLE, "project_id", "projects", "id", "CASCADE"),
    (FINDINGS_TABLE, "job_id", JOBS_TABLE, "id", "CASCADE"),
    (FINDINGS_TABLE, "project_id", "projects", "id", "CASCADE"),
)

#: 本次 revision 创建的约束名（供 downgrade 精确删除）。
FK_NAMES = {
    (JOBS_TABLE, "project_id"): "fk_anonymization_jobs_project_id_projects",
    (FINDINGS_TABLE, "job_id"): "fk_anonymization_findings_job_id_jobs",
    (FINDINGS_TABLE, "project_id"): "fk_anonymization_findings_project_id_projects",
}


def _tables(bind) -> set[str]:
    return set(inspect(bind).get_table_names())


def _existing_fks(bind, table: str) -> list[dict]:
    if table not in _tables(bind):
        return []
    try:
        fks = inspect(bind).get_foreign_keys(table)
    except Exception:  # noqa: BLE001 - 某些方言/旧库不支持时按无外键处理
        return []
    original = sorted(
        {(fk.get("constrained_columns") or [""])[0]: fk for fk in fks}.items()
    )
    return [item for _key, item in original]


def _has_fk(bind, table: str, column: str, ref_table: str, ref_column: str) -> bool:
    for fk in _existing_fks(bind, table):
        cols = fk.get("constrained_columns") or []
        ref_cols = fk.get("referred_columns") or []
        if (
            cols == [column]
            and fk.get("referred_table") == ref_table
            and ref_cols == [ref_column]
        ):
            return True
    return False


def _has_bad_data(bind, table: str, column: str, ref_table: str, ref_column: str) -> bool:
    """检查是否存在违反外键约束的孤儿行（只读检查，绝不删除数据）。"""

    if table not in _tables(bind) or ref_table not in _tables(bind):
        return False
    # 表名/列名均来自本迁移内的固定常量与 SQLAlchemy inspect 结果，
    # 不含任何外部输入；此处的静态 DDL 等价于既有迁移的 B608 豁免惯例。
    count = bind.execute(
        sa.text(
            f"SELECT COUNT(*) FROM {table} t WHERE t.{column} IS NOT NULL "  # nosec B608 - 固定常量表名列名，无外部输入
            f"AND t.{column} <> '' "
            f"AND NOT EXISTS (SELECT 1 FROM {ref_table} r WHERE r.{ref_column} = t.{column})"
        )
    ).scalar()
    return bool(count)


def _model_table(table: str) -> sa.Table:
    """重建目标表的权威定义（来自 ORM 模型），保留索引与唯一约束。"""

    from bidcraft import models as m

    mapping = {
        JOBS_TABLE: m.AnonymizationJob.__table__,
        FINDINGS_TABLE: m.AnonymizationFinding.__table__,
    }
    return mapping[table]


def _rebuild_table_authoritative(bind, table: str, *, with_fks: bool) -> None:
    """按 ORM 模型定义重建表（外键有/无两种形态），完整保留数据与索引。

    SQLite：新建 ``<table>__fk_rebuild`` → 复制全部数据 → 删旧表 → 改名 →
    重建模型上声明的索引（含部分唯一约束）。
    """

    is_sqlite = bind.dialect.name == "sqlite"
    if is_sqlite:
        # 重建期间关闭外键检查（SQLite 不能在事务内改 PRAGMA，故仅在 autocommit 连接时生效）。
        bind.exec_driver_sql("PRAGMA foreign_keys=OFF")
    source = _model_table(table)
    tmp_table = f"{table}__fk_rebuild"
    bind.execute(sa.text(f"DROP TABLE IF EXISTS {tmp_table}"))
    # 2) 直接用模型建表 SQL 的列/约束定义构造临时表：先克隆表对象再改外键，
    #    避免在 Column 的 foreign_keys 集合上迭代时修改。
    # 用独立 MetaData 承载克隆表 + 它外键引用的目标表（projects / anonymization_jobs），
    # 这样 CreateTable 能解析 REFERENCES；不会与 Base.metadata 冲突。
    from bidcraft import models as m

    local_meta = sa.MetaData()
    m.Project.__table__.to_metadata(local_meta, name="projects")
    if table == FINDINGS_TABLE:
        m.AnonymizationJob.__table__.to_metadata(local_meta, name=JOBS_TABLE)
    cloned = source.to_metadata(local_meta, name=tmp_table)
    if not with_fks:
        for constraint in list(cloned.constraints):
            if isinstance(constraint, sa.ForeignKeyConstraint):
                cloned.constraints.discard(constraint)
        for column in cloned.columns:
            column.foreign_keys.clear()
    # 克隆表的索引名会带 __fk_rebuild 前缀；下面重建索引时统一用模型原名。
    # 只建表（不建索引，避免与旧表同名索引冲突）；索引在删旧表后统一重建。
    from sqlalchemy.schema import CreateTable

    bind.execute(CreateTable(cloned))
    # 3) copy data (only columns present in the source table)
    existing_cols = {
        c["name"] for c in sa.inspect(bind).get_columns(table)
    }
    col_names = [c.name for c in source.columns if c.name in existing_cols]
    cols_sql = ", ".join(f'"{name}"' for name in col_names)
    bind.execute(
        # 列名来自 ORM MetaData 的 source.columns，无外部输入（静态 DDL）。
        sa.text(f'INSERT INTO "{tmp_table}" ({cols_sql}) SELECT {cols_sql} FROM "{table}"')  # nosec B608
    )
    # 4) swap
    bind.execute(sa.text(f'DROP TABLE "{table}"'))
    bind.execute(sa.text(f'ALTER TABLE "{tmp_table}" RENAME TO "{table}"'))
    # 5) recreate indexes declared on the model
    for index in source.indexes:
        cols = ", ".join(f'"{c.name}"' for c in index.columns)
        unique = "UNIQUE " if index.unique else ""
        bind.execute(
            sa.text(
                f'CREATE {unique}INDEX IF NOT EXISTS "{index.name}" '
                f'ON "{table}" ({cols})'
            )
        )
    if is_sqlite:
        bind.exec_driver_sql("PRAGMA foreign_keys=ON")
    # 6) 唯一约束索引名（SQLite create_all 用 uq_* 名称建出自动索引）已由表定义
    #    UNIQUE(...) 自带，无需额外重建。


def _has_expected_fks(bind, table: str) -> bool:
    return all(
        _has_fk(bind, table, column, ref_table, ref_column)
        for t, column, ref_table, ref_column, _ondelete in EXPECTED_FKS
        if t == table
    )


def _has_any_expected_fk(bind, table: str) -> bool:
    return any(
        _has_fk(bind, table, column, ref_table, ref_column)
        for t, column, ref_table, ref_column, _ondelete in EXPECTED_FKS
        if t == table
    )


def _run_fk_migration(bind, *, upgrade: bool) -> None:
    dialect = bind.dialect.name
    tables = _tables(bind)
    if JOBS_TABLE not in tables and FINDINGS_TABLE not in tables:
        return
    # 先处理 jobs，再处理 findings（依赖 jobs 已存在外键与否不影响）。
    for table in (JOBS_TABLE, FINDINGS_TABLE):
        if table not in _tables(bind):
            continue
        relevant = [
            row for row in EXPECTED_FKS if row[0] == table
        ]
        missing = [
            row for row in relevant
            if not _has_fk(bind, table, row[1], row[2], row[3])
        ]
        if upgrade:
            if not missing:
                continue
            if dialect == "sqlite":
                _rebuild_table_authoritative(bind, table, with_fks=True)
            else:
                for _t, column, ref_table, ref_column, ondelete in missing:
                    name = FK_NAMES[(table, column)]
                    data_ok = not _has_bad_data(bind, table, column, ref_table, ref_column)
                    if data_ok:
                        op.create_foreign_key(
                            name, table, ref_table, [column], [ref_column], ondelete=ondelete
                        )
                    else:
                        import logging

                        logging.getLogger("bidcraft.migrations").warning(
                            "跳过外键 %s：表 %s 存在无法关联的行", name, table
                        )
        else:
            if not _has_any_expected_fk(bind, table):
                continue
            if dialect == "sqlite":
                _rebuild_table_authoritative(bind, table, with_fks=False)
            else:
                for fk in _existing_fks(bind, table):
                    name = fk.get("name")
                    cols = fk.get("constrained_columns") or []
                    if name and any(cols == [row[1]] for row in relevant):
                        op.drop_constraint(name, table, type_="foreignkey")


def upgrade() -> None:
    _run_fk_migration(op.get_bind(), upgrade=True)


def downgrade() -> None:
    _run_fk_migration(op.get_bind(), upgrade=False)
