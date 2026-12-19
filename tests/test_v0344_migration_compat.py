"""v0.34.4 Phase 8：新增迁移 0021-0023 的 SQLite 升级/降级/幂等兼容性。"""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from bidcraft.models import (
    AlertArchive,
    AlertEventRow,
    AlertOutbox,
    ReconciliationCursor,
    ReconciliationScheduleState,
)

MIGRATIONS = Path(__file__).resolve().parent.parent / "bidcraft" / "migrations"


def _cfg(engine):
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS))
    cfg.set_main_option(
        "sqlalchemy.url", engine.url.render_as_string(hide_password=False).replace("%", "%%")
    )
    return cfg


def _head() -> str:
    """动态读取当前单 head；新增 revision（如 v0.35.0 链）无需改测试。"""

    script = ScriptDirectory.from_config(_cfg(create_engine("sqlite://")))
    heads = script.get_heads()
    assert len(heads) == 1
    return heads[0]


HEAD = _head()


def _version(engine):
    with engine.connect() as connection:
        return connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def _cols(engine, table):
    return {c["name"] for c in inspect(engine).get_columns(table)}


def _stamp_v0343(engine):
    """历史迁移 0002 假设表已由 create_all 建立；沿用项目既有升级路径。"""

    from bidcraft.models import Base

    Base.metadata.create_all(engine)
    command.stamp(_cfg(engine), "0020_reconciliation_scan_cursor")


def test_single_head_is_v0344_archive():
    """升级到当前 head（历史钉 0024，后续版本向前延伸）。"""
    script = ScriptDirectory.from_config(_cfg(create_engine("sqlite://")))
    heads = script.get_heads()
    assert heads == [HEAD]


def test_fresh_db_upgrade_to_head(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'fresh.db'}")
    _stamp_v0343(engine)
    command.upgrade(_cfg(engine), "head")
    assert _version(engine) == HEAD
    for table, expected in (
        ("reconciliation_scan_cursors", {"lease_owner", "lease_token", "lease_expires_at",
                                         "lease_generation", "lease_acquired_at"}),
        ("reconciliation_schedule_state", {"failure_count", "next_retry_at",
                                           "last_failure_class"}),
        ("alert_outbox", {"event_id", "status", "claim_token", "attempt_count"}),
        ("alert_archive", {"event_id", "archive_checksum", "archive_batch_id"}),
    ):
        assert expected <= _cols(engine, table)


def test_v0343_cursor_data_survives_upgrade(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    _stamp_v0343(engine)
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO reconciliation_scan_cursors "
            "(scope, last_created_at, last_order_id, cycle, updated_at, lease_owner, "
            "lease_token, lease_generation) "
            "VALUES ('wechat:0', '2026-01-01 00:00:00', 'legacy-order', 7, "
            "'2026-01-01 00:00:00', '', '', 0)"
        ))
    command.upgrade(_cfg(engine), "head")
    with engine.connect() as connection:
        row = connection.execute(text(
            "SELECT last_order_id, cycle, lease_generation FROM reconciliation_scan_cursors "
            "WHERE scope='wechat:0'"
        )).one()
    assert row[0] == "legacy-order" and row[1] == 7 and row[2] == 0


def test_upgrade_is_retry_idempotent(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'retry.db'}")
    _stamp_v0343(engine)
    command.upgrade(_cfg(engine), "head")
    command.upgrade(_cfg(engine), "head")
    assert _version(engine) == HEAD
    command.upgrade(_cfg(engine), "head")  # 第三次仍幂等
    assert _version(engine) == HEAD


def test_v0342_db_upgrade_to_head(tmp_path):
    """v0.34.2 库（0018）升级到 head 时不丢失既有业务表。"""
    engine = create_engine(f"sqlite:///{tmp_path / 'v0342.sqlite3'}")
    _stamp_v0343(engine)
    with engine.begin() as connection:
        connection.execute(text("UPDATE alembic_version SET version_num='0018_file_checksums'"))
    command.upgrade(_cfg(engine), "head")
    assert _version(engine) == HEAD
    assert {"users", "recharge_orders", "alert_states", "alert_events"} <= set(
        inspect(engine).get_table_names()
    )


