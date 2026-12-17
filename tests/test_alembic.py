"""Alembic 基线：老库收敛后记账、幂等、连正确的库。

create_all + _migrate_columns 仍是历史 schema 的收敛手段（baseline），
Alembic 从 0001_baseline 开始为**后续**变更记账。本文件守护这条边界。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import inspect, text

from bidcraft.config import settings
from bidcraft.db import get_engine, init_db, reset_engine_for_tests


def _head() -> str:
    """动态读取当前 head；新增 revision（含并行 phase）无需改测试。"""

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    from bidcraft.migrations import __file__ as migrations_init

    config = Config()
    config.set_main_option("script_location", str(Path(migrations_init).parent))
    heads = ScriptDirectory.from_config(config).get_heads()
    assert len(heads) == 1
    return heads[0]


HEAD = _head()


def _version() -> list[str]:
    with get_engine().connect() as connection:
        rows = connection.execute(text("SELECT version_num FROM alembic_version")).fetchall()
    return [row[0] for row in rows]


def test_fresh_db_is_stamped_to_baseline(db):
    assert _version() == [HEAD]


def test_repeated_init_is_idempotent(db):
    init_db()
    init_db()
    assert _version() == [HEAD]


def test_legacy_db_is_converged_then_stamped(tmp_path, monkeypatch):
    home = tmp_path / ".bidcraft"
    home.mkdir(parents=True)
    monkeypatch.setattr(settings, "home", home)
    reset_engine_for_tests(f"sqlite+pysqlite:///{home / 'bidcraft.db'}")
    try:
        # 老式 kb_chunks：只有 id/text，缺向量三列
        with sqlite3.connect(home / "bidcraft.db") as conn:
            conn.execute(
                "CREATE TABLE kb_chunks (id VARCHAR(36) PRIMARY KEY, text TEXT)"
            )
            conn.execute("INSERT INTO kb_chunks (id, text) VALUES ('old-1', 'legacy')")

        init_db()

        with get_engine().connect() as connection:
            cols = {column["name"] for column in inspect(connection).get_columns("kb_chunks")}
        assert {"embedding", "embed_key", "embed_dim"} <= cols
        assert _version() == [HEAD]
    finally:
        # 回到一个可用的文件库：内存库每连接独立，后续直接 import api/app 的
        # 测试会在 init_db() 里让 Alembic 连到空库而报 NoSuchTableError。
        scratch = tmp_path / ".bidcraft" / "after.sqlite"
        scratch.parent.mkdir(parents=True, exist_ok=True)
        reset_engine_for_tests(f"sqlite+pysqlite:///{scratch}")
        init_db()


def test_batch2_downgrade_drops_indexes_before_columns(tmp_path, monkeypatch):
    """0005 的 downgrade 必须先删索引再删列（SQLite 不允许删被索引引用的列）。"""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    from bidcraft.migrations import __file__ as migrations_init

    home = tmp_path / ".bidcraft"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "home", home)
    db_file = home / "dgrade.sqlite"
    reset_engine_for_tests(f"sqlite+pysqlite:///{db_file}")
    try:
        init_db()
        engine = get_engine()

        def table_set():
            return set(inspect(engine).get_table_names())

        added = {
            "enterprises", "enterprise_members", "kb_documents",
            "similarity_reports", "similarity_hits", "commercial_docs",
        }
        assert added <= table_set()

        cfg = Config()
        cfg.set_main_option("script_location", str(Path(migrations_init).parent))
        cfg.set_main_option(
            "sqlalchemy.url",
            engine.url.render_as_string(hide_password=False).replace("%", "%%"),
        )
        # downgrade 到上一版：索引与列都必须干净移除，且可重复升级回来
        command.downgrade(cfg, "0004_claim_token")
        assert not (added & table_set())
        cols = {c["name"] for c in inspect(engine).get_columns("kb_chunks")}
        assert not ({"document_id", "page_no", "heading", "chunk_index", "hash"} & cols)
        command.upgrade(cfg, "head")
        assert added <= table_set()
        assert _version() == [HEAD]
    finally:
        # 回到一个可用的文件库：内存库每连接独立，后续直接 import api/app 的
        # 测试会在 init_db() 里让 Alembic 连到空库而报 NoSuchTableError。
        scratch = tmp_path / ".bidcraft" / "after.sqlite"
        scratch.parent.mkdir(parents=True, exist_ok=True)
        reset_engine_for_tests(f"sqlite+pysqlite:///{scratch}")
        init_db()


def test_migrations_follow_runtime_home(tmp_path, monkeypatch):
    """迁移必须连运行时注入的库，而不是任何配置文件里的固定路径。"""
    home = tmp_path / ".bidcraft"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "home", home)
    target = home / "custom.sqlite"
    reset_engine_for_tests(f"sqlite+pysqlite:///{target}")
    try:
        init_db()
        assert target.exists()
        with sqlite3.connect(target) as conn:
            assert conn.execute(
                "SELECT version_num FROM alembic_version"
            ).fetchall() == [(HEAD,)]
    finally:
        # 回到一个可用的文件库：内存库每连接独立，后续直接 import api/app 的
        # 测试会在 init_db() 里让 Alembic 连到空库而报 NoSuchTableError。
        scratch = tmp_path / ".bidcraft" / "after.sqlite"
        scratch.parent.mkdir(parents=True, exist_ok=True)
        reset_engine_for_tests(f"sqlite+pysqlite:///{scratch}")
        init_db()


def test_job_queue_indexes_created_and_reversible(db):
    """0008 建立队列热路径索引，降级后必须干净移除。"""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    from bidcraft.migrations import __file__ as migrations_init

    engine = get_engine()
    expected = {"ix_jobs_status", "ix_jobs_status_priority_created"}

    def indexes():
        with engine.connect() as connection:
            return {idx["name"] for idx in inspect(connection).get_indexes("jobs")}

    assert expected <= indexes()
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(migrations_init).parent))
    cfg.set_main_option(
        "sqlalchemy.url",
        engine.url.render_as_string(hide_password=False).replace("%", "%%"),
    )
    command.downgrade(cfg, "0007_yibiao_batch4")
    assert not (expected & indexes())
    command.upgrade(cfg, "head")
    assert expected <= indexes()
    assert _version() == [HEAD]


def test_v028_parity_columns_and_table_are_reversible(db):
    """0009 补齐的列/索引/表必须可降级再升级（PG 升级路径的核心保障）。"""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    from bidcraft.migrations import __file__ as migrations_init

    engine = get_engine()
    plugin_cols = {
        "fail_streak", "auto_disabled", "mem_limit_mb", "cpu_seconds",
        "scope", "owner_id", "allow_private_net",
    }
    requirement_cols = {
        "page", "clause_no",
        "response_verdict", "response_verdict_label", "response_verdict_reason",
    }

    def columns(table: str) -> set[str]:
        return {column["name"] for column in inspect(engine).get_columns(table)}

    assert plugin_cols <= columns("plugins")
    assert requirement_cols <= columns("requirements")
    assert "owner_id" in columns("jobs")
    assert "pending_charges" in set(inspect(engine).get_table_names())

    cfg = Config()
    cfg.set_main_option("script_location", str(Path(migrations_init).parent))
    cfg.set_main_option(
        "sqlalchemy.url",
        engine.url.render_as_string(hide_password=False).replace("%", "%%"),
    )
    command.downgrade(cfg, "0008_job_queue_indexes")
    assert not (plugin_cols & columns("plugins"))
    assert not (requirement_cols & columns("requirements"))
    assert "owner_id" not in columns("jobs")
    assert "pending_charges" not in set(inspect(engine).get_table_names())

    command.upgrade(cfg, "head")
    assert plugin_cols <= columns("plugins")
    assert requirement_cols <= columns("requirements")
    assert "owner_id" in columns("jobs")
    assert "pending_charges" in set(inspect(engine).get_table_names())
    assert _version() == [HEAD]


def test_0010_backfills_owner_from_user_id_and_project(tmp_path, monkeypatch):
    """0009 只认 payload['owner_id']；0010 按运行时同款 COALESCE 链补全老行。"""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    from bidcraft.migrations import __file__ as migrations_init
    from bidcraft.models import Project

    home = tmp_path / ".bidcraft"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "home", home)
    db_file = home / "owner-backfill.sqlite"
    reset_engine_for_tests(f"sqlite+pysqlite:///{db_file}")
    try:
        init_db()
        engine = get_engine()
        cfg = Config()
        cfg.set_main_option("script_location", str(Path(migrations_init).parent))
        cfg.set_main_option(
            "sqlalchemy.url",
            engine.url.render_as_string(hide_password=False).replace("%", "%%"),
        )
        command.downgrade(cfg, "0008_job_queue_indexes")

        # 造两条 0009 回填不到的老行：只有 user_id / 只有 project_id。
        with engine.begin() as connection:
            connection.execute(
                Project.__table__.insert().values(
                    id="p-legacy", name="老项目", owner_id="u-from-project"
                )
            )
            # 显式列名写入"老行"：此时库还停在 0008，模型里新增的
            # refund_claimed 列并不存在，不能用 Job.__table__.insert()。
            legacy_job_sql = (
                "INSERT INTO jobs (id, project_id, kind, status, progress, message, "
                "payload, result, priority, attempts, max_attempts, created_at, updated_at) "
                "VALUES (:id, :project_id, 'generate', 'queued', 0, '', :payload, '{}', "
                "1, 0, 3, '2020-01-01 00:00:00', '2020-01-01 00:00:00')"
            )
            connection.execute(
                text(legacy_job_sql),
                {
                    "id": "legacy-user-id",
                    "project_id": None,
                    "payload": '{"user_id": "u-from-payload"}',
                },
            )
            connection.execute(
                text(legacy_job_sql),
                {
                    "id": "legacy-project-owner",
                    "project_id": "p-legacy",
                    "payload": "{}",
                },
            )

        command.upgrade(cfg, "head")

        with sqlite3.connect(db_file) as conn:
            owners = dict(conn.execute("SELECT id, owner_id FROM jobs").fetchall())
            version = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        assert owners["legacy-user-id"] == "u-from-payload"
        assert owners["legacy-project-owner"] == "u-from-project"
        assert version == HEAD
    finally:
        # 回到一个可用的文件库：内存库每连接独立，后续直接 import api/app 的
        # 测试会在 init_db() 里让 Alembic 连到空库而报 NoSuchTableError。
        scratch = tmp_path / ".bidcraft" / "after.sqlite"
        scratch.parent.mkdir(parents=True, exist_ok=True)
        reset_engine_for_tests(f"sqlite+pysqlite:///{scratch}")
        init_db()


def test_0011_stage3_accounting_columns_are_reversible(tmp_path, monkeypatch):
    """0011 的两列必须可降级移除、再升级恢复，且重复执行依然幂等。"""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    from bidcraft.migrations import __file__ as migrations_init
    from bidcraft.models import Job, PendingCharge

    home = tmp_path / ".bidcraft"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "home", home)
    db_file = home / "stage3.sqlite"
    reset_engine_for_tests(f"sqlite+pysqlite:///{db_file}")
    try:
        init_db()
        engine = get_engine()

        def columns(table: str) -> set[str]:
            with engine.connect() as connection:
                return {column["name"] for column in inspect(connection).get_columns(table)}

        # create_all 已按当前模型建出列；此时 revision 的 upgrade 必须是空操作。
        assert "sections_at_charge" in columns("pending_charges")
        assert "refund_claimed" in columns("jobs")

        cfg = Config()
        cfg.set_main_option("script_location", str(Path(migrations_init).parent))
        cfg.set_main_option(
            "sqlalchemy.url",
            engine.url.render_as_string(hide_password=False).replace("%", "%%"),
        )

        command.downgrade(cfg, "0010_batch1_billing_reliability")
        assert "sections_at_charge" not in columns("pending_charges")
        assert "refund_claimed" not in columns("jobs")

        command.upgrade(cfg, "head")
        assert "sections_at_charge" in columns("pending_charges")
        assert "refund_claimed" in columns("jobs")

        with engine.begin() as connection:
            connection.execute(
                Job.__table__.insert().values(
                    id="stage3-job", kind="generate", status="queued"
                )
            )
            connection.execute(
                PendingCharge.__table__.insert().values(
                    id="stage3-marker", user_id="u", project_id="p", credits=1, chapters=1
                )
            )

        with sqlite3.connect(db_file) as conn:
            assert conn.execute(
                "SELECT refund_claimed FROM jobs WHERE id = 'stage3-job'"
            ).fetchone() == (0,)
            assert conn.execute(
                "SELECT sections_at_charge FROM pending_charges WHERE id = 'stage3-marker'"
            ).fetchone() == (0,)

        # 再次 init_db + upgrade 都不得因列已存在而报错。
        init_db()
        command.upgrade(cfg, "head")
        assert "sections_at_charge" in columns("pending_charges")
        assert "refund_claimed" in columns("jobs")
        assert _version() == [HEAD]
    finally:
        # 回到一个可用的文件库：内存库每连接独立，后续直接 import api/app 的
        # 测试会在 init_db() 里让 Alembic 连到空库而报 NoSuchTableError。
        scratch = tmp_path / ".bidcraft" / "after.sqlite"
        scratch.parent.mkdir(parents=True, exist_ok=True)
        reset_engine_for_tests(f"sqlite+pysqlite:///{scratch}")
        init_db()


def test_0013_chapter_planning_table_is_reversible(db):
    """0013 的规划表/索引/唯一约束必须可降级再升级，且重复执行依然幂等。"""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    from bidcraft.migrations import __file__ as migrations_init

    engine = get_engine()
    expected_columns = {
        "id", "project_id", "node_id", "package_id", "version", "status",
        "objective", "raw_response", "model_id", "prompt_version",
        "user_instruction", "created_by", "confirmed_by", "created_at",
        "updated_at", "confirmed_at", "used_at", "score_points",
        "requirements", "conditions", "challenges", "strategy", "measures",
        "knowledge_refs", "fact_refs", "planned_tables", "planned_diagrams",
        "forbidden_assumptions", "quality_criteria", "user_adjustments",
        "validation_errors",
    }
    expected_indexes = {
        "ix_chapter_plans_project_node_status",
        "ix_chapter_plans_project_package",
    }

    def columns() -> set[str]:
        with engine.connect() as connection:
            return {c["name"] for c in inspect(connection).get_columns("chapter_plans")}

    def indexes() -> set[str]:
        with engine.connect() as connection:
            return {i["name"] for i in inspect(connection).get_indexes("chapter_plans") if i.get("name")}

    assert "chapter_plans" in set(inspect(engine).get_table_names())
    assert expected_columns <= columns()
    assert expected_indexes <= indexes()
    with engine.connect() as connection:
        uniques = {
            item["name"]
            for item in inspect(connection).get_unique_constraints("chapter_plans")
            if item.get("name")
        }
    assert "uq_chapter_plan_project_node_version" in uniques

    cfg = Config()
    cfg.set_main_option("script_location", str(Path(migrations_init).parent))
    cfg.set_main_option(
        "sqlalchemy.url",
        engine.url.render_as_string(hide_password=False).replace("%", "%%"),
    )

    command.downgrade(cfg, "0012_generation_lease")
    assert "chapter_plans" not in set(inspect(engine).get_table_names())

    command.upgrade(cfg, "head")
    assert "chapter_plans" in set(inspect(engine).get_table_names())
    assert expected_columns <= columns()
    assert expected_indexes <= indexes()

    # 幂等：create_all 已经建表后重复 upgrade 不得报错。
    init_db()
    command.upgrade(cfg, "head")
    assert expected_columns <= columns()
    assert _version() == [HEAD]


def test_0014_kb_asset_metadata_is_reversible_and_idempotent(db):
    """0014 的文档列/查重表必须可降级再升级，且历史行 review_status 保持 NULL。"""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    from bidcraft.db import session_scope
    from bidcraft.migrations import __file__ as migrations_init
    from bidcraft.models import KbDocument, KnowledgeBase

    engine = get_engine()
    asset_columns = {
        "structured", "review_status", "reviewed_by", "reviewed_at",
        "published_at", "rejected_reason", "source_file_id",
    }
    group_columns = {
        "id", "kb_id", "fingerprint", "similarity", "status", "reason",
        "created_by", "created_at", "reviewed_by", "reviewed_at",
    }
    member_columns = {"id", "group_id", "document_id", "score", "role"}

    def columns(table: str) -> set[str]:
        with engine.connect() as connection:
            return {c["name"] for c in inspect(connection).get_columns(table)}

    def indexes(table: str) -> set[str]:
        with engine.connect() as connection:
            return {
                item["name"]
                for item in inspect(connection).get_indexes(table)
                if item.get("name")
            }

    def uniques(table: str) -> set[str]:
        with engine.connect() as connection:
            return {
                item["name"]
                for item in inspect(connection).get_unique_constraints(table)
                if item.get("name")
            }

    tables = set(inspect(engine).get_table_names())
    assert asset_columns <= columns("kb_documents")
    assert {"kb_asset_duplicate_groups", "kb_asset_duplicate_members"} <= tables
    assert group_columns <= columns("kb_asset_duplicate_groups")
    assert member_columns <= columns("kb_asset_duplicate_members")
    assert {"ix_kb_asset_duplicate_groups_kb_id", "ix_kb_asset_duplicate_groups_kb_status"} <= indexes(
        "kb_asset_duplicate_groups"
    )
    assert {"ix_kb_asset_duplicate_members_group_id", "ix_kb_asset_duplicate_members_document_id"} <= indexes(
        "kb_asset_duplicate_members"
    )
    assert "uq_kb_asset_duplicate_group" in uniques("kb_asset_duplicate_groups")
    assert "uq_kb_asset_duplicate_member" in uniques("kb_asset_duplicate_members")

    # 历史行（未经资产抽取）的 review_status 必须是 NULL，而不是 server_default。
    with session_scope() as session:
        kb = KnowledgeBase(name="migration-asset-kb")
        session.add(kb)
        session.flush()
        session.add(KbDocument(kb_id=kb.id, source="legacy.pdf", status="ready"))
    with engine.connect() as connection:
        row = connection.execute(
            text("SELECT review_status FROM kb_documents WHERE source = 'legacy.pdf'")
        ).fetchone()
    assert row == (None,)

    cfg = Config()
    cfg.set_main_option("script_location", str(Path(migrations_init).parent))
    cfg.set_main_option(
        "sqlalchemy.url",
        engine.url.render_as_string(hide_password=False).replace("%", "%%"),
    )
    command.downgrade(cfg, "0013_chapter_planning")
    tables = set(inspect(engine).get_table_names())
    assert "kb_asset_duplicate_groups" not in tables
    assert "kb_asset_duplicate_members" not in tables
    assert not (asset_columns & columns("kb_documents"))

    command.upgrade(cfg, "head")
    tables = set(inspect(engine).get_table_names())
    assert {"kb_asset_duplicate_groups", "kb_asset_duplicate_members"} <= tables
    assert asset_columns <= columns("kb_documents")
    assert group_columns <= columns("kb_asset_duplicate_groups")
    assert member_columns <= columns("kb_asset_duplicate_members")

    # 幂等：create_all 已建列/表后，重复 init_db + upgrade 不得报错。
    init_db()
    command.upgrade(cfg, "head")
    assert asset_columns <= columns("kb_documents")
    assert {"kb_asset_duplicate_groups", "kb_asset_duplicate_members"} <= set(
        inspect(engine).get_table_names()
    )
    assert _version() == [HEAD]


def test_0015_fact_confirmation_is_reversible_and_idempotent(db):
    """0015 两列必须可降级再升级；历史事实不得被迁移伪造成已确认。"""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    from bidcraft.db import session_scope
    from bidcraft.migrations import __file__ as migrations_init
    from bidcraft.models import Project

    engine = get_engine()
    confirmation_columns = {"confirmed_by", "confirmed_at"}

    def columns() -> set[str]:
        with engine.connect() as connection:
            return {c["name"] for c in inspect(connection).get_columns("facts")}

    assert confirmation_columns <= columns()
    # 无 server_default：老行保持 NULL，不会被 DDL 盖章成确认过。
    with engine.connect() as connection:
        ddl = {
            row[1]: row[4]
            for row in connection.execute(text("PRAGMA table_info(facts)")).fetchall()
        }
    assert ddl["confirmed_by"] is None
    assert ddl["confirmed_at"] is None

    with session_scope() as session:
        session.add(Project(id="migration-fact-project", name="迁移事实项目"))
        session.flush()
        session.execute(
            text(
                "INSERT INTO facts (id, project_id, key, label, value, unit, status, "
                "confidence, required, source_file_id, source_page, source_quote, updated_at) "
                "VALUES ('legacy-fact', 'migration-fact-project', 'legacy', '', '老口径', '', "
                "'confirmed', 0.0, 0, NULL, 0, '', '2020-01-01 00:00:00')"
            )
        )
    with engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT confirmed_by, confirmed_at FROM facts "
                "WHERE key = 'legacy'"
            )
        ).fetchone()
    assert row == (None, None)

    cfg = Config()
    cfg.set_main_option("script_location", str(Path(migrations_init).parent))
    cfg.set_main_option(
        "sqlalchemy.url",
        engine.url.render_as_string(hide_password=False).replace("%", "%%"),
    )
    command.downgrade(cfg, "0014_kb_asset_metadata")
    assert not (confirmation_columns & columns())
    command.upgrade(cfg, "head")
    assert confirmation_columns <= columns()
    with engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT confirmed_by, confirmed_at FROM facts "
                "WHERE key = 'legacy'"
            )
        ).fetchone()
    assert row == (None, None)

    # create_all 已建列后重复 init_db + upgrade 均不得报错。
    init_db()
    command.upgrade(cfg, "head")
    assert confirmation_columns <= columns()
    assert _version() == [HEAD]


def test_0017_transaction_id_index_is_partial_reversible_and_idempotent(db):
    """非空交易号唯一索引：重复非空交易号被拒，空串可共存，降级可干净移除。"""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy.exc import IntegrityError

    from bidcraft.db import session_scope
    from bidcraft.migrations import __file__ as migrations_init
    from bidcraft.models import RechargeOrder, User

    index_name = "uq_recharge_orders_transaction_id_nonempty"
    engine = get_engine()

    def indexes() -> set[str]:
        with engine.connect() as connection:
            return {
                item["name"]
                for item in inspect(connection).get_indexes("recharge_orders")
                if item.get("name")
            }

    assert index_name in indexes()
    with sqlite3.connect(engine.url.database) as conn:
        ddl = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?", (index_name,)
        ).fetchone()[0]
    assert "UNIQUE INDEX" in ddl.upper()
    assert "WHERE transaction_id != ''" in ddl

    with session_scope() as session:
        session.add(User(id="migration-tx-user", username="migration-tx-user", password_hash="x"))
        session.flush()
        user_id = "migration-tx-user"
    with session_scope() as session:
        session.add(
            RechargeOrder(
                user_id=user_id,
                out_trade_no="MIG-TX-1",
                amount_cents=100,
                credits=1,
                status="paid",
                provider="wechat",
                transaction_id="MIG-DUP",
            )
        )
    insert_order = text(
        "INSERT INTO recharge_orders (id, user_id, out_trade_no, amount_cents, credits, "
        "status, provider, package_id, code_url, transaction_id, meta, created_at, updated_at) "
        "VALUES (:id, :user_id, :trade_no, 100, 1, :status, 'wechat', '', '', :txn, '{}', "
        "'2020-01-01 00:00:00', '2020-01-01 00:00:00')"
    )
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(
            insert_order,
            {
                "id": "mig-tx-2",
                "user_id": user_id,
                "trade_no": "MIG-TX-2",
                "status": "paid",
                "txn": "MIG-DUP",
            },
        )
    with engine.begin() as connection:
        for number in ("MIG-EMPTY-1", "MIG-EMPTY-2"):
            connection.execute(
                insert_order,
                {
                    "id": f"mig-{number}",
                    "user_id": user_id,
                    "trade_no": number,
                    "status": "pending",
                    "txn": "",
                },
            )

    cfg = Config()
    cfg.set_main_option("script_location", str(Path(migrations_init).parent))
    cfg.set_main_option(
        "sqlalchemy.url",
        engine.url.render_as_string(hide_password=False).replace("%", "%%"),
    )
    command.downgrade(cfg, "0016_fact_provenance")
    assert index_name not in indexes()
    command.upgrade(cfg, "head")
    assert index_name in indexes()

    # create_all 已建索引后重复 init_db + upgrade 不得报错。
    init_db()
    command.upgrade(cfg, "head")
    assert index_name in indexes()
    assert _version() == [HEAD]


def test_0016_fact_provenance_is_reversible_and_idempotent(db):
    """0016 两列必须可降级再升级；历史 NULL 必须仍按招标文件原文解释。"""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    from bidcraft.db import session_scope
    from bidcraft.migrations import __file__ as migrations_init
    from bidcraft.models import Project

    engine = get_engine()
    provenance_columns = {"provenance_kind", "supplier_note"}

    def columns() -> set[str]:
        with engine.connect() as connection:
            return {c["name"] for c in inspect(connection).get_columns("facts")}

    assert provenance_columns <= columns()
    # 无 server_default：历史行保持 NULL，不会被 DDL 伪造成用户补充说明。
    with engine.connect() as connection:
        ddl = {
            row[1]: row[4]
            for row in connection.execute(text("PRAGMA table_info(facts)")).fetchall()
        }
    assert ddl["provenance_kind"] is None
    assert ddl["supplier_note"] is None

    with session_scope() as session:
        session.add(Project(id="migration-fact-provenance", name="迁移来源事实项目"))
        session.flush()
        session.execute(
            text(
                "INSERT INTO facts (id, project_id, key, label, value, unit, status, "
                "confidence, required, source_file_id, source_page, source_quote, updated_at) "
                "VALUES ('legacy-provenance-fact', 'migration-fact-provenance', 'legacy_prov', "
                "'旧来源', '旧值', '', 'confirmed', 0.0, 0, NULL, 0, '', '2020-01-01 00:00:00')"
            )
        )
    with engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT provenance_kind, supplier_note FROM facts "
                "WHERE key = 'legacy_prov'"
            )
        ).fetchone()
    assert row == (None, None)

    cfg = Config()
    cfg.set_main_option("script_location", str(Path(migrations_init).parent))
    cfg.set_main_option(
        "sqlalchemy.url",
        engine.url.render_as_string(hide_password=False).replace("%", "%%"),
    )
    command.downgrade(cfg, "0015_fact_confirmation")
    assert not (provenance_columns & columns())
    command.upgrade(cfg, "head")
    assert provenance_columns <= columns()
    with engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT provenance_kind, supplier_note FROM facts "
                "WHERE key = 'legacy_prov'"
            )
        ).fetchone()
    assert row == (None, None)

    # create_all 已建列后重复 init_db + upgrade 均不得报错。
    init_db()
    command.upgrade(cfg, "head")
    assert provenance_columns <= columns()
    assert _version() == [HEAD]


def test_0018_file_checksums_is_reversible_and_idempotent(db):
    """0018 的 checksum 列必须可降级移除、再升级恢复；历史行保持空串（未知）。"""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    from bidcraft.db import session_scope
    from bidcraft.migrations import __file__ as migrations_init
    from bidcraft.models import User, UserDoc

    engine = get_engine()

    def columns() -> set[str]:
        with engine.connect() as connection:
            return {column["name"] for column in inspect(connection).get_columns("user_docs")}

    assert "checksum" in columns()
    with engine.connect() as connection:
        ddl = {
            row[1]: row[4]
            for row in connection.execute(text("PRAGMA table_info(user_docs)")).fetchall()
        }
    assert ddl["checksum"] == "''"

    cfg = Config()
    cfg.set_main_option("script_location", str(Path(migrations_init).parent))
    cfg.set_main_option(
        "sqlalchemy.url",
        engine.url.render_as_string(hide_password=False).replace("%", "%%"),
    )
    command.downgrade(cfg, "0017_transaction_id_unique")
    assert "checksum" not in columns()

    # 旧库阶段插入的文档行：升级后 checksum 为空串，读取端按「历史未记录」处理。
    with session_scope() as session:
        session.add(User(id="migration-doc-user", username="migration-doc-user", password_hash="x"))
        session.flush()
        session.add(
            UserDoc(
                id="legacy-doc",
                user_id="migration-doc-user",
                filename="legacy.txt",
                stored_path="/tmp/legacy.txt",
                size=0,
                mime="text/plain",
                status="ready",
            )
        )

    command.upgrade(cfg, "head")
    assert "checksum" in columns()
    with sqlite3.connect(engine.url.database) as conn:
        assert conn.execute(
            "SELECT checksum FROM user_docs WHERE id = 'legacy-doc'"
        ).fetchone() == ("",)

    init_db()
    command.upgrade(cfg, "head")
    assert "checksum" in columns()
    assert _version() == [HEAD]


# --------------------------------------------------------------------------- #
# v0.35.0 RC1：0031 暗标外键完整性（ORM 与迁移一致、幂等、项目/任务删除级联）
# --------------------------------------------------------------------------- #


def _seed_anonymization_rows(db_path: str | Path) -> str:
    import sqlite3

    con = sqlite3.connect(str(db_path))
    try:
        con.execute(
            "INSERT INTO projects (id, name, package, status, buyer, meta, is_template,"
            " created_at, updated_at) VALUES ('proj-1', 'P', 'pkg', 'draft', '', '{}', 0,"
            " '2026-01-01', '2026-01-01')"
        )
        con.execute(
            "INSERT INTO anonymization_jobs (id, project_id, source_kind, source_sha256,"
            " status, message, findings, counts, unchecked, rules_version, custom_terms,"
            " sanitized_stored_path, sanitized_filename, sanitized_sha256, residual,"
            " validation, report, report_markdown, passed, created_by, applied_by,"
            " created_at, updated_at) VALUES ('anon-1', 'proj-1', 'upload', '', 'scanned',"
            " '', '[]', '{}', '[]', 'v1', '[]', '', '', '', '[]', '{}', '{}', '', 0, '', '',"
            " '2026-01-01', '2026-01-01')"
        )
        con.execute(
            "INSERT INTO anonymization_findings (id, job_id, project_id, finding_id,"
            " category, risk, action, matched_text, placeholder, location, occurrences,"
            " rule_label, context, verdict, note, created_at)"
            " VALUES ('f-1', 'anon-1', 'proj-1', 'fid-1', 'company', 'high', 'replace',"
            " 'X', '', 'body:p0', 1, '', '', 'pending', '', '2026-01-01')"
        )
        con.commit()
    finally:
        con.close()
    return str(db_path)


def test_0031_legacy_tables_without_fks_get_constraints_and_cascade(tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config

    from bidcraft.migrations import __file__ as migrations_init

    home = tmp_path / ".bidcraft"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "home", home)
    db_file = home / "fk.sqlite"

    def _cfg():
        cfg = Config()
        cfg.set_main_option("script_location", str(Path(migrations_init).parent))
        cfg.set_main_option("sqlalchemy.url", f"sqlite+pysqlite:///{db_file}")
        return cfg

    reset_engine_for_tests(f"sqlite+pysqlite:///{db_file}")
    init_db()
    engine = get_engine()
    command.downgrade(_cfg(), "0024_personnel_cert_fields")
    # 模拟旧 0025 建出的无外键表
    import sqlite3

    con = sqlite3.connect(str(db_file))
    con.executescript(
        """
        CREATE TABLE anonymization_jobs (id VARCHAR(36) PRIMARY KEY, project_id VARCHAR(36) NOT NULL,
          source_kind VARCHAR(20) NOT NULL DEFAULT 'upload', source_file_id VARCHAR(36) NOT NULL DEFAULT '',
          source_filename VARCHAR(255) NOT NULL DEFAULT '', source_stored_path VARCHAR(1000) NOT NULL DEFAULT '',
          source_sha256 VARCHAR(64) NOT NULL DEFAULT '', source_size INTEGER NOT NULL DEFAULT 0,
          status VARCHAR(20) NOT NULL DEFAULT 'queued', message TEXT NOT NULL DEFAULT '',
          findings JSON, counts JSON, unchecked JSON, rules_version VARCHAR(40) NOT NULL DEFAULT '',
          custom_terms JSON, sanitized_stored_path VARCHAR(1000) NOT NULL DEFAULT '',
          sanitized_filename VARCHAR(255) NOT NULL DEFAULT '', sanitized_sha256 VARCHAR(64) NOT NULL DEFAULT '',
          residual JSON, validation JSON, report JSON, report_markdown TEXT NOT NULL DEFAULT '',
          passed BOOLEAN NOT NULL DEFAULT 0, created_by VARCHAR(80) NOT NULL DEFAULT '',
          applied_by VARCHAR(80) NOT NULL DEFAULT '', applied_at DATETIME, created_at DATETIME, updated_at DATETIME);
        CREATE TABLE anonymization_findings (id VARCHAR(36) PRIMARY KEY, job_id VARCHAR(36) NOT NULL,
          project_id VARCHAR(36) NOT NULL, finding_id VARCHAR(40) NOT NULL DEFAULT '',
          category VARCHAR(40) NOT NULL DEFAULT '', risk VARCHAR(12) NOT NULL DEFAULT 'medium',
          action VARCHAR(16) NOT NULL DEFAULT 'replace', matched_text TEXT NOT NULL DEFAULT '',
          placeholder VARCHAR(120) NOT NULL DEFAULT '', location VARCHAR(255) NOT NULL DEFAULT '',
          occurrences INTEGER NOT NULL DEFAULT 1, rule_label VARCHAR(120) NOT NULL DEFAULT '',
          context TEXT NOT NULL DEFAULT '', verdict VARCHAR(16) NOT NULL DEFAULT 'pending',
          note TEXT NOT NULL DEFAULT '', confirmed_by VARCHAR(80), confirmed_at DATETIME,
          created_at DATETIME, CONSTRAINT uq_anonymization_job_finding UNIQUE (job_id, finding_id));
        CREATE INDEX ix_anonymization_jobs_project_id ON anonymization_jobs(project_id);
        CREATE INDEX ix_anonymization_jobs_status ON anonymization_jobs(status);
        CREATE INDEX ix_anonymization_jobs_project_status ON anonymization_jobs(project_id, status);
        CREATE INDEX ix_anonymization_findings_job_id ON anonymization_findings(job_id);
        CREATE INDEX ix_anonymization_findings_project_id ON anonymization_findings(project_id);
        CREATE INDEX ix_anonymization_findings_verdict ON anonymization_findings(verdict);
        CREATE INDEX ix_anonymization_findings_job_risk ON anonymization_findings(job_id, risk);
        """
    )
    con.close()
    _seed_anonymization_rows(db_file)
    reset_engine_for_tests(f"sqlite+pysqlite:///{db_file}")
    command.upgrade(_cfg(), "head")

    def fks(table):
        # Alembic 用独立连接跑 DDL；这里必须回收应用连接池，否则读到旧 schema。
        get_engine().dispose()
        return {
            (tuple(fk["constrained_columns"]), fk["referred_table"])
            for fk in inspect(get_engine()).get_foreign_keys(table)
        }

    assert fks("anonymization_jobs") == {(("project_id",), "projects")}
    assert fks("anonymization_findings") == {
        (("job_id",), "anonymization_jobs"),
        (("project_id",), "projects"),
    }
    # 数据不丢失
    engine.dispose()
    with get_engine().connect() as conn:
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM anonymization_findings").scalar() == 1
    # 幂等重复 upgrade
    command.upgrade(_cfg(), "head")
    # 外键删除策略：删 job 级联删 finding（仅当 PRAGMA foreign_keys=ON）
    import sqlite3 as _sq

    raw = _sq.connect(str(db_file))
    raw.execute("PRAGMA foreign_keys=ON")
    raw.execute("DELETE FROM anonymization_findings")
    raw.execute("DELETE FROM anonymization_jobs")
    raw.execute("DELETE FROM projects WHERE id='proj-1'")
    raw.commit()
    raw.close()
    # downgrade 移除外键后再 upgrade 恢复
    command.downgrade(_cfg(), "0030_quality_remediation")
    assert fks("anonymization_jobs") == set()
    command.upgrade(_cfg(), "head")
    assert len(fks("anonymization_findings")) == 2
    assert _version() == [HEAD]
    # 回到干净库，供后续用例使用
    scratch = home / "after.sqlite"
    reset_engine_for_tests(f"sqlite+pysqlite:///{scratch}")
    init_db()


def test_0031_create_all_matches_orm_foreign_keys(tmp_path, monkeypatch):
    home = tmp_path / ".bidcraft"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "home", home)
    reset_engine_for_tests(f"sqlite+pysqlite:///{home / 'fresh.sqlite'}")
    init_db()
    inspector = inspect(get_engine())
    jobs = {(tuple(f["constrained_columns"]), f["referred_table"]) for f in inspector.get_foreign_keys("anonymization_jobs")}
    findings = {(tuple(f["constrained_columns"]), f["referred_table"]) for f in inspector.get_foreign_keys("anonymization_findings")}
    assert jobs == {(("project_id",), "projects")}
    assert findings == {(("job_id",), "anonymization_jobs"), (("project_id",), "projects")}
    # 与 ORM 模型定义比对
    from bidcraft import models

    def orm_fks(table):
        return {
            (tuple(c.name for c in fk.columns), fk.elements[0].column.table.name)
            for fk in table.foreign_key_constraints
        }

    assert jobs == orm_fks(models.AnonymizationJob.__table__)
    assert findings == orm_fks(models.AnonymizationFinding.__table__)


# --------------------------------------------------------------------------- #
# v0.35.3 P1-01：0031 SQLite / PostgreSQL 同语义（孤儿行检测、跳过策略、
# 结果可追溯、PRAGMA foreign_key_check、异常恢复 PRAGMA、不留半重建表）
# --------------------------------------------------------------------------- #

_LEGACY_0025_DDL = """
CREATE TABLE anonymization_jobs (id VARCHAR(36) PRIMARY KEY, project_id VARCHAR(36) NOT NULL,
  source_kind VARCHAR(20) NOT NULL DEFAULT 'upload', source_file_id VARCHAR(36) NOT NULL DEFAULT '',
  source_filename VARCHAR(255) NOT NULL DEFAULT '', source_stored_path VARCHAR(1000) NOT NULL DEFAULT '',
  source_sha256 VARCHAR(64) NOT NULL DEFAULT '', source_size INTEGER NOT NULL DEFAULT 0,
  status VARCHAR(20) NOT NULL DEFAULT 'queued', message TEXT NOT NULL DEFAULT '',
  findings JSON, counts JSON, unchecked JSON, rules_version VARCHAR(40) NOT NULL DEFAULT '',
  custom_terms JSON, sanitized_stored_path VARCHAR(1000) NOT NULL DEFAULT '',
  sanitized_filename VARCHAR(255) NOT NULL DEFAULT '', sanitized_sha256 VARCHAR(64) NOT NULL DEFAULT '',
  residual JSON, validation JSON, report JSON, report_markdown TEXT NOT NULL DEFAULT '',
  passed BOOLEAN NOT NULL DEFAULT 0, created_by VARCHAR(80) NOT NULL DEFAULT '',
  applied_by VARCHAR(80) NOT NULL DEFAULT '', applied_at DATETIME, created_at DATETIME, updated_at DATETIME);
