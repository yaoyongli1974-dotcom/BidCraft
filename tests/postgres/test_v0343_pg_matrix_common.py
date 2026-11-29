"""v0.34.3 Phase 5：PG16/PG17 兼容矩阵的共享 opt-in 基础设施。

本模块本身不含测试用例，只提供 ``run_matrix_scenario``。真实执行需要：

- ``BIDCRAFT_TEST_PG16_URL`` / ``BIDCRAFT_TEST_PG17_URL``：对应版本服务的
  专用测试库连接串（连接用户需具备 CREATEDB）；
- ``BIDCRAFT_TEST_PG16_BIN_DIR`` / ``BIDCRAFT_TEST_PG17_BIN_DIR``：对应版本的
  ``pg_dump`` / ``psql`` 所在目录（不设置则用 PATH，但会校验实际主版本）。

任一条件缺失或版本不匹配时 ``pytest.skip`` 并给出明确原因，绝不伪造通过结论。
所有一次性数据库在 ``finally`` 中无条件删除。
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

logger = logging.getLogger(__name__)
SUPPORTED_MAJORS = (16, 17)


def _env_url(major: int) -> str:
    url = os.getenv(f"BIDCRAFT_TEST_PG{major}_URL", "").strip()
    if url:
        return url
    # 兼容只提供单一 BIDCRAFT_TEST_PG_URL 的本地环境；版本仍会真实校验。
    fallback = os.getenv("BIDCRAFT_TEST_PG_URL", "").strip()
    return fallback if fallback else ""


def _server(base_url: str, expected_major: int) -> tuple[str, str]:
    if not base_url:
        pytest.skip(f"需要 BIDCRAFT_TEST_PG{expected_major}_URL（专用测试服务）")
    try:
        url = make_url(base_url)
    except Exception as exc:  # noqa: BLE001 - 无效 URL 属于环境缺失
        pytest.skip(f"PG{expected_major} URL 非法：{exc}")
    if url.get_backend_name() != "postgresql":
        pytest.skip(f"PG{expected_major} URL 不是 PostgreSQL 连接串")
    engine = create_engine(base_url)
    try:
        with engine.connect() as connection:
            version = str(connection.execute(text("SHOW server_version")).scalar() or "")
    except Exception as exc:  # noqa: BLE001 - 服务不可达属于环境缺失
        pytest.skip(f"PG{expected_major} 服务不可用：{type(exc).__name__}")
    finally:
        engine.dispose()
    major = int(version.split(".")[0].split()[0]) if version else -1
    if major != expected_major:
        pytest.skip(
            f"BIDCRAFT_TEST_PG{expected_major}_URL 指向 PG{major}（期望 PG{expected_major}）"
        )
    return base_url, version


def _tool(name: str, major: int) -> str:
    bin_dir = os.getenv(f"BIDCRAFT_TEST_PG{major}_BIN_DIR", "").strip()
    candidates: list[str] = []
    if bin_dir:
        candidates.append(str(Path(bin_dir) / name))
    found = shutil.which(name)
    if found:
        candidates.append(found)
    for candidate in candidates:
        if not Path(candidate).is_file():
            continue
        try:
            result = subprocess.run(
                [candidate, "--version"], capture_output=True, text=True,
                check=False, timeout=30,
            )
        except OSError:
            continue
        if result.returncode != 0:
            continue
        text_value = result.stdout.strip()
        parts = text_value.split()
        version = parts[-1] if parts else ""
        tool_major = int(version.split(".")[0]) if version.split(".")[0].isdigit() else -1
        if tool_major != major:
            continue
        return candidate
    pytest.skip(
        f"缺少 PG{major} 客户端 {name}（需 "
        f"BIDCRAFT_TEST_PG{major}_BIN_DIR 指向匹配主版本的 pg_dump/psql）"
    )
    return ""  # pragma: no cover - pytest.skip 不返回


def _db_url(base: str, database: str) -> str:
    return make_url(base).set(database=database).render_as_string(hide_password=False)


def _make_backup(home: Path, source_url: str, dump_bin: str, target: Path) -> Path:
    child_env = os.environ.copy()
    child_env.update({
        "BIDCRAFT_DB_URL": source_url,
        "BIDCRAFT_HOME": str(home),
        "PATH": str(Path(dump_bin).resolve().parent) + os.pathsep + child_env.get("PATH", ""),
        "LD_LIBRARY_PATH": os.getenv("LD_LIBRARY_PATH", ""),
    })
    child_env.pop("BIDCRAFT_SECRET_KEY", None)
    result = subprocess.run(
        [sys.executable, "-m", "bidcraft.cli", "backup", "-o", str(target)],
        env=child_env, capture_output=True, text=True, check=False, timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert target.is_file()
    return target


def run_matrix_scenario(source_major: int, target_major: int, tmp_path: Path) -> dict:
    """真实执行一组 source→target 组合，返回恢复报告。"""

    assert source_major in SUPPORTED_MAJORS and target_major in SUPPORTED_MAJORS
    from cryptography.fernet import Fernet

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
    from bidcraft.services.restore_drill import EXPECTED_HEAD, run_postgres_restore_drill

    source_base, source_server_version = _server(_env_url(source_major), source_major)
    target_base, target_server_version = _server(_env_url(target_major), target_major)
    dump_bin = _tool("pg_dump", source_major)
    target_psql = _tool("psql", target_major)
    # 源端 psql 仅用于 dump 所需的环境一致性校验，restore 用目标端 psql。
    _tool("psql", source_major)

    suffix = uuid.uuid4().hex[:10]
    source_db = f"bc_v0343_restore_src_{suffix}"
    target_db = f"bc_v0343_restore_dst_{suffix}"
    source_url = _db_url(source_base, source_db)
    target_url = _db_url(target_base, target_db)

    admin_source = create_engine(
        _db_url(source_base, "postgres"), isolation_level="AUTOCOMMIT"
    )
    admin_target = create_engine(
        _db_url(target_base, "postgres"), isolation_level="AUTOCOMMIT"
    )
    old_url, old_home, old_secret = (
        settings.db_url, settings.home, settings.secret_key
    )
    home = tmp_path / f"source-home-{source_major}"
    home.mkdir()
    (home / "secret.key").write_bytes(Fernet.generate_key())
    data_dir = home / "projects" / "p-v0343"
    data_dir.mkdir(parents=True)
    (data_dir / "note.txt").write_text("PG compatibility matrix\n", encoding="utf-8")

    try:
        for admin, name in ((admin_source, source_db), (admin_target, target_db)):
            with admin.connect() as connection:
                connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
                connection.execute(text(f'CREATE DATABASE "{name}"'))

        settings.db_url = source_url
        settings.home = home
        reset_engine_for_tests(source_url)
        init_db()
        with session_scope() as db:
            db.add(User(id="u-m-1", username="matrix-user", password_hash="x",
                        role="viewer", credits=500))
            db.flush()
            db.add(Project(id="p-m-1", name="兼容矩阵", owner_id="u-m-1"))
            db.flush()
            db.add(RechargeOrder(id="o-m-1", user_id="u-m-1", out_trade_no="m-out-1",
                                 amount_cents=50000, credits=500, status="paid",
                                 provider="wechat", transaction_id="m-txn-1"))
            db.flush()
            db.add(CreditTransaction(id="ct-m-1", user_id="u-m-1", amount=500,
                                     balance_after=500, kind="recharge",
                                     ref_type="order", ref_id="o-m-1"))
            db.flush()
            db.add(JobEvent(job_id="j-m-1", kind="progress", data={"percent": 100}))
            db.add(ImageAsset(id="ia-m-1", project_id="p-m-1", filename="a.png",
                              file_path=str(data_dir / "a.png"), size_bytes=8))
            db.flush()

        archive = _make_backup(home, source_url, dump_bin, tmp_path / "backup.zip")
        report = run_postgres_restore_drill(
            archive, target_url, check_api=True, psql_bin=target_psql
        )

        # --- 版本字段：六项都必须有真实来源，旧备份场景由 unit tests 覆盖 ---
        for field in (
            "pg_dump_version", "postgres_server_version", "source_database_version",
            "target_database_version", "migration_head", "backup_created_at",
        ):
            assert field in report, f"恢复报告缺少字段 {field}"
            assert report[field], f"恢复报告字段 {field} 为空（不得伪造）"
        assert int(report["pg_dump_version"].split(".")[0]) == source_major
        assert int(report["source_database_version"].split(".")[0]) == source_major
        assert int(report["target_database_version"].split(".")[0]) == target_major
        assert report["postgres_server_version"].startswith(str(target_major))
        assert report["migration_head"] == EXPECTED_HEAD
        assert report["manifest_version_fields_missing"] == []

        applied = report["compatibility_rules_applied"]
        rule_ids = [event["compatibility_rule"] for event in applied]
        if source_major == 17 and target_major == 16:
            assert rule_ids == ["pg17_transaction_timeout"]
            event = applied[0]
            assert event["source_version"] and event["target_version"]
            assert event["removed_statement"] and "transaction_timeout" in event["removed_statement"]
        else:
            assert rule_ids == [], f"非目标版本组合不应触发兼容规则：{rule_ids}"

        assert report["ok"] is True
        assert report["dialect"] == "postgresql"
        assert report["migration_head"] == EXPECTED_HEAD
        assert report["counts"] == {
            "users": 1, "projects": 1, "recharge_orders": 1,
            "credit_transactions": 1, "job_events": 1, "image_assets": 1,
        }
        assert report["linked_paid_orders"] == 1
        assert report["secret_key_ok"] is True
        assert report["api_live_ok"] is True
        assert len(report["dump_sha256"]) == 64

        # --- 恢复库真实读回：关联、账本与密钥轮换后的数据一致性 ---
        engine = create_engine(target_url)
        try:
            with engine.connect() as connection:
                assert connection.execute(
                    text("SELECT username FROM users WHERE id = 'u-m-1'")
                ).scalar_one() == "matrix-user"
                assert connection.execute(
                    text("SELECT transaction_id FROM recharge_orders WHERE id = 'o-m-1'")
                ).scalar_one() == "m-txn-1"
                ledger = connection.execute(
                    text(
                        "SELECT c.amount, c.balance_after, c.ref_type, c.ref_id "
                        "FROM credit_transactions c "
                        "JOIN recharge_orders o ON o.id = c.ref_id "
                        "JOIN users u ON u.id = c.user_id "
                        "WHERE o.status = 'paid' AND c.kind = 'recharge'"
                    )
                ).one()
                assert tuple(ledger) == (500, 500, "order", "o-m-1")
        finally:
            engine.dispose()

        assert source_server_version and target_server_version  # 真实探测，不可为空
        return report
    finally:
        settings.db_url = old_url
        settings.home = old_home
        settings.secret_key = old_secret
        reset_engine_for_tests(old_url)
        init_db()
        for admin, name in ((admin_source, source_db), (admin_target, target_db)):
            try:
                with admin.connect() as connection:
                    connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            except Exception:  # noqa: BLE001 - 清理失败不能掩盖主失败，但需尽力而为
                logger.warning("清理一次性数据库失败 name=%s", name, exc_info=True)
        admin_source.dispose()
        admin_target.dispose()