def test_migration_resume_after_partial_upgrade(tmp_path):
    """中途停在 0022 后升级到 head，幂等补齐 0023 对象。"""
    engine = create_engine(f"sqlite:///{tmp_path / 'resume.sqlite3'}")
    _stamp_v0343(engine)
    command.upgrade(_cfg(engine), "0022_v0344_alert_outbox")
    assert _version(engine) == "0022_v0344_alert_outbox"
    command.upgrade(_cfg(engine), "head")
    assert _version(engine) == HEAD
    assert "alert_archive" in inspect(engine).get_table_names()


def test_alert_outbox_migration_sqlite(tmp_path):
    """SQLite head 迁移必须包含 Outbox 全部投递状态字段。"""
    engine = create_engine(f"sqlite:///{tmp_path / 'outbox.sqlite3'}")
    _stamp_v0343(engine)
    command.upgrade(_cfg(engine), "head")
    columns = _cols(engine, "alert_outbox")
    assert {
        "event_id", "status", "attempt_count", "next_retry_at", "claimed_by",
        "claim_token", "claim_expires_at", "delivered_at", "last_http_status",
        "last_error_class",
    } <= columns
    assert "event_id" in _cols(engine, "alert_events")


def test_downgrade_then_upgrade_roundtrip(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'roundtrip.db'}")
    _stamp_v0343(engine)
    command.upgrade(_cfg(engine), "head")
    Session = sessionmaker(engine)
    with Session() as db:
        db.add(ReconciliationCursor(scope="wechat:0", last_created_at=None,
                                    last_order_id="o-1", cycle=1))
        db.add(ReconciliationScheduleState(scope="wechat:0", order_id="o-1",
                                           failure_count=2))
        db.add(AlertEventRow(fingerprint="fp", name="cpu", severity="WARN",
                             event_type="FIRING", message="cpu high", metric="cpu",
                             value=90.0, threshold=80.0, notification_owner="w",
                             event_id="evt-1"))
        db.add(AlertOutbox(event_id="evt-1", fingerprint="fp", event_type="FIRING",
                           payload={}, status="PENDING"))
        db.add(AlertArchive(event_id="evt-2", fingerprint="fp", event_type="FIRING",
                            severity="WARN", message="old", metric="cpu",
                            archive_checksum="c" * 64))
        db.commit()
    command.downgrade(_cfg(engine), "0020_reconciliation_scan_cursor")
    inspector = inspect(engine)
    assert "alert_outbox" not in inspector.get_table_names()
    assert "alert_archive" not in inspector.get_table_names()
    assert "reconciliation_schedule_state" not in inspector.get_table_names()
    assert "event_id" not in _cols(engine, "alert_events")
    assert "lease_owner" not in _cols(engine, "reconciliation_scan_cursors")
    command.upgrade(_cfg(engine), "head")
    assert _version(engine) == HEAD
    with engine.connect() as connection:
        assert connection.execute(text(
            "SELECT count(*) FROM reconciliation_scan_cursors WHERE scope='wechat:0'"
        )).scalar_one() == 1
        assert connection.execute(text(
            "SELECT count(*) FROM alert_events WHERE fingerprint='fp'"
        )).scalar_one() == 1


def test_downgrade_leaves_core_alert_and_cursor_tables(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'core.db'}")
    _stamp_v0343(engine)
    command.upgrade(_cfg(engine), "head")
    command.downgrade(_cfg(engine), "0020_reconciliation_scan_cursor")
    tables = set(inspect(engine).get_table_names())
    assert {"alert_states", "alert_events", "reconciliation_scan_cursors"} <= tables
