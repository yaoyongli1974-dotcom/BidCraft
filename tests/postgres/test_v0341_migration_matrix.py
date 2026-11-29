"""Phase 4：真实 PostgreSQL 上的迁移兼容矩阵（0016 → 0018）。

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
V033_HEAD = "0016_fact_provenance"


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


def _cols(pg_engine, table):
    return {c["name"] for c in inspect(pg_engine).get_columns(table)}


def _indexes(pg_engine, table):
    return {i["name"] for i in inspect(pg_engine).get_indexes(table) if i.get("name")}


def _raw_insert(c, table_name, **overrides):
    """裸 SQL 插入历史行，补齐所有无服务端默认值的 NOT NULL 列（同 SQLite 矩阵）。"""
    import sqlalchemy as sa

    from bidcraft.models import Base

    table = Base.metadata.tables[table_name]
    values: dict[str, object] = {}
    for col in table.columns:
        if col.name in overrides:
            values[col.name] = overrides[col.name]
        elif col.nullable or col.server_default is not None:
            continue
        elif isinstance(col.type, sa.Integer) and not isinstance(col.type, sa.Boolean):
            values[col.name] = 0
        elif isinstance(col.type, sa.Boolean):
            values[col.name] = False
        elif isinstance(col.type, sa.DateTime):
            values[col.name] = "2023-06-01 00:00:00"
        elif isinstance(col.type, sa.JSON):
            values[col.name] = "{}"
        else:
            values[col.name] = ""
    names = list(values)
    sql = (
        f"INSERT INTO {table_name} ({', '.join(names)}) "
        f"VALUES ({', '.join(':' + n for n in names)})"
    )
    c.execute(text(sql), values)


def _seed(pg_engine):
    stamp = "2023-06-01 00:00:00"
    with pg_engine.begin() as c:
        _raw_insert(c, "users", id="u-1", username="legacy", password_hash="x",
                    credits=12, created_at=stamp, updated_at=stamp)
        _raw_insert(c, "recharge_orders", id="o-paid", user_id="u-1",
                    out_trade_no="legacy-paid", amount_cents=1000, credits=10,
                    status="paid", provider="wechat", transaction_id="wx-paid-pg",
                    created_at=stamp, updated_at=stamp)
        _raw_insert(c, "recharge_orders", id="o-pending", user_id="u-1",
                    out_trade_no="legacy-pending", amount_cents=2000, credits=20,
                    status="pending", provider="wechat", transaction_id="",
                    created_at=stamp, updated_at=stamp)
        _raw_insert(c, "credit_transactions", id="tx-1", user_id="u-1", amount=10,
                    kind="recharge", created_at=stamp)
        _raw_insert(c, "redeem_codes", id="rc-1", code="LEGACY-PG", credits=5,
                    created_at=stamp)
        _raw_insert(c, "user_docs", id="doc-1", user_id="u-1", filename="old.pdf",
                    stored_path="/tmp/old.pdf", size=10, mime="application/pdf",
                    status="ready", error="", created_at=stamp, updated_at=stamp)
        _raw_insert(c, "jobs", id="j-1", kind="generation", status="done",
                    created_at=stamp, updated_at=stamp)
        _raw_insert(c, "pending_charges", id="pc-1", user_id="u-1", project_id="p-1",
                    credits=6, chapters=3, sections_at_charge=0, status="cleared",
                    created_at=stamp, updated_at=stamp)
        _raw_insert(c, "generation_leases", project_id="p-1", token="tok-1",
                    expires_at="2030-01-01 00:00:00", created_at=stamp, updated_at=stamp)
        _raw_insert(c, "enterprises", id="e-1", name="Legacy Org PG", owner_id="u-1",
                    created_at=stamp, updated_at=stamp)
        _raw_insert(c, "enterprise_members", id="em-1", enterprise_id="e-1",
                    user_id="u-1", role="owner", created_at=stamp)


def _assert_intact(pg_engine):
    with pg_engine.connect() as c:
        assert c.execute(text("SELECT credits FROM users WHERE id='u-1'")).scalar_one() == 12
        assert c.execute(
            text("SELECT COUNT(*) FROM recharge_orders WHERE user_id='u-1'")
        ).scalar_one() == 2
        assert c.execute(
            text("SELECT code FROM redeem_codes WHERE id='rc-1'")
        ).scalar_one() == "LEGACY-PG"
        assert c.execute(text("SELECT status FROM jobs WHERE id='j-1'")).scalar_one() == "done"
        assert c.execute(
            text("SELECT status FROM pending_charges WHERE id='pc-1'")
        ).scalar_one() == "cleared"
        assert c.execute(
            text("SELECT token FROM generation_leases WHERE project_id='p-1'")
        ).scalar_one() == "tok-1"
        assert c.execute(
            text("SELECT name FROM enterprises WHERE id='e-1'")
        ).scalar_one() == "Legacy Org PG"
        assert c.execute(
            text("SELECT role FROM enterprise_members WHERE id='em-1'")
        ).scalar_one() == "owner"


def test_pg_migration_matrix_v033x_history_roundtrip(pg_engine):
    """0016 → head → 0016 → head：真实 PG DDL 可逆，历史业务数据零丢失。"""
    from alembic import command

    cfg = _cfg(pg_engine)
    try:
        command.upgrade(cfg, "head")
        assert _version(pg_engine) == HEAD
        command.downgrade(cfg, V033_HEAD)
        assert _version(pg_engine) == V033_HEAD
        assert "checksum" not in _cols(pg_engine, "user_docs")
        assert "uq_recharge_orders_transaction_id_nonempty" not in _indexes(
            pg_engine, "recharge_orders"
        )
        _seed(pg_engine)

        command.upgrade(cfg, "head")
        assert _version(pg_engine) == HEAD
        assert "checksum" in _cols(pg_engine, "user_docs")
        assert "uq_recharge_orders_transaction_id_nonempty" in _indexes(
            pg_engine, "recharge_orders"
        )
        _assert_intact(pg_engine)

        command.downgrade(cfg, V033_HEAD)
        assert "checksum" not in _cols(pg_engine, "user_docs")
        _assert_intact(pg_engine)
        command.upgrade(cfg, "head")
        assert _version(pg_engine) == HEAD
        _assert_intact(pg_engine)
    finally:
        command.upgrade(cfg, "head")