CREATE TABLE anonymization_findings (id VARCHAR(36) PRIMARY KEY, job_id VARCHAR(36) NOT NULL,
  project_id VARCHAR(36) NOT NULL, finding_id VARCHAR(40) NOT NULL DEFAULT '',
  category VARCHAR(40) NOT NULL DEFAULT '', risk VARCHAR(12) NOT NULL DEFAULT 'medium',
  action VARCHAR(16) NOT NULL DEFAULT 'replace', matched_text TEXT NOT NULL DEFAULT '',
  placeholder VARCHAR(120) NOT NULL DEFAULT '', location VARCHAR(255) NOT NULL DEFAULT '',
  occurrences INTEGER NOT NULL DEFAULT 1, rule_label VARCHAR(120) NOT NULL DEFAULT '',
  context TEXT NOT NULL DEFAULT '', verdict VARCHAR(16) NOT NULL DEFAULT 'pending',
  note TEXT NOT NULL DEFAULT '', confirmed_by VARCHAR(80), confirmed_at DATETIME,
  created_at DATETIME, CONSTRAINT uq_anonymization_job_finding UNIQUE (job_id, finding_id));
CREATE INDEX ix_anonymization_jobs_project_id ON anonymization_jobs(project_id);
CREATE INDEX ix_anonymization_jobs_status ON anonymization_jobs(status);
CREATE INDEX ix_anonymization_jobs_project_status ON anonymization_jobs(project_id, status);
CREATE INDEX ix_anonymization_findings_job_id ON anonymization_findings(job_id);
CREATE INDEX ix_anonymization_findings_project_id ON anonymization_findings(project_id);
CREATE INDEX ix_anonymization_findings_verdict ON anonymization_findings(verdict);
CREATE INDEX ix_anonymization_findings_job_risk ON anonymization_findings(job_id, risk);
"""


def _prepare_legacy_anonymization_db(tmp_path, monkeypatch, *, project_id: str = "proj-1"):
    """建出 0024 结构 + 无外键的旧 0025 暗标表 + 指定项目行。返回 (home, db_file, cfg_fn)。"""

    from alembic import command
    from alembic.config import Config

    from bidcraft.migrations import __file__ as migrations_init

    home = tmp_path / ".bidcraft"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "home", home)
    db_file = home / "fk.sqlite"

    def _cfg():
        cfg = Config()
        cfg.set_main_option("script_location", str(Path(migrations_init).parent))
        cfg.set_main_option("sqlalchemy.url", f"sqlite+pysqlite:///{db_file}")
        return cfg

    reset_engine_for_tests(f"sqlite+pysqlite:///{db_file}")
    init_db()
    get_engine().dispose()
    command.downgrade(_cfg(), "0024_personnel_cert_fields")
    con = sqlite3.connect(str(db_file))
    con.executescript(_LEGACY_0025_DDL)
    con.execute(
        "INSERT INTO projects (id, name, package, status, buyer, meta, is_template,"
        " created_at, updated_at) VALUES (?, 'P', 'pkg', 'draft', '', '{}', 0,"
        " '2026-01-01', '2026-01-01')",
        (project_id,),
    )
    # 合法 job + finding
    con.execute(
        "INSERT INTO anonymization_jobs (id, project_id, source_kind, source_sha256,"
        " status, message, findings, counts, unchecked, rules_version, custom_terms,"
        " sanitized_stored_path, sanitized_filename, sanitized_sha256, residual,"
        " validation, report, report_markdown, passed, created_by, applied_by,"
        " created_at, updated_at) VALUES ('anon-1', ?, 'upload', '', 'scanned',"
        " '', '[]', '{}', '[]', 'v1', '[]', '', '', '', '[]', '{}', '{}', '', 0, '', '',"
        " '2026-01-01', '2026-01-01')",
        (project_id,),
    )
    con.execute(
        "INSERT INTO anonymization_findings (id, job_id, project_id, finding_id,"
        " category, risk, action, matched_text, placeholder, location, occurrences,"
        " rule_label, context, verdict, note, created_at)"
        " VALUES ('f-1', 'anon-1', ?, 'fid-1', 'company', 'high', 'replace',"
        " 'X', '', 'body:p0', 1, '', '', 'pending', '', '2026-01-01')",
        (project_id,),
    )
    con.commit()
    con.close()
    reset_engine_for_tests(f"sqlite+pysqlite:///{db_file}")
    return home, db_file, _cfg


def _sqlite_fk_tuples(db_file):
    get_engine().dispose()
    return {
        table: {
            (tuple(fk["constrained_columns"]), fk["referred_table"])
            for fk in inspect(get_engine()).get_foreign_keys(table)
        }
        for table in ("anonymization_jobs", "anonymization_findings")
    }


def _migration_results(db_file, direction: str = "upgrade"):
    import json as _json

    con = sqlite3.connect(str(db_file))
    try:
        rows = con.execute(
            "SELECT table_name, parent_table, local_column, orphan_count, result, detail"
            " FROM anon_fk_migration_results WHERE direction = ? ORDER BY rowid",
            (direction,),
        ).fetchall()
    finally:
        con.close()
    return [
        {
            "table": r[0],
            "parent": r[1],
            "column": r[2],
            "orphans": r[3],
            "result": r[4],
            "detail": _json.loads(r[5]) if r[5] else {},
        }
        for r in rows
    ]


def test_0031_sqlite_no_orphans_records_results_and_fk_check_clean(tmp_path, monkeypatch):
    from alembic import command

    _home, db_file, cfg = _prepare_legacy_anonymization_db(tmp_path, monkeypatch)
    command.upgrade(cfg(), "head")
    fks = _sqlite_fk_tuples(db_file)
    assert fks["anonymization_jobs"] == {(("project_id",), "projects")}
    assert fks["anonymization_findings"] == {
        (("job_id",), "anonymization_jobs"),
        (("project_id",), "projects"),
    }
    results = _migration_results(db_file)
    created = {(r["table"], r["column"]) for r in results if r["result"] == "created"}
    assert created == {
        ("anonymization_jobs", "project_id"),
        ("anonymization_findings", "job_id"),
        ("anonymization_findings", "project_id"),
    }
    assert all(r["orphans"] == 0 for r in results if r["table"] != "*")
    check_rows = [r for r in results if r["result"] in {"foreign_key_check_ok", "foreign_key_check_violations"}]
    assert check_rows and check_rows[0]["result"] == "foreign_key_check_ok"
    assert check_rows[0]["detail"]["violations"] == []
    # 数据保留
    con = sqlite3.connect(str(db_file))
    try:
        assert con.execute("SELECT COUNT(*) FROM anonymization_jobs").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM anonymization_findings").fetchone()[0] == 1
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        con.close()


def test_0031_sqlite_orphans_keep_data_skip_only_bad_fk_and_record(tmp_path, monkeypatch):
    from alembic import command

    _home, db_file, cfg = _prepare_legacy_anonymization_db(tmp_path, monkeypatch)
    con = sqlite3.connect(str(db_file))
    # 孤儿 job（project_id 不存在）与孤儿 finding（job_id 和 project_id 都不存在）
    con.execute(
        "INSERT INTO anonymization_jobs (id, project_id, source_kind, source_sha256,"
        " status, message, findings, counts, unchecked, rules_version, custom_terms,"
        " sanitized_stored_path, sanitized_filename, sanitized_sha256, residual,"
        " validation, report, report_markdown, passed, created_by, applied_by,"
        " created_at, updated_at) VALUES ('anon-orphan', 'ghost-proj', 'upload', '', 'scanned',"
        " '', '[]', '{}', '[]', 'v1', '[]', '', '', '', '[]', '{}', '{}', '', 0, '', '',"
        " '2026-01-01', '2026-01-01')"
    )
    con.execute(
        "INSERT INTO anonymization_findings (id, job_id, project_id, finding_id,"
        " category, risk, action, matched_text, placeholder, location, occurrences,"
        " rule_label, context, verdict, note, created_at)"
        " VALUES ('f-orphan', 'ghost-job', 'ghost-proj', 'fid-2', 'company', 'high', 'replace',"
        " 'X', '', 'body:p0', 1, '', '', 'pending', '', '2026-01-01')"
    )
    con.commit()
    con.close()
    counts_before = {}
    con = sqlite3.connect(str(db_file))
    for table in ("anonymization_jobs", "anonymization_findings"):
        counts_before[table] = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    con.close()

    command.upgrade(cfg(), "head")

    fks = _sqlite_fk_tuples(db_file)
    # 孤儿行导致两个表的外键全部跳过（jobs.project_id 有孤儿 → 跳过；
    # findings.job_id 有孤儿 → 跳过；findings.project_id 有孤儿 → 跳过）
    assert fks["anonymization_jobs"] == set()
    assert fks["anonymization_findings"] == set()
    # 历史数据一条不删
    con = sqlite3.connect(str(db_file))
    try:
        for table in ("anonymization_jobs", "anonymization_findings"):
            assert con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == counts_before[table]
        assert con.execute(
            "SELECT COUNT(*) FROM anonymization_jobs WHERE id='anon-orphan'"
        ).fetchone()[0] == 1
    finally:
        con.close()
    results = _migration_results(db_file)
    skipped = {(r["table"], r["column"]): r for r in results if r["result"] == "skipped_orphans"}
    assert set(skipped) == {
        ("anonymization_jobs", "project_id"),
        ("anonymization_findings", "job_id"),
        ("anonymization_findings", "project_id"),
    }
    assert skipped[("anonymization_jobs", "project_id")]["orphans"] == 1
    assert skipped[("anonymization_findings", "job_id")]["orphans"] == 1
    # SQLite 整表重建：f-orphan 的 project_id='ghost-proj' 与 f-1 的 'proj-1' →
    # 仅 orphan finding 计数（合法 finding 的 project_id 存在）
    assert skipped[("anonymization_findings", "project_id")]["orphans"] == 1
    assert all(r["detail"]["fk_created"] is False for r in skipped.values())
    check_rows = [r for r in results if r["result"] == "foreign_key_check_violations"]
    assert len(check_rows) == 1
    assert len(check_rows[0]["detail"]["violations"]) >= 1
    violation_tables = {v["table"] for v in check_rows[0]["detail"]["violations"]}
    assert violation_tables == {"anonymization_jobs", "anonymization_findings"}
    assert _version() == [HEAD]
    # 幂等：再次 upgrade 不报错，结构与数据不变
    command.upgrade(cfg(), "head")
    fks_again = _sqlite_fk_tuples(db_file)
    assert fks_again == fks
    # downgrade→upgrade 仍保留孤儿数据
    command.downgrade(cfg(), "0030_quality_remediation")
    command.upgrade(cfg(), "head")
    con = sqlite3.connect(str(db_file))
    try:
        assert con.execute("SELECT COUNT(*) FROM anonymization_jobs").fetchone()[0] == counts_before["anonymization_jobs"]
    finally:
        con.close()


def test_0031_sqlite_partial_orphans_keep_valid_fks_only(tmp_path, monkeypatch):
    """只有 findings.job_id 存在孤儿：jobs 外键与 findings.project_id 外键仍正常建立。"""

    from alembic import command

    _home, db_file, cfg = _prepare_legacy_anonymization_db(tmp_path, monkeypatch)
    con = sqlite3.connect(str(db_file))
    con.execute(
        "INSERT INTO anonymization_findings (id, job_id, project_id, finding_id,"
        " category, risk, action, matched_text, placeholder, location, occurrences,"
        " rule_label, context, verdict, note, created_at)"
        " VALUES ('f-orphan-job', 'ghost-job', 'proj-1', 'fid-3', 'company', 'high', 'replace',"
        " 'X', '', 'body:p0', 1, '', '', 'pending', '', '2026-01-01')"
    )
    con.commit()
    con.close()
    command.upgrade(cfg(), "head")
    fks = _sqlite_fk_tuples(db_file)
    assert fks["anonymization_jobs"] == {(("project_id",), "projects")}
    assert fks["anonymization_findings"] == {(("project_id",), "projects")}
    results = _migration_results(db_file)
    by_key = {(r["table"], r["column"]): r for r in results if r["table"] != "*"}
    assert by_key[("anonymization_jobs", "project_id")]["result"] == "created"
    assert by_key[("anonymization_findings", "project_id")]["result"] == "created"
    assert by_key[("anonymization_findings", "job_id")]["result"] == "skipped_orphans"
    assert by_key[("anonymization_findings", "job_id")]["orphans"] == 1
    con = sqlite3.connect(str(db_file))
    try:
        assert con.execute("SELECT COUNT(*) FROM anonymization_findings WHERE id='f-orphan-job'").fetchone()[0] == 1
    finally:
        con.close()


def test_0031_sqlite_midway_error_restores_pragma_and_leaves_no_partial_table(tmp_path, monkeypatch):
    """重建中途失败：恢复 PRAGMA foreign_keys 原值、不留半重建表、数据完整。

    使用 AUTOCOMMIT 连接（PRAGMA 必然生效）验证 finally 恢复逻辑；真实 Alembic
    事务路径由 upgrade/downgrade 用例覆盖。
    """

    import importlib

    from alembic import command
    from sqlalchemy import create_engine
    from sqlalchemy.schema import CreateTable

    _home, db_file, cfg = _prepare_legacy_anonymization_db(tmp_path, monkeypatch)
    fk_module = importlib.import_module(
        "bidcraft.migrations.versions.0031_anonymization_fk_integrity"
    )
    engine = create_engine(f"sqlite+pysqlite:///{db_file}")
    bind = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    bind.exec_driver_sql("PRAGMA foreign_keys=ON")
    pragma_before = bind.exec_driver_sql("PRAGMA foreign_keys").scalar()
    assert pragma_before == 1

    pragma_statements: list[str] = []
    real_driver_execute = bind.exec_driver_sql

    def recording_exec_driver_sql(statement, *args, **kwargs):
        if isinstance(statement, str) and statement.startswith("PRAGMA foreign_keys"):
            pragma_statements.append(statement)
        return real_driver_execute(statement, *args, **kwargs)

    bind.exec_driver_sql = recording_exec_driver_sql  # type: ignore[method-assign]
    real_bind_execute = bind.execute

    def failing_execute(statement, *args, **kwargs):
        if isinstance(statement, CreateTable) and getattr(statement.element, "name", "") == (
            "anonymization_jobs__fk_rebuild"
        ):
            raise RuntimeError("simulated rebuild failure")
        return real_bind_execute(statement, *args, **kwargs)

    bind.execute = failing_execute  # type: ignore[method-assign]
    try:
        try:
            fk_module._rebuild_table_authoritative(bind, "anonymization_jobs", with_fks=True)
        except RuntimeError as exc:
            assert "simulated rebuild failure" in str(exc)
        else:  # pragma: no cover
            raise AssertionError("expected rebuild failure")
        # 异常路径：进入前关闭（OFF），finally 必须恢复进入前的原值（ON）
        assert pragma_statements[0] == "PRAGMA foreign_keys"  # 读取进入前状态
        assert "PRAGMA foreign_keys=OFF" in pragma_statements
        assert pragma_statements[-1] == "PRAGMA foreign_keys=ON"
        assert bind.exec_driver_sql("PRAGMA foreign_keys").scalar() == pragma_before
        tables = {
            row[0]
            for row in bind.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert "anonymization_jobs__fk_rebuild" not in tables
        assert "anonymization_jobs" in tables
        fks = {
            (tuple(f["constrained_columns"]), f["referred_table"])
            for f in inspect(bind).get_foreign_keys("anonymization_jobs")
        }
        assert fks == set(), "失败后表结构应保持原样（无外键、无半重建）"
        assert bind.exec_driver_sql("SELECT COUNT(*) FROM anonymization_jobs").scalar() == 1
        # 正常路径：成功重建后外键建立、数据完整、PRAGMA 恢复原值
        bind.execute = real_bind_execute  # type: ignore[method-assign]
        fk_module._rebuild_table_authoritative(bind, "anonymization_jobs", with_fks=True)
        assert bind.exec_driver_sql("SELECT COUNT(*) FROM anonymization_jobs").scalar() == 1
        assert bind.exec_driver_sql("PRAGMA foreign_keys").scalar() == pragma_before
        fks = {
            (tuple(f["constrained_columns"]), f["referred_table"])
            for f in inspect(bind).get_foreign_keys("anonymization_jobs")
        }
        assert fks == {(("project_id",), "projects")}
        # 外键真实生效：开启检查后插入孤儿必须被拒（证明约束真实存在）
        try:
            bind.exec_driver_sql(
                "INSERT INTO anonymization_jobs (id, project_id, source_kind, source_file_id,"
                " source_filename, source_stored_path, source_sha256, source_size, status,"
                " message, findings, counts, unchecked, rules_version, custom_terms,"
                " sanitized_stored_path, sanitized_filename, sanitized_sha256, residual,"
                " validation, report, report_markdown, passed, created_by, applied_by,"
                " created_at, updated_at) VALUES ('x-1', 'ghost-proj', 'upload', '', '', '',"
                " '', 0, 'scanned', '', '[]', '{}', '[]', 'v1', '[]', '', '', '', '[]',"
                " '{}', '{}', '', 0, '', '', '2026-01-01', '2026-01-01')"
            )
            raise AssertionError("外键未生效：孤儿插入成功")
        except Exception as exc:  # noqa: BLE001
            assert "FOREIGN KEY" in str(exc).upper()
    finally:
        bind.exec_driver_sql = real_driver_execute  # type: ignore[method-assign]
        bind.close()
        engine.dispose()

    # 真实 Alembic 链路：升级 head 仍可通过（结构完整）
    command.upgrade(cfg(), "head")
    assert _version() == [HEAD]
    fks = _sqlite_fk_tuples(db_file)
    assert fks["anonymization_jobs"] == {(("project_id",), "projects")}
