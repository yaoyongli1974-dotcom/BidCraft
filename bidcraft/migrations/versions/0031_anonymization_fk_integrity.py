"""暗标表外键完整性补齐（v0.35.0 RC1 P1-03；v0.35.3 P1-01 SQLite/PG 同语义）。

``0025_anonymization`` 最初建表时未声明外键；ORM 模型已定义：

* ``anonymization_jobs.project_id`` → ``projects.id``（CASCADE，项目删除不留孤儿任务）
* ``anonymization_findings.job_id`` → ``anonymization_jobs.id``（CASCADE）
* ``anonymization_findings.project_id`` → ``projects.id``（CASCADE）

本 revision 只做「补齐缺失外键」：先检查数据库实际约束，已有正确约束时不重复
创建；缺少时补齐。

外键一致性策略（SQLite 与 PostgreSQL 完全一致）：

1. 对每个待添加的外键，只读执行孤儿行检查（``_orphan_count``），记录
   父表/子表/本地列/引用列/孤儿数量/处理结果；
2. 孤儿数为 0：正常建立该外键；
3. 孤儿数 > 0：**不删除任何历史数据**，跳过该外键（SQLite 重建表时只保留
   无孤儿的子集外键；PostgreSQL 仅跳该条 ADD CONSTRAINT），并写入
   WARNING 日志；
4. 每次 upgrade/downgrade 把检查与处理结果写入 ``anon_fk_migration_results``
   表（JSON 详情），可追溯；
5. SQLite 迁移完成后执行 ``PRAGMA foreign_key_check`` 校验，结果记录在
   ``anon_fk_migration_results``；异常时记录失败明细后重新抛出；
6. SQLite 重建表期间关闭 ``PRAGMA foreign_keys``，try/finally 保证成功与
   异常路径都恢复为开启；异常时删除临时表，不留半重建表；
7. 新表 ``anon_fk_migration_results`` 在 downgrade 时不删除（保留审计记录）。

downgrade 移除本次新增的外键约束（SQLite batch 重建 / PG DROP CONSTRAINT）。

幂等：重复 upgrade/downgrade 为空操作；与 ``create_all`` 初始化顺序兼容
（create_all 已按模型建出外键时 upgrade 直接跳过，仅记录 skipped 结果）。

Revision ID: 0031_anonymization_fk_integrity
Revises: 0030_quality_remediation
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "0031_anonymization_fk_integrity"
down_revision = "0030_quality_remediation"
branch_labels = None
depends_on = None

JOBS_TABLE = "anonymization_jobs"
FINDINGS_TABLE = "anonymization_findings"
RESULTS_TABLE = "anon_fk_migration_results"

logger = logging.getLogger("bidcraft.migrations")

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


def _now() -> str:
    return datetime.now(UTC).replace(tzinfo=None).isoformat(timespec="seconds")


def _tables(bind) -> set[str]:
    return set(inspect(bind).get_table_names())


def _existing_fks(bind, table: str) -> list[dict[str, Any]]:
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


def _orphan_count(
    bind, table: str, column: str, ref_table: str, ref_column: str
) -> int:
    """返回违反外键约束的孤儿行数量（只读检查，绝不删除数据）。"""

    if table not in _tables(bind) or ref_table not in _tables(bind):
        return 0
    # 表名/列名均来自本迁移内的固定常量与 SQLAlchemy inspect 结果，
    # 不含任何外部输入；此处的静态 DDL 等价于既有迁移的 B608 豁免惯例。
    count = bind.execute(
        sa.text(
            f"SELECT COUNT(*) FROM {table} t WHERE t.{column} IS NOT NULL "  # nosec B608 - 固定常量表名列名，无外部输入
            f"AND t.{column} <> '' "
            f"AND NOT EXISTS (SELECT 1 FROM {ref_table} r WHERE r.{ref_column} = t.{column})"
        )
    ).scalar()
    return int(count or 0)


def _has_bad_data(bind, table: str, column: str, ref_table: str, ref_column: str) -> bool:
    """兼容旧调用名：是否存在孤儿行（只读）。"""

    return _orphan_count(bind, table, column, ref_table, ref_column) > 0


def _ensure_results_table(bind) -> None:
    """创建迁移结果记录表（幂等；downgrade 不删除，保留追溯）。"""

    if RESULTS_TABLE in _tables(bind):
        return
    bind.execute(
        sa.text(
            f"CREATE TABLE {RESULTS_TABLE} ("  # nosec B608 - 固定常量表名
            " id VARCHAR(36) PRIMARY KEY,"
            " migration VARCHAR(64) NOT NULL,"
            " direction VARCHAR(16) NOT NULL,"
            " dialect VARCHAR(16) NOT NULL,"
            " table_name VARCHAR(64) NOT NULL DEFAULT '',"
            " parent_table VARCHAR(64) NOT NULL DEFAULT '',"
            " local_column VARCHAR(64) NOT NULL DEFAULT '',"
            " ref_column VARCHAR(64) NOT NULL DEFAULT '',"
            " orphan_count INTEGER NOT NULL DEFAULT 0,"
            " result VARCHAR(24) NOT NULL,"
            " detail JSON,"
            " created_at VARCHAR(32) NOT NULL"
            ")"
        )
    )


def _record_result(
    bind,
    *,
    direction: str,
    table: str,
    parent: str,
    column: str,
    ref_column: str,
    orphans: int,
    result: str,
    detail: dict[str, Any] | None = None,
) -> None:
    computed = {
        "migration": revision,
        "direction": direction,
        "dialect": bind.dialect.name,
        "table": table,
        "parent_table": parent,
        "local_column": column,
        "ref_column": ref_column,
        "orphan_count": orphans,
        "result": result,
        **(detail or {}),
    }
    try:
        _ensure_results_table(bind)
        bind.execute(
            sa.text(
                f"INSERT INTO {RESULTS_TABLE} (id, migration, direction, dialect,"  # nosec B608 - 固定常量表名
                " table_name, parent_table, local_column, ref_column, orphan_count,"
                " result, detail, created_at) VALUES (:id, :migration, :direction,"
                " :dialect, :table, :parent, :column, :ref_column, :orphans, :result,"
                " :detail, :created_at)"
            ),
            {
                "id": uuid.uuid4().hex,
                "migration": revision,
                "direction": direction,
                "dialect": bind.dialect.name,
                "table": table,
                "parent": parent,
                "column": column,
                "ref_column": ref_column,
                "orphans": orphans,
                "result": result,
                "detail": json.dumps(computed, ensure_ascii=False),
                "created_at": _now(),
            },
        )
    except Exception as exc:  # noqa: BLE001 - 结果表写入失败不得掩盖主迁移（仍保留日志）
        logger.warning(
            "写迁移结果表失败（%s.%s → %s）：%s；详情=%s",
            table,
            column,
            parent,
            exc,
            json.dumps(computed, ensure_ascii=False),
        )


def _model_table(table: str) -> sa.Table:
    """重建目标表的权威定义（来自 ORM 模型），保留索引与唯一约束。"""

    from bidcraft import models as m

    mapping = {
        JOBS_TABLE: m.AnonymizationJob.__table__,
        FINDINGS_TABLE: m.AnonymizationFinding.__table__,
    }
    return mapping[table]


def _fk_key(fk: tuple[str, str, str, str, str]) -> tuple[str, str, str]:
    return (fk[0], fk[1], fk[2])


def _rebuild_table_authoritative(
    bind,
    table: str,
    *,
    with_fks: bool,
    keep_fks: set[tuple[str, str, str]] | None = None,
) -> None:
    """按 ORM 模型定义重建表（完整外键 / 子集外键 / 无外键），完整保留数据与索引。

    * ``with_fks=True`` 且 ``keep_fks is None`` → 保留模型全部外键；
    * ``with_fks=True`` 且传入 ``keep_fks``（(表, 本地列, 引用表) 集合）→
      只保留集合内的外键（孤儿行对应外键被跳过）；
    * ``with_fks=False`` → 去掉全部外键（downgrade 用）。

    SQLite：新建 ``<table>__fk_rebuild`` → 复制全部数据 → 删旧表 → 改名 →
    重建模型上声明的索引（含部分唯一约束）。重建期间关闭 ``PRAGMA
    foreign_keys``，无论成功与否都在 finally 恢复；异常时删除临时表，不留
    半重建表。
    """

    is_sqlite = bind.dialect.name == "sqlite"
    source = _model_table(table)
    tmp_table = f"{table}__fk_rebuild"
    previous_pragma: Any = None
    rows_before = int(bind.exec_driver_sql(f'SELECT COUNT(*) FROM "{table}"').scalar() or 0)  # nosec B608
    if is_sqlite:
        # 重建期间关闭外键检查，并在 finally 恢复为进入前的值。
        # 注意：SQLite 的 ``PRAGMA foreign_keys`` 在事务内是 no-op（Alembic 把整个
        # revision 包在一个事务里），因此这里同时做「复制前后行数必须一致」的
        # fail-closed 校验，防止极端情形（外键强制开启 + DROP 父表触发级联）丢数据。
        previous_pragma = bind.exec_driver_sql("PRAGMA foreign_keys").scalar()
        bind.exec_driver_sql("PRAGMA foreign_keys=OFF")
    try:
        bind.execute(sa.text(f'DROP TABLE IF EXISTS "{tmp_table}"'))
        # 2) 用独立 MetaData 承载克隆表 + 它外键引用的目标表（projects /
        #    anonymization_jobs），这样 CreateTable 能解析 REFERENCES；
        #    不会与 Base.metadata 冲突。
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
        elif keep_fks is not None:
            for column in cloned.columns:
                for fk in list(column.foreign_keys):
                    target_table = fk.column.table.name
                    key = (table, column.name, target_table)
                    if key not in keep_fks:
                        column.foreign_keys.discard(fk)
            for constraint in list(cloned.constraints):
                if isinstance(constraint, sa.ForeignKeyConstraint):
                    cols = [col.name for col in constraint.columns]
                    ref_table = constraint.elements[0].column.table.name
                    key = (table, cols[0] if cols else "", ref_table)
                    if key not in keep_fks:
                        cloned.constraints.discard(constraint)
        # 克隆表的索引名会带 __fk_rebuild 前缀；下面重建索引时统一用模型原名。
        # 只建表（不建索引，避免与旧表同名索引冲突）；索引在删旧表后统一重建。
        from sqlalchemy.schema import CreateTable

        bind.execute(CreateTable(cloned))
        # 3) copy data (only columns present in the source table)
        existing_cols = {c["name"] for c in sa.inspect(bind).get_columns(table)}
        col_names = [c.name for c in source.columns if c.name in existing_cols]
        cols_sql = ", ".join(f'"{name}"' for name in col_names)
        bind.execute(
            # 列名来自 ORM MetaData 的 source.columns，无外部输入（静态 DDL）。
            sa.text(
                f'INSERT INTO "{tmp_table}" ({cols_sql}) SELECT {cols_sql} FROM "{table}"'  # nosec B608
            )
        )
        rows_copied = int(
            bind.exec_driver_sql(f'SELECT COUNT(*) FROM "{tmp_table}"').scalar() or 0  # nosec B608
        )
        if rows_copied != rows_before:
            # fail-closed：复制不完整绝不进入 swap（避免半重建/丢数据）。
            raise RuntimeError(
                f"重建 {table} 时复制行数不一致（{rows_copied} != {rows_before}），已中止"
            )
        # 4) swap
        bind.execute(sa.text(f'DROP TABLE "{table}"'))
        bind.execute(sa.text(f'ALTER TABLE "{tmp_table}" RENAME TO "{table}"'))
        rows_after = int(
            bind.exec_driver_sql(f'SELECT COUNT(*) FROM "{table}"').scalar() or 0  # nosec B608
        )
        if rows_after != rows_before:
            raise RuntimeError(
                f"重建 {table} 后行数不一致（{rows_after} != {rows_before}），已中止"
            )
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
        # 6) 唯一约束索引名（SQLite create_all 用 uq_* 名称建出自动索引）已由表定义
        #    UNIQUE(...) 自带，无需额外重建。
    except Exception:
        # 异常路径：清理临时表，避免留下半重建表；原表若已被 drop 则无法自动恢复，
        # 由 Alembic 事务回滚（SQLite DDL 在事务内）保证原样。
        try:
            bind.execute(sa.text(f'DROP TABLE IF EXISTS "{tmp_table}"'))
        except Exception:  # noqa: BLE001 - 清理失败不改写原始异常
            logger.warning("清理临时表 %s 失败", tmp_table)
        raise
    finally:
        if is_sqlite:
            restore = 1 if previous_pragma is None else int(previous_pragma)
            bind.exec_driver_sql(f"PRAGMA foreign_keys={'ON' if restore else 'OFF'}")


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


def _pragma_foreign_key_check(bind) -> list[dict[str, Any]]:
    """SQLite：``PRAGMA foreign_key_check`` 实际数据校验，返回违规行摘要。"""

    rows = bind.execute(sa.text("PRAGMA foreign_key_check")).fetchall()
    violations: list[dict[str, Any]] = []
    for row in rows:
        mapping = getattr(row, "_mapping", None) or {}
        violations.append(
            {
                "table": mapping.get("table", row[0] if len(row) > 0 else ""),
                "rowid": mapping.get("rowid", row[1] if len(row) > 1 else None),
                "parent": mapping.get("parent", row[2] if len(row) > 2 else ""),
                "fkid": mapping.get("fkid", row[3] if len(row) > 3 else None),
            }
        )
    return violations


def _run_fk_migration(bind, *, upgrade: bool) -> None:
    dialect = bind.dialect.name
    direction = "upgrade" if upgrade else "downgrade"
    tables = _tables(bind)
    if JOBS_TABLE not in tables and FINDINGS_TABLE not in tables:
        return
    sqlite_violations: list[dict[str, Any]] | None = None
    try:
        # 先处理 jobs，再处理 findings（依赖 jobs 已存在外键与否不影响）。
        for table in (JOBS_TABLE, FINDINGS_TABLE):
            if table not in _tables(bind):
                continue
            relevant = [row for row in EXPECTED_FKS if row[0] == table]
            missing = [
                row
                for row in relevant
                if not _has_fk(bind, table, row[1], row[2], row[3])
            ]
            existing = [
                row
                for row in relevant
                if _has_fk(bind, table, row[1], row[2], row[3])
            ]
            if upgrade:
                if not missing:
                    for _t, column, ref_table, ref_column, _od in existing:
                        _record_result(
                            bind,
                            direction=direction,
                            table=table,
                            parent=ref_table,
                            column=column,
                            ref_column=ref_column,
                            orphans=0,
                            result="already_present",
                        )
                    continue
                orphans: dict[tuple[str, str, str, str, str], int] = {}
                safe: list[tuple[str, str, str, str, str]] = []
                kept_keys: set[tuple[str, str, str]] = set()
                for row in relevant:
                    _t, column, ref_table, ref_column, _od = row
                    count = _orphan_count(bind, table, column, ref_table, ref_column)
                    orphans[row] = count
                    if count == 0:
                        safe.append(row)
                        kept_keys.add(_fk_key(row))
                    else:
                        logger.warning(
                            "跳过外键 %s.%s → %s.%s：子表 %s 有 %d 行无法关联父表（%s 保留历史数据）",
                            table,
                            column,
                            ref_table,
                            ref_column,
                            table,
                            count,
                            dialect,
                        )
                if dialect == "sqlite":
                    # SQLite 必须整表重建：只保留「已有 + 无孤儿」的期望外键子集，
                    # 孤儿外键被跳过，历史数据完整保留。
                    existing_set = {row for row in relevant if row in existing}
                    existing_keys = {_fk_key(row) for row in existing_set}
                    extra_existing = [
                        fk
                        for fk in _existing_fks(bind, table)
                        if not any(
                            (fk.get("constrained_columns") or [])
                            == [row[1]]
                            and fk.get("referred_table") == row[2]
                            for row in relevant
                        )
                    ]
                    # 整表重建以表为单位：只要该表有任何缺省外键就重建一次，
                    # 只保留「已有 + 无孤儿」的子集；孤儿外键逐个跳过并在结果表中
                    # 记录独立结果（含被连带跳过但本身无孤儿的已有外键）。
                    _rebuild_table_authoritative(
                        bind, table, with_fks=True, keep_fks=kept_keys | existing_keys
                    )
                    for row in relevant:
                        _t, column, ref_table, ref_column, _od = row
                        if row in existing_set and orphans[row] == 0:
                            result = "already_present"
                        elif orphans[row] == 0:
                            result = "created"
                        else:
                            result = "skipped_orphans"
                        _record_result(
                            bind,
                            direction=direction,
                            table=table,
                            parent=ref_table,
                            column=column,
                            ref_column=ref_column,
                            orphans=orphans[row],
                            result=result,
                            detail={
                                "strategy": "table_rebuild",
                                "fk_created": row not in existing_set and orphans[row] == 0,
                                "rebuilt": True,
                                "preserved_other_fks": len(extra_existing),
                            },
                        )
                else:
                    for row in missing:
                        _t, column, ref_table, ref_column, ondelete = row
                        name = FK_NAMES[(table, column)]
                        if orphans[row] == 0:
                            op.create_foreign_key(
                                name,
                                table,
                                ref_table,
                                [column],
                                [ref_column],
                                ondelete=ondelete,
                            )
                            result = "created"
                        else:
                            result = "skipped_orphans"
                        _record_result(
                            bind,
                            direction=direction,
                            table=table,
                            parent=ref_table,
                            column=column,
                            ref_column=ref_column,
                            orphans=orphans[row],
                            result=result,
                            detail={
                                "strategy": "add_constraint",
                                "fk_created": orphans[row] == 0,
                                "constraint_name": name,
                            },
                        )
            else:
                if not _has_any_expected_fk(bind, table):
                    for _t, column, ref_table, ref_column, _od in relevant:
                        _record_result(
                            bind,
                            direction=direction,
                            table=table,
                            parent=ref_table,
                            column=column,
                            ref_column=ref_column,
                            orphans=0,
                            result="not_present",
                        )
                    continue
                if dialect == "sqlite":
                    _rebuild_table_authoritative(bind, table, with_fks=False)
                else:
                    for fk in _existing_fks(bind, table):
                        name = fk.get("name")
                        cols = fk.get("constrained_columns") or []
                        if name and any(cols == [row[1]] for row in relevant):
                            op.drop_constraint(name, table, type_="foreignkey")
                for _t, column, ref_table, ref_column, _od in relevant:
                    _record_result(
                        bind,
                        direction=direction,
                        table=table,
                        parent=ref_table,
                        column=column,
                        ref_column=ref_column,
                        orphans=0,
                        result="dropped" if dialect != "sqlite" else "table_rebuilt_without_fks",
                    )
        if dialect == "sqlite" and upgrade:
            # PRAGMA foreign_key_check 只校验表上声明了 REFERENCES 的违规行；
            # 孤儿导致被跳过的外键在表上无声明 → 手工补检每个期望外键关系，
            # 合并进结果，保证「复扫」真实反映残留。
            sqlite_violations = _pragma_foreign_key_check(bind)
            skipped_checks: list[dict[str, Any]] = []
            for t, column, ref_table, ref_column, _od in EXPECTED_FKS:
                if t not in _tables(bind):
                    continue
                count = _orphan_count(bind, t, column, ref_table, ref_column)
                if count:
                    skipped_checks.append(
                        {
                            "table": t,
                            "rowid": None,
                            "parent": ref_table,
                            "fkid": f"{t}.{column}->{ref_table}.{ref_column}",
                            "orphans": count,
                        }
                    )
            extra = [v for v in sqlite_violations if v not in skipped_checks]
            all_violations = skipped_checks + extra
            _record_result(
                bind,
                direction=direction,
                table="*",
                parent="*",
                column="*",
                ref_column="*",
                orphans=len(all_violations),
                result=(
                    "foreign_key_check_ok"
                    if not all_violations
                    else "foreign_key_check_violations"
                ),
                detail={"violations": all_violations[:50]},
            )
            if all_violations:
                logger.warning(
                    "PRAGMA foreign_key_check 报告 %d 条违规（历史孤儿行保留未删）：%s",
                    len(all_violations),
                    all_violations[:5],
                )
    except Exception as exc:
        try:
            _record_result(
                bind,
                direction=direction,
                table="*",
                parent="*",
                column="*",
                ref_column="*",
                orphans=0,
                result="failed",
                detail={"error": f"{type(exc).__name__}: {exc}"},
            )
        except Exception as record_exc:  # noqa: BLE001 - 记录失败不得掩盖原始异常
            logger.warning("写迁移失败结果记录失败：%s", record_exc)
        raise


def upgrade() -> None:
    _run_fk_migration(op.get_bind(), upgrade=True)


def downgrade() -> None:
    _run_fk_migration(op.get_bind(), upgrade=False)
