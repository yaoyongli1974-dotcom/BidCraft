"""Phase 4：迁移兼容矩阵（SQLite）— v0.33.x(0016) → v0.34.1(0018)。

覆盖空库建链、历史业务数据升级保留、降级再升级幂等、0017 重复交易号防护。
历史 revision 0001-0016 一律只读，不编辑、不重写。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from bidcraft.config import settings
from bidcraft.db import get_engine, init_db, reset_engine_for_tests

pytestmark = pytest.mark.usefixtures("db")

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


def _cfg(engine):
    from alembic.config import Config

    from bidcraft.migrations import __file__ as migrations_init

    cfg = Config()
    cfg.set_main_option("script_location", str(Path(migrations_init).parent))
    cfg.set_main_option(
        "sqlalchemy.url",
        engine.url.render_as_string(hide_password=False).replace("%", "%%"),
    )
    return cfg


def _version(engine):
    from sqlalchemy import text

    with engine.connect() as connection:
        return connection.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one()


def _cols(engine, table):
    from sqlalchemy import inspect

    return {c["name"] for c in inspect(engine).get_columns(table)}


def _indexes(engine, table):
    from sqlalchemy import inspect

    return {i["name"] for i in inspect(engine).get_indexes(table) if i.get("name")}


def _raw_insert(c, table_name, **overrides):
    """用原始 SQL 插入历史行，补齐所有无服务端默认值的 NOT NULL 列。

    0016 schema 早于模型的部分 Python 默认值；Core/ORM 默认值不会作用于裸 SQL，
    因此按列类型填入中性值，仅覆盖用例真正关心的字段。
    """
    import sqlalchemy as sa
    from sqlalchemy import text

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


def _seed_history(engine, *, duplicate_txn=False):
    """在 0016 schema 下写入横跨账务/文件/任务/企业的历史数据。"""

    stamp = "2023-06-01 00:00:00"
    txn2 = "wx-paid-1"  # 与首笔 paid 订单相同 → 0017 必须拒绝建唯一索引
    with engine.begin() as c:
        _raw_insert(
            c, "users", id="u-1", username="legacy", password_hash="x", credits=12,
            created_at=stamp, updated_at=stamp,
        )
        _raw_insert(
            c, "recharge_orders", id="o-paid", user_id="u-1", out_trade_no="legacy-paid",
            amount_cents=1000, credits=10, status="paid", provider="wechat",
            transaction_id="wx-paid-1", created_at=stamp, updated_at=stamp,
        )
        _raw_insert(
            c, "recharge_orders", id="o-pending", user_id="u-1", out_trade_no="legacy-pending",
            amount_cents=2000, credits=20, status="pending", provider="wechat",
            transaction_id="", created_at=stamp, updated_at=stamp,
        )
        _raw_insert(
            c, "credit_transactions", id="tx-1", user_id="u-1", amount=10,
            kind="recharge", created_at=stamp,
        )
        _raw_insert(
            c, "credit_transactions", id="tx-2", user_id="u-1", amount=2,
            kind="consume", created_at=stamp,
        )
        _raw_insert(
            c, "redeem_codes", id="rc-1", code="LEGACY-CODE", credits=5, created_at=stamp,
        )
        _raw_insert(
            c, "user_docs", id="doc-1", user_id="u-1", filename="old.pdf",
            stored_path="/tmp/old.pdf", size=10, mime="application/pdf", status="ready",
            error="", created_at=stamp, updated_at=stamp,
        )
        _raw_insert(
            c, "jobs", id="j-1", kind="generation", status="done",
            created_at=stamp, updated_at=stamp,
        )
        _raw_insert(
            c, "pending_charges", id="pc-1", user_id="u-1", project_id="p-1",
            credits=6, chapters=3, sections_at_charge=0, status="cleared",
            created_at=stamp, updated_at=stamp,
        )
        _raw_insert(
            c, "generation_leases", project_id="p-1", token="tok-1",
            expires_at="2030-01-01 00:00:00", created_at=stamp, updated_at=stamp,
        )
        _raw_insert(
            c, "enterprises", id="e-1", name="Legacy Org", owner_id="u-1",
            created_at=stamp, updated_at=stamp,
        )
        _raw_insert(
            c, "enterprise_members", id="em-1", enterprise_id="e-1", user_id="u-1",
            role="owner", created_at=stamp,
        )
        if duplicate_txn:
            # 第二个非空交易号与第一个重复，0017 升级必须拒绝建索引。
            _raw_insert(
                c, "recharge_orders", id="o-dup", user_id="u-1", out_trade_no="legacy-dup",
                amount_cents=3000, credits=30, status="paid", provider="wechat",
                transaction_id=txn2, created_at=stamp, updated_at=stamp,
            )


def _assert_history_intact(engine):
    from sqlalchemy import text

    with engine.connect() as c:
        assert c.execute(text("SELECT credits FROM users WHERE id='u-1'")).scalar_one() == 12
        assert c.execute(
            text("SELECT COUNT(*) FROM recharge_orders WHERE transaction_id IN ('wx-paid-1','')")
        ).scalar_one() == 2
        assert c.execute(
            text("SELECT COUNT(*) FROM credit_transactions WHERE user_id='u-1'")
        ).scalar_one() == 2
        assert c.execute(
            text("SELECT code FROM redeem_codes WHERE id='rc-1'")
        ).scalar_one() == "LEGACY-CODE"
        # checksum 列只在 head 存在；各用例在 head 状态单独断言，降级后不去查它。
        assert c.execute(text("SELECT status FROM jobs WHERE id='j-1'")).scalar_one() == "done"
        assert c.execute(
            text("SELECT status FROM pending_charges WHERE id='pc-1'")
        ).scalar_one() == "cleared"
        assert c.execute(
            text("SELECT token FROM generation_leases WHERE project_id='p-1'")
        ).scalar_one() == "tok-1"
        assert c.execute(
            text("SELECT name FROM enterprises WHERE id='e-1'")
        ).scalar_one() == "Legacy Org"
        assert c.execute(
            text("SELECT role FROM enterprise_members WHERE id='em-1'")
        ).scalar_one() == "owner"


def test_matrix_empty_db_upgrades_to_head(tmp_path, monkeypatch):
    """空库：init_db()（create_all + Alembic 全链）建出 head 与关键表/列。

    0001_baseline 是空 revision；pure ``alembic upgrade head`` 在 0002 处依赖
    create_all 已建出的表，故空库的正确入口是 ``init_db()``。
    """
    home = tmp_path / ".bidcraft"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "home", home)
    db_file = home / "empty.sqlite"
    reset_engine_for_tests(f"sqlite+pysqlite:///{db_file}")
    try:
        engine = get_engine()
        init_db()
        assert _version(engine) == HEAD
        for table in (
            "users", "recharge_orders", "credit_transactions", "redeem_codes",
            "user_docs", "jobs", "pending_charges", "generation_leases",
            "enterprises", "enterprise_members",
        ):
            assert table in set(__import__("sqlalchemy").inspect(engine).get_table_names())
        assert "checksum" in _cols(engine, "user_docs")
        assert "uq_recharge_orders_transaction_id_nonempty" in _indexes(
            engine, "recharge_orders"
        )
    finally:
        scratch = tmp_path / ".bidcraft" / "after.sqlite"
        reset_engine_for_tests(f"sqlite+pysqlite:///{scratch}")
        init_db()


def test_matrix_v033x_history_to_v0341_and_roundtrip(tmp_path, monkeypatch):
    """v0.33.x head(0016) → head：历史数据零丢失，降级再升级幂等。"""
    from alembic import command

    home = tmp_path / ".bidcraft"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "home", home)
    db_file = home / "history.sqlite"
    reset_engine_for_tests(f"sqlite+pysqlite:///{db_file}")
    try:
        init_db()
        engine = get_engine()
        cfg = _cfg(engine)
        # 降到 v0.33.x head，写入历史数据（0017/0018 的产物此时还不存在）。
        command.downgrade(cfg, V033_HEAD)
        assert _version(engine) == V033_HEAD
        assert "checksum" not in _cols(engine, "user_docs")
        assert "uq_recharge_orders_transaction_id_nonempty" not in _indexes(
            engine, "recharge_orders"
        )
        _seed_history(engine)

        command.upgrade(cfg, "head")
        assert _version(engine) == HEAD
        assert "checksum" in _cols(engine, "user_docs")
        assert "uq_recharge_orders_transaction_id_nonempty" in _indexes(
            engine, "recharge_orders"
        )
        _assert_history_intact(engine)

        # 降级再升级：可逆且历史数据仍在。
        command.downgrade(cfg, V033_HEAD)
        assert "checksum" not in _cols(engine, "user_docs")
        _assert_history_intact(engine)
        command.upgrade(cfg, "head")
        assert _version(engine) == HEAD
        _assert_history_intact(engine)
    finally:
        scratch = tmp_path / ".bidcraft" / "after.sqlite"
        reset_engine_for_tests(f"sqlite+pysqlite:///{scratch}")
        init_db()


def test_matrix_0017_rejects_duplicate_transaction_id(tmp_path, monkeypatch):
    """0017 遇历史重复非空交易号必须明确拒绝，不允许静默改写数据。"""
    from alembic import command

    home = tmp_path / ".bidcraft"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "home", home)
    db_file = home / "duptxn.sqlite"
    reset_engine_for_tests(f"sqlite+pysqlite:///{db_file}")
    try:
        init_db()
        engine = get_engine()
        cfg = _cfg(engine)
        command.downgrade(cfg, V033_HEAD)
        _seed_history(engine, duplicate_txn=True)
        with pytest.raises(RuntimeError, match="重复的非空 transaction_id"):
            command.upgrade(cfg, "0017_transaction_id_unique")
        assert _version(engine) == V033_HEAD
    finally:
        scratch = tmp_path / ".bidcraft" / "after.sqlite"
        reset_engine_for_tests(f"sqlite+pysqlite:///{scratch}")
        init_db()
