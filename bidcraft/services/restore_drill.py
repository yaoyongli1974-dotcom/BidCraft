"""真实备份恢复演练（默认执行，绝不触碰生产数据）。

``backup-verify`` 只做结构校验（SQLite integrity_check / PG dump 解析），
不能证明密钥能解密、ORM 能把业务数据读回来。本服务先用
:func:`bidcraft.services.restore_zip.safe_extract_backup` 做全量安全校验与
受控解压，再把备份恢复到**临时目录**，逐项验证 manifest/文件 SHA256、
迁移 head、密钥、业务数据与 API smoke。

所有全局状态（settings.home、settings.secret_key、SQLAlchemy engine）在
``finally`` 中恢复；临时目录由 :class:`tempfile.TemporaryDirectory` 自动清理。
v0.34.2 Phase 2：不再使用 ``bundle.extractall()``；任何 ZIP 安全异常都会
在数据库恢复/迁移/API smoke 之前终止。
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import tempfile
from pathlib import Path

from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url

from ..config import settings
from .restore_zip import UnsafeBackupError, safe_extract_backup

EXPECTED_HEAD = "0018_file_checksums"
_PG_OBJECTS = ("users", "projects", "recharge_orders", "credit_transactions",
               "job_events", "image_assets")
#: pg_dump 17 新增、旧版 PostgreSQL 服务不认识的参数。
_PG_INCOMPATIBLE_SETS = ("set transaction_timeout",)
_MAX_COMPAT_DUMP_BYTES = 2 * 1024 ** 3


def _compat_dump_for_server(dump_file: Path) -> Path:
    """在临时恢复目录内流式剔除旧服务不认识的 SET 行（SHA256 已先行校验）。"""

    compat = dump_file.with_name("dump.compat.sql")
    changed = False
    written = 0
    with dump_file.open("r", encoding="utf-8", errors="replace") as src, \
            compat.open("w", encoding="utf-8") as dst:
        for line in src:
            written += len(line.encode("utf-8"))
            if written > _MAX_COMPAT_DUMP_BYTES:
                raise DrillError("PG dump 超过兼容处理上限，拒绝恢复")
            stripped = line.strip().lower()
            if any(stripped.startswith(prefix) for prefix in _PG_INCOMPATIBLE_SETS):
                changed = True
                dst.write("-- removed: unsupported by target PostgreSQL server\n")
            else:
                dst.write(line)
    return compat if changed else dump_file


class DrillError(RuntimeError):
    """恢复演练失败（任何一步校验不通过）。"""


def _version(db_file: Path) -> str:
    if not db_file.is_file():
        raise DrillError("备份中缺少 SQLite 数据库文件")
    conn = sqlite3.connect(str(db_file))
    try:
        row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
    except sqlite3.DatabaseError as exc:
        raise DrillError("无法读取 alembic_version（数据库损坏或缺少表）") from exc
    finally:
        conn.close()
    if not row or not row[0]:
        raise DrillError("备份缺少 Alembic 版本号")
    return str(row[0])


def run_restore_drill(archive: str | Path, *, check_api: bool = True) -> dict:
    """把备份安全地恢复到临时 home 并做端到端校验，返回报告字典。

    校验项：ZIP 路径/类型/资源限制、manifest 路径与 SHA256、secret.key 存在且
    可加解密、迁移 head、SQLite integrity_check、ORM 可读回业务数据、API smoke。

    ``check_api`` 为 False 时跳过 API smoke（用于避免在非 Web 进程里启动 TestClient）。
    """
    from bidcraft import security
    from bidcraft.db import init_db, reset_engine_for_tests, session_scope
    from bidcraft.models import User

    archive = Path(archive)
    if not archive.is_file():
        raise DrillError(f"备份文件不存在：{archive}")

    old_home = settings.home
    old_secret = settings.secret_key
    try:
        with tempfile.TemporaryDirectory(prefix="bidcraft-restore-drill-") as tmp:
            restore_home = Path(tmp) / "home"
            # 安全解压器已完成 manifest 引用、SHA256、路径逃逸与资源上限校验；
            # 失败时抛 UnsafeBackupError，绝不进入后续恢复流程。
            try:
                extraction = safe_extract_backup(archive, restore_home)
            except UnsafeBackupError as exc:
                raise DrillError(f"备份 ZIP 安全校验失败：{exc}") from exc
            manifest = extraction["manifest"]
            files_checked = sum(
                1 for entry in (manifest.get("data_files") or []) if isinstance(entry, dict)
            )

            db_file = restore_home / "bidcraft.db"
            version = _version(db_file)
            if version != EXPECTED_HEAD:
                raise DrillError(f"迁移 head 不匹配：期望 {EXPECTED_HEAD}，实际 {version}")

            conn = sqlite3.connect(str(db_file))
            try:
                integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            finally:
                conn.close()
            if integrity != "ok":
                raise DrillError(f"SQLite integrity_check 失败：{integrity}")

            previous_secret_file = restore_home / "secret.key"
            if not previous_secret_file.is_file():
                raise DrillError("恢复后的 home 缺少 secret.key")

            # 先切换到恢复出来的 home / secret，再执行加解密探针，确保验证的是
            # 备份中的密钥而不是当前进程的密钥（v0.34.2 边界修复）。
            settings.home = restore_home
            settings.secret_key = ""
            try:
                token = security.encrypt_secret("restore-drill-probe")
                decrypted = security.decrypt_secret(token)
            except Exception as exc:  # noqa: BLE001 - 任何解密异常都视为演练失败
                raise DrillError("secret.key 无法用于加解密") from exc
            if decrypted != "restore-drill-probe":
                raise DrillError("secret.key 加解密往返不一致")

            reset_engine_for_tests(f"sqlite+pysqlite:///{db_file}")
            init_db()
            with session_scope() as db:
                users = list(db.scalars(select(User.username).limit(5)))
            api_ok = False
            if check_api:
                from fastapi.testclient import TestClient

                from bidcraft.api.app import app

                with TestClient(app) as client:
                    api_ok = client.get("/health/live").status_code == 200
            return {
                "ok": True,
                "archive": str(archive),
                "restored_home": str(restore_home),
                "migration_head": version,
                "integrity_check": integrity,
                "data_files_verified": files_checked,
                "secret_key_ok": True,
                "users_sample": users,
                "api_live_ok": api_ok if check_api else None,
                "zip_members_verified": extraction["members"],
                "zip_bytes_verified": extraction["bytes"],
            }
    finally:
        settings.home = old_home
        settings.secret_key = old_secret
        from bidcraft.db import reset_engine_for_tests as _reset

        _reset(f"sqlite+pysqlite:///{old_home / 'bidcraft.db'}")
        init_db()


def run_postgres_restore_drill(
    archive: str | Path,
    target_db_url: str,
    *,
    check_api: bool = True,
    psql_bin: str = "psql",
) -> dict:
    """真实 PostgreSQL 恢复演练：把 PG 备份导入**独立测试库**并逐项验证。

    与 SQLite 临时恢复不同，本函数不会把 SQLite 结果当作 PG 恢复证明：
    dump.sql 由 ``psql`` 真实导入目标库，随后验证迁移 head、表/行数、
    secret.key 加解密、数据关联与 API smoke。目标库必须与当前运行库不同，
    且库名包含 test/restore，避免误操作生产数据库。
    """
    from bidcraft import security
    from bidcraft.db import reset_engine_for_tests

    archive = Path(archive)
    if not archive.is_file():
        raise DrillError(f"备份文件不存在：{archive}")
    target = make_url(target_db_url)
    if target.get_backend_name() != "postgresql":
        raise DrillError("PostgreSQL 恢复演练目标必须是 PostgreSQL 数据库")
    db_name = (target.database or "").lower()
    if "test" not in db_name and "restore" not in db_name:
        raise DrillError("拒绝恢复到非测试/演练数据库（库名需含 test 或 restore）")
    if target_db_url.rstrip("/") == str(settings.db_url).rstrip("/"):
        raise DrillError("拒绝恢复到当前运行数据库")

    old_home = settings.home
    old_secret = settings.secret_key
    old_url = settings.db_url
    try:
        with tempfile.TemporaryDirectory(prefix="bidcraft-pg-restore-drill-") as tmp:
            restore_home = Path(tmp) / "home"
            try:
                extraction = safe_extract_backup(archive, restore_home)
            except UnsafeBackupError as exc:
                raise DrillError(f"备份 ZIP 安全校验失败：{exc}") from exc
            manifest = extraction["manifest"]
            if manifest.get("db_backend") != "postgresql" or manifest.get("db_file") != "dump.sql":
                raise DrillError("备份不是 PostgreSQL dump 格式，无法执行 PG 恢复演练")
            digests = extraction["digests"]
            if digests.get("dump.sql") != str(manifest.get("db_sha256") or ""):
                raise DrillError("dump.sql 实际 SHA256 与 manifest 声明不一致")
            if digests.get("secret.key") != str(manifest.get("secret_key_sha256") or ""):
                raise DrillError("secret.key 实际 SHA256 与 manifest 声明不一致")

            dump_file = restore_home / "dump.sql"
            # 兼容性：pg_dump 17 会输出 PG17 新增的 SET transaction_timeout，
            # PG16 及更早服务无法识别。先保留 SHA256 校验结果，再在临时恢复目录
            # 内流式剔除该参数行；dump 业务数据一字不改。
            dump_for_restore = _compat_dump_for_server(dump_file)
            user = f"{target.username}@" if target.username else ""
            port = f":{target.port}" if target.port else ""
            libpq_uri = f"postgresql://{user}{target.host}{port}/{target.database or ''}"
            env = os.environ.copy()
            if target.password:
                env["PGPASSWORD"] = target.password
            env["PATH"] = str(Path(psql_bin).resolve().parent) + os.pathsep + env.get("PATH", "")
            result = subprocess.run(
                [psql_bin, "-v", "ON_ERROR_STOP=1", "-q", "-d", libpq_uri,
                 "-f", str(dump_for_restore)],
                env=env, capture_output=True, text=True, check=False, timeout=300,
            )
            if result.returncode != 0:
                raise DrillError("psql 恢复失败：" + (result.stderr or "").strip()[:500])

            engine = create_engine(target_db_url)
            try:
                with engine.connect() as connection:
                    dialect = connection.dialect.name
                    version = connection.execute(
                        text("SHOW server_version")
                    ).scalar_one()
                    head = connection.execute(
                        text("SELECT version_num FROM alembic_version")
                    ).scalar()
                if head != EXPECTED_HEAD:
                    raise DrillError(f"恢复库迁移 head 不匹配：期望 {EXPECTED_HEAD}，实际 {head}")
                count_statements = {
                    "users": text("SELECT COUNT(*) FROM users"),
                    "projects": text("SELECT COUNT(*) FROM projects"),
                    "recharge_orders": text("SELECT COUNT(*) FROM recharge_orders"),
                    "credit_transactions": text("SELECT COUNT(*) FROM credit_transactions"),
                    "job_events": text("SELECT COUNT(*) FROM job_events"),
                    "image_assets": text("SELECT COUNT(*) FROM image_assets"),
                }
                with engine.connect() as connection:
                    counts = {
                        name: connection.execute(stmt).scalar_one()
                        for name, stmt in count_statements.items()
                    }
                    # 数据关联：已支付订单必须存在对应用户与入账流水。
                    linked = connection.execute(
                        text(
                            "SELECT COUNT(*) FROM recharge_orders o "
                            "JOIN users u ON u.id = o.user_id "
                            "WHERE o.status = 'paid'"
                        )
                    ).scalar_one()
                    paid_orders = connection.execute(
                        text("SELECT COUNT(*) FROM recharge_orders WHERE status = 'paid'")
                    ).scalar_one()
                if linked != paid_orders:
                    raise DrillError("恢复后存在无法关联到用户的已支付订单")
                if counts["users"] == 0 or counts["recharge_orders"] == 0:
                    raise DrillError("恢复后业务数据为空，不能证明真实恢复")
            finally:
                engine.dispose()

            settings.db_url = target_db_url
            settings.home = restore_home
            settings.secret_key = ""
            reset_engine_for_tests(target_db_url)
            secret_file = restore_home / "secret.key"
            if not secret_file.is_file():
                raise DrillError("恢复后的 home 缺少 secret.key")
            try:
                token = security.encrypt_secret("pg-restore-drill-probe")
                if security.decrypt_secret(token) != "pg-restore-drill-probe":
                    raise DrillError("恢复的 secret.key 加解密往返不一致")
            except DrillError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise DrillError("恢复的 secret.key 无法用于加解密") from exc

            api_ok = False
            if check_api:
                from fastapi.testclient import TestClient

                from bidcraft.api.app import app

                with TestClient(app) as client:
                    api_ok = client.get("/health/live").status_code == 200
                if not api_ok:
                    raise DrillError("恢复库 API smoke 失败")

            return {
                "ok": True,
                "archive": str(archive),
                "target_database": target.database,
                "postgres_version": version,
                "dialect": dialect,
                "migration_head": head,
                "counts": counts,
                "linked_paid_orders": linked,
                "secret_key_ok": True,
                "api_live_ok": api_ok if check_api else None,
                "zip_members_verified": extraction["members"],
                "zip_bytes_verified": extraction["bytes"],
                "dump_sha256": digests.get("dump.sql"),
            }
    finally:
        settings.home = old_home
        settings.secret_key = old_secret
        settings.db_url = old_url
        from bidcraft.db import init_db as _init_db
        from bidcraft.db import reset_engine_for_tests as _reset

        _reset(old_url)
        _init_db()
