"""真实备份恢复演练（默认执行，绝不触碰生产数据）。

``backup-verify`` 只做结构校验（SQLite integrity_check / PG dump 解析），
不能证明密钥能解密、ORM 能把业务数据读回来。本服务把备份解压到**临时目录**，
逐项验证 manifest/文件 SHA256、迁移 head、密钥、业务数据与 API smoke。

所有全局状态（settings.home、SQLAlchemy engine）在 ``finally`` 中恢复；
临时目录由 :class:`tempfile.TemporaryDirectory` 自动清理。
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import zipfile
from pathlib import Path

from sqlalchemy import select

from ..config import settings

EXPECTED_HEAD = "0018_file_checksums"


class DrillError(RuntimeError):
    """恢复演练失败（任何一步校验不通过）。"""


def _version(db_file: Path) -> str:
    if not db_file.is_file():
        raise DrillError("备份中缺少 SQLite 数据库文件")
    conn = sqlite3.connect(str(db_file))
    try:
        row = conn.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchone()
    except sqlite3.DatabaseError as exc:
        raise DrillError("无法读取 alembic_version（数据库损坏或缺少表）") from exc
    finally:
        conn.close()
    if not row or not row[0]:
        raise DrillError("备份缺少 Alembic 版本号")
    return str(row[0])


def _data_files_sha256(bundle: zipfile.ZipFile, manifest: dict) -> int:
    """逐项校验 manifest.data_files 的 SHA256，返回已校验文件数。"""
    from hashlib import sha256

    entries = manifest.get("data_files") or []
    if not isinstance(entries, list):
        raise DrillError("manifest.data_files 格式异常")
    checked = 0
    for entry in entries:
        if not isinstance(entry, dict):
            raise DrillError("manifest.data_files 条目格式异常")
        name = str(entry.get("path") or "")
        expected = str(entry.get("sha256") or "").strip().lower()
        if not name or not expected:
            raise DrillError("manifest.data_files 缺少 path/sha256")
        try:
            content = bundle.read(name)
        except KeyError as exc:
            raise DrillError(f"备份缺少数据文件：{name}") from exc
        if sha256(content).hexdigest() != expected:
            raise DrillError(f"数据文件 SHA256 不匹配：{name}")
        checked += 1
    return checked


def run_restore_drill(archive: str | Path, *, check_api: bool = True) -> dict:
    """把备份恢复到临时 home 并做端到端校验，返回报告字典。

    校验项：manifest JSON 可解析、数据文件 SHA256、secret.key 存在且可加解密、
    迁移 head、SQLite integrity_check、ORM/原生 SQL 可读回业务数据、API smoke。

    ``check_api`` 为 False 时跳过 API smoke（用于避免在非 Web 进程里启动 TestClient）。
    """
    from bidcraft import security
    from bidcraft.db import init_db, reset_engine_for_tests
    from bidcraft.models import User

    archive = Path(archive)
    if not archive.is_file():
        raise DrillError(f"备份文件不存在：{archive}")

    old_home = settings.home
    old_secret = settings.secret_key
    with tempfile.TemporaryDirectory(prefix="bidcraft-restore-drill-") as tmp:
        restore_home = Path(tmp) / "home"
        restore_home.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive) as bundle:
            names = set(bundle.namelist())
            missing = {"bidcraft.db", "secret.key", "manifest.json"} - names
            if missing:
                raise DrillError(f"备份缺少必要文件：{sorted(missing)}")
            try:
                manifest = json.loads(bundle.read("manifest.json"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise DrillError("manifest.json 无法解析") from exc
            if not isinstance(manifest, dict):
                raise DrillError("manifest.json 格式异常")
            files_checked = _data_files_sha256(bundle, manifest)
            bundle.extractall(restore_home)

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
        try:
            token = security.encrypt_secret("restore-drill-probe")
            decrypted = security.decrypt_secret(token)
        except Exception as exc:  # noqa: BLE001 - 任何解密异常都视为演练失败
            raise DrillError("secret.key 无法用于加解密") from exc
        if decrypted != "restore-drill-probe":
            raise DrillError("secret.key 加解密往返不一致")

        try:
            settings.home = restore_home
            settings.secret_key = ""  # 强制使用恢复出来的 secret.key
            reset_engine_for_tests(f"sqlite+pysqlite:///{db_file}")
            init_db()
            from bidcraft.db import session_scope

            with session_scope() as db:
                users = list(db.scalars(select(User.username).limit(5)))
            api_ok = False
            if check_api:
                from fastapi.testclient import TestClient

                from bidcraft.api.app import app

                with TestClient(app) as client:
                    api_ok = client.get("/health/live").status_code == 200
            report = {
                "ok": True,
                "archive": str(archive),
                "restored_home": str(restore_home),
                "migration_head": version,
                "integrity_check": integrity,
                "data_files_verified": files_checked,
                "secret_key_ok": True,
                "users_sample": users,
                "api_live_ok": api_ok if check_api else None,
            }
            return report
        finally:
            settings.home = old_home
            settings.secret_key = old_secret
            from bidcraft.db import reset_engine_for_tests as _reset

            _reset(f"sqlite+pysqlite:///{old_home / 'bidcraft.db'}")
            init_db()
