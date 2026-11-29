"""v0.34.2 Phase 7：真实 PostgreSQL 备份 / 恢复演练（opt-in）。

仅在 ``BIDCRAFT_TEST_PG_URL`` 指向专用测试库时运行。演练会创建两个一次性
数据库（源库 + 恢复库），真实执行 pg_dump → psql 导入 → 数据校验 → 清理，
绝不使用生产数据库或生产凭据。pg_dump/psql 取自 PATH 或 BIDCRAFT_PG_BIN_DIR。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

PG_URL = os.getenv("BIDCRAFT_TEST_PG_URL", "").strip()

pytestmark = pytest.mark.skipif(not PG_URL, reason="需要 BIDCRAFT_TEST_PG_URL（专用测试库）")


def _pg_bin(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    candidate = Path(os.getenv("BIDCRAFT_PG_BIN_DIR", "")) / name
    if candidate.is_file():
        return str(candidate)
    pytest.skip(f"缺少 PostgreSQL 客户端程序 {name}")


def _db_url(base: str, database: str) -> str:
    # SQLAlchemy URL 的 str() 会把密码渲染为 ***，必须显式保留真实凭据，
    # 否则 CI 的 scram 认证服务会报 password authentication failed。
    return make_url(base).set(database=database).render_as_string(hide_password=False)


@pytest.fixture()
def pg_drill_env(tmp_path):
    """建立两个隔离的一次性数据库，结束时无条件清理。"""

    from bidcraft.config import settings
    from bidcraft.db import init_db, reset_engine_for_tests, session_scope
    from bidcraft.models import (
        CreditTransaction,
        ImageAsset,
        JobEvent,
        Project,
        RechargeOrder,
        User,
    )

    suffix = uuid.uuid4().hex[:10]
    source_db = f"bidcraft_restore_src_{suffix}"
    target_db = f"bidcraft_restore_dst_{suffix}"
    source_url = _db_url(PG_URL, source_db)
    target_url = _db_url(PG_URL, target_db)
    admin = create_engine(_db_url(PG_URL, "postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as connection:
            for name in (source_db, target_db):
                connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
                connection.execute(text(f'CREATE DATABASE "{name}"'))
    finally:
        admin.dispose()

    old_url, old_home, old_secret = settings.db_url, settings.home, settings.secret_key
    home = tmp_path / "source-home"
    home.mkdir()
    from cryptography.fernet import Fernet

    (home / "secret.key").write_bytes(Fernet.generate_key())
    data_dir = home / "projects" / "p-pg-1"
    data_dir.mkdir(parents=True)
    (data_dir / "note.txt").write_text("PostgreSQL 恢复演练数据文件\n", encoding="utf-8")

    try:
        settings.db_url = source_url
        settings.home = home
        reset_engine_for_tests(source_url)
        init_db()
        with session_scope() as db:
            db.add(User(id="u-pg-1", username="pguser", password_hash="x",
                        role="viewer", credits=100))
            db.flush()
            db.add(Project(id="p-pg-1", name="PG 恢复演练", owner_id="u-pg-1"))
            db.flush()
            db.add(RechargeOrder(id="o-pg-1", user_id="u-pg-1",
                                 out_trade_no="pg-out-1", amount_cents=10000,
                                 credits=100, status="paid", provider="wechat",
                                 transaction_id="pg-txn-1"))
            db.flush()
            db.add(CreditTransaction(id="ct-pg-1", user_id="u-pg-1", amount=100,
                                     balance_after=100, kind="recharge",
                                     ref_type="order", ref_id="o-pg-1"))
            db.flush()
            db.add(JobEvent(job_id="j-pg-1", kind="progress", data={"percent": 100}))
            db.add(ImageAsset(id="ia-pg-1", project_id="p-pg-1", filename="a.png",
                              file_path=str(data_dir / "a.png"), size_bytes=8))
            db.flush()
        yield {
            "source_url": source_url, "target_url": target_url,
            "source_db": source_db, "target_db": target_db,
            "home": home, "tmp": tmp_path,
        }
    finally:
        settings.db_url = old_url
        settings.home = old_home
        settings.secret_key = old_secret
        reset_engine_for_tests(old_url)
        from bidcraft.db import init_db as _init_db
        _init_db()
        cleanup = create_engine(_db_url(PG_URL, "postgres"), isolation_level="AUTOCOMMIT")
        try:
            with cleanup.connect() as connection:
                for name in (source_db, target_db):
                    connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        finally:
            cleanup.dispose()


def _make_backup(env: dict, pg_bin: str, tmp: Path) -> Path:
    dump_bin = _pg_bin("pg_dump")
    zip_path = tmp / "pg-backup.zip"
    binary_dir = str(Path(dump_bin).resolve().parent)
    child_env = os.environ.copy()
    child_env.update({
        "BIDCRAFT_DB_URL": env["source_url"],
        "BIDCRAFT_HOME": str(env["home"]),
        "PATH": binary_dir + os.pathsep + child_env.get("PATH", ""),
        "LD_LIBRARY_PATH": os.getenv("LD_LIBRARY_PATH", ""),
    })
    child_env.pop("BIDCRAFT_SECRET_KEY", None)
    result = subprocess.run(
        [sys.executable, "-m", "bidcraft.cli", "backup", "-o", str(zip_path)],
        env=child_env, capture_output=True, text=True, check=False, timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert zip_path.is_file()
    return zip_path


def test_postgres_real_backup_restore_drill(pg_drill_env, tmp_path):
    """真实 PG 备份 → 独立库恢复 → head/数据/关联/密钥/API smoke 全验证。"""

    from bidcraft.services.restore_drill import EXPECTED_HEAD, run_postgres_restore_drill

    pg_bin = _pg_bin("psql")
    zip_path = _make_backup(pg_drill_env, pg_bin, tmp_path)
    report = run_postgres_restore_drill(
        zip_path, pg_drill_env["target_url"], check_api=True, psql_bin=pg_bin
    )
    assert report["ok"] is True
    assert report["dialect"] == "postgresql"
    assert report["postgres_version"]
    assert report["migration_head"] == EXPECTED_HEAD
    assert report["counts"]["users"] == 1
    assert report["counts"]["projects"] == 1
    assert report["counts"]["recharge_orders"] == 1
    assert report["counts"]["credit_transactions"] == 1
    assert report["counts"]["job_events"] == 1
    assert report["counts"]["image_assets"] == 1
    assert report["linked_paid_orders"] == 1
    assert report["secret_key_ok"] is True
    assert report["api_live_ok"] is True
    assert len(report["dump_sha256"]) == 64

    # 恢复库数据可被真实 ORM 读回，且解密仍可用（不是只验证连接成功）。
    engine = create_engine(pg_drill_env["target_url"])
    try:
        with engine.connect() as connection:
            assert connection.execute(
                text("SELECT username FROM users WHERE id = 'u-pg-1'")
            ).scalar_one() == "pguser"
            assert connection.execute(
                text("SELECT transaction_id FROM recharge_orders WHERE id = 'o-pg-1'")
            ).scalar_one() == "pg-txn-1"
            checksum = connection.execute(
                text("SELECT COUNT(*) FROM credit_transactions WHERE ref_id = 'o-pg-1'")
            ).scalar_one()
            assert checksum == 1
    finally:
        engine.dispose()


def test_postgres_drill_rejects_current_database(pg_drill_env, tmp_path):
    """防误操作：目标库等于当前运行库时必须拒绝。"""

    from bidcraft.services.restore_drill import DrillError, run_postgres_restore_drill

    pg_bin = _pg_bin("psql")
    zip_path = _make_backup(pg_drill_env, pg_bin, tmp_path)
    with pytest.raises(DrillError, match="非测试|当前运行"):
        run_postgres_restore_drill(
            zip_path, pg_drill_env["source_url"], check_api=False, psql_bin=pg_bin
        )
