"""v0.35.0 RC1：PostgreSQL 上的暗标外键完整性与迁移回环（0031）。

opt-in：未设置 ``BIDCRAFT_TEST_PG_URL`` 时整目录跳过。只连专用测试库，
Alembic 全程真实 DDL；任何断言失败也在 finally 恢复 head，避免污染后续用例。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import inspect, text

pytest.importorskip("psycopg")


def _head() -> str:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    from bidcraft.migrations import __file__ as migrations_init

    config = Config()
    config.set_main_option("script_location", str(Path(migrations_init).parent))
    heads = ScriptDirectory.from_config(config).get_heads()
    assert len(heads) == 1
    return heads[0]


HEAD = _head()


def _cfg(pg_engine):
    from alembic.config import Config

    from bidcraft.migrations import __file__ as migrations_init

    cfg = Config()
    cfg.set_main_option("script_location", str(Path(migrations_init).parent))
    cfg.set_main_option(
        "sqlalchemy.url",
        pg_engine.url.render_as_string(hide_password=False).replace("%", "%%"),
    )
    return cfg


def _version(pg_engine):
    with pg_engine.connect() as c:
        return c.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def _fks(pg_engine, table: str) -> set[tuple[tuple[str, ...], str]]:
    return {
        (tuple(fk["constrained_columns"]), fk["referred_table"])
        for fk in inspect(pg_engine).get_foreign_keys(table)
    }


def _json_kind(conn_or_engine, table: str, column: str) -> str:
    """兼容传入 Engine 或 Connection：返回 json / jsonb。"""

    query = text(
        "SELECT data_type FROM information_schema.columns "
        "WHERE table_name = :t AND column_name = :c"
    )
    params = {"t": table, "c": column}
    if hasattr(conn_or_engine, "connect"):
        with conn_or_engine.connect() as conn:
            return conn.execute(query, params).scalar_one()
    return conn_or_engine.execute(query, params).scalar_one()


def _cast_sql(param: str, kind: str) -> str:
    return f"CAST(:{param} AS {'jsonb' if kind == 'jsonb' else 'json'})"


def _insert_project(conn, project_id: str) -> None:
    kind = _json_kind(conn, "projects", "meta")
    conn.execute(
        text(
            "INSERT INTO projects (id, name, package, status, buyer, meta, is_template,"
            " created_at, updated_at) VALUES (:id, :name, 'pkg', 'draft', '', "
            f"{_cast_sql('meta', kind)}, false, now(), now())"
        ),
        {"id": project_id, "name": project_id, "meta": "{}"},
    )


def _insert_job(conn, job_id: str, project_id: str, kind: str) -> None:
    conn.execute(
        text(
            "INSERT INTO anonymization_jobs (id, project_id, source_kind, source_file_id,"
            " source_filename, source_stored_path, source_sha256, source_size, status,"
            " message, findings, counts, unchecked, rules_version, custom_terms,"
            " sanitized_stored_path, sanitized_filename, sanitized_sha256, residual,"
            " validation, report, report_markdown, passed, created_by, applied_by,"
            " created_at, updated_at) VALUES (:id, :pid, 'upload', '', '', '', '', 0,"
            " 'scanned', '',"
            f" {_cast_sql('findings', kind)}, {_cast_sql('counts', kind)},"
            f" {_cast_sql('unchecked', kind)}, 'v1', {_cast_sql('terms', kind)},"
            " '', '', '',"
            f" {_cast_sql('residual', kind)}, {_cast_sql('validation', kind)},"
            f" {_cast_sql('report', kind)},"
            " '', false, '', '', now(), now())"
        ),
        {
            "id": job_id,
            "pid": project_id,
            "findings": "[]",
            "counts": "{}",
            "unchecked": "[]",
            "terms": "[]",
            "residual": "[]",
            "validation": "{}",
            "report": "{}",
        },
    )


def test_pg_upgrade_head_matches_orm_foreign_keys(pg_engine):
    assert _version(pg_engine) == HEAD
    jobs = _fks(pg_engine, "anonymization_jobs")
    findings = _fks(pg_engine, "anonymization_findings")
    assert jobs == {(("project_id",), "projects")}
    assert findings == {
        (("job_id",), "anonymization_jobs"),
        (("project_id",), "projects"),
    }
    from bidcraft import models

    def orm_fks(table):
        return {
            (tuple(c.name for c in fk.columns), fk.elements[0].column.table.name)
            for fk in table.foreign_key_constraints
        }

    assert jobs == orm_fks(models.AnonymizationJob.__table__)
    assert findings == orm_fks(models.AnonymizationFinding.__table__)
    with pg_engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT rc.delete_rule FROM information_schema.table_constraints tc "
                "JOIN information_schema.referential_constraints rc "
                "ON tc.constraint_name = rc.constraint_name AND tc.constraint_schema = rc.constraint_schema "
                "WHERE tc.table_name = 'anonymization_findings' AND tc.constraint_type = 'FOREIGN KEY'"
            )
        ).fetchall()
    assert {row[0] for row in rows} == {"CASCADE"}, rows


def test_pg_cascade_delete_job_removes_findings_and_project_removes_jobs(pg_engine):
    kind = _json_kind(pg_engine, "anonymization_jobs", "findings")
    try:
        with pg_engine.begin() as conn:
            _insert_project(conn, "pg-proj")
            _insert_job(conn, "pg-job", "pg-proj", kind)
            conn.execute(
                text(
                    "INSERT INTO anonymization_findings (id, job_id, project_id, finding_id,"
                    " category, risk, action, matched_text, placeholder, location, occurrences,"
                    " rule_label, context, verdict, note, created_at)"
                    " VALUES ('pg-f', 'pg-job', 'pg-proj', 'fid', 'company', 'high', 'replace',"
                    " 'X', '', 'body:p0', 1, '', '', 'pending', '', now())"
                )
            )
        with pg_engine.begin() as conn:
            deleted = conn.execute(
                text("DELETE FROM anonymization_jobs WHERE id='pg-job'")
            ).rowcount
            assert deleted == 1
            remaining = conn.execute(
                text("SELECT COUNT(*) FROM anonymization_findings WHERE job_id='pg-job'")
            ).scalar()
            assert remaining == 0, "删 job 必须级联删 findings"
        with pg_engine.begin() as conn:
            _insert_job(conn, "pg-job2", "pg-proj", kind)
            deleted = conn.execute(
                text("DELETE FROM projects WHERE id='pg-proj'")
            ).rowcount
            assert deleted == 1
            remaining = conn.execute(
                text("SELECT COUNT(*) FROM anonymization_jobs WHERE project_id='pg-proj'")
            ).scalar()
            assert remaining == 0, "删项目必须级联删任务（不留孤儿）"
    finally:
        from alembic import command

        command.upgrade(_cfg(pg_engine), "head")


def test_pg_downgrade_upgrade_cycle_preserves_data(pg_engine):
    from alembic import command

    cfg = _cfg(pg_engine)
    kind = _json_kind(pg_engine, "anonymization_jobs", "findings")
    try:
        with pg_engine.begin() as conn:
            _insert_project(conn, "keep-proj")
            _insert_job(conn, "keep-job", "keep-proj", kind)
        command.downgrade(cfg, "0030_quality_remediation")
        # downgrade 只移除约束，不删除数据
        with pg_engine.connect() as conn:
            count = conn.execute(
                text("SELECT COUNT(*) FROM anonymization_jobs WHERE id='keep-job'")
            ).scalar()
            assert count == 1
        assert _fks(pg_engine, "anonymization_jobs") == set()
        command.upgrade(cfg, "head")
        assert _version(pg_engine) == HEAD
        assert _fks(pg_engine, "anonymization_jobs") == {(("project_id",), "projects")}
        with pg_engine.connect() as conn:
            count = conn.execute(
                text("SELECT COUNT(*) FROM anonymization_jobs WHERE id='keep-job'")
            ).scalar()
            assert count == 1, "迁移回环不得删除业务数据"
    finally:
        command.upgrade(cfg, "head")


def test_pg_orphan_rows_skip_constraint_and_record_results(pg_engine):
    """场景 E：存在孤儿行时必须与 SQLite 策略一致——保留数据、跳过该外键、可追溯。"""

    from alembic import command

    cfg = _cfg(pg_engine)
    kind = _json_kind(pg_engine, "anonymization_jobs", "findings")
    try:
        # 1) 先退到 0030（无外键形态），才能写入孤儿数据
        command.downgrade(cfg, "0030_quality_remediation")
        assert _fks(pg_engine, "anonymization_jobs") == set()
        with pg_engine.begin() as conn:
            _insert_project(conn, "orph-proj")
            _insert_job(conn, "orph-job", "orph-proj", kind)          # 合法
            _insert_job(conn, "orph-ghost-job", "ghost-project", kind)  # 孤儿：无此项目
        # 2) 升级到 head：合法外键建立，孤儿外键跳过且不删数据
        command.upgrade(cfg, "head")
        assert _version(pg_engine) == HEAD
        jobs_fks = _fks(pg_engine, "anonymization_jobs")
        assert jobs_fks == set(), "project_id 存在孤儿行 → 必须跳过该外键而不是失败或删数据"
        with pg_engine.connect() as conn:
            total = conn.execute(
                text("SELECT COUNT(*) FROM anonymization_jobs")
            ).scalar()
            ghost = conn.execute(
                text("SELECT COUNT(*) FROM anonymization_jobs WHERE id='orph-ghost-job'")
            ).scalar()
        assert total == 2 and ghost == 1, "迁移不得删除历史数据"
        with pg_engine.connect() as conn:
            results = conn.execute(
                text(
                    "SELECT local_column, orphan_count, result FROM anon_fk_migration_results"
                    " WHERE direction='upgrade' AND table_name='anonymization_jobs'"
                    " ORDER BY created_at, id"
                )
            ).fetchall()
        assert results, "PG 分支同样必须写迁移结果记录"
        job_fk_rows = [r for r in results if r[0] == "project_id"]
        assert any(r[1] == 1 and r[2] == "skipped_orphans" for r in job_fk_rows), results
        # findings 无孤儿（其父 job 行均存在或孤儿 job 无 findings）→ 外键正常建立
        findings_fks = _fks(pg_engine, "anonymization_findings")
        assert findings_fks == {
            (("job_id",), "anonymization_jobs"),
            (("project_id",), "projects"),
        }, "无孤儿行的外键必须正常建立"
    finally:
        # 清理孤儿行并重建约束，恢复模块级 head 形态供后续用例
        with pg_engine.begin() as conn:
            conn.execute(text("DELETE FROM anonymization_findings"))
            conn.execute(text("DELETE FROM anonymization_jobs"))
        command.downgrade(cfg, "0030_quality_remediation")
        command.upgrade(cfg, "head")
        assert _fks(pg_engine, "anonymization_jobs") == {(("project_id",), "projects")}
