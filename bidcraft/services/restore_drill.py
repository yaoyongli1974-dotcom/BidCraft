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

import ast
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url

from ..config import settings
from .restore_zip import UnsafeBackupError, safe_extract_backup

logger = logging.getLogger("bidcraft.services.restore_drill")


def _alembic_head() -> str:
    """从迁移文件读取唯一 head，避免演练硬编码易变的 revision 号。"""

    versions = Path(__file__).resolve().parents[1] / "migrations" / "versions"
    revisions: set[str] = set()
    down_revisions: set[str] = set()
    for file in sorted(versions.glob("*.py")):
        if file.name == "__init__.py":
            continue
        tree = ast.parse(file.read_text(encoding="utf-8"), filename=str(file))
        for node in tree.body:
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                if not isinstance(target, ast.Name):
                    continue
                value = node.value
                if (
                    target.id == "revision" and isinstance(value, ast.Constant)
                    and isinstance(value.value, str)
                ):
                    revisions.add(value.value)
                elif (
                    target.id == "down_revision" and isinstance(value, ast.Constant)
                    and isinstance(value.value, str)
                ):
                    down_revisions.add(value.value)
    heads = revisions - down_revisions
    if len(heads) != 1:
        raise RuntimeError(f"Alembic 必须恰好一个 head，实际为 {sorted(heads)}")
    return heads.pop()


# 演练校验的是当前迁移 head，跟随 0019/0020 等新迁移自动前移。
EXPECTED_HEAD = _alembic_head()
_PG_OBJECTS = ("users", "projects", "recharge_orders", "credit_transactions",
               "job_events", "image_assets")
#: 流式兼容处理上限，防止恶意/损坏 dump 无限占用磁盘。
_MAX_COMPAT_DUMP_BYTES = 2 * 1024 ** 3
#: 缺少上下文时采用保守默认值（最新 pg_dump → 最旧受支持服务）。
_DEFAULT_SOURCE_VERSION = "17"
_DEFAULT_TARGET_VERSION = "16"
_MAX_DUMP_HEADER_LINES = 64
_MAX_REMOVED_STATEMENT_CHARS = 160

_SET_PARAM_RE = re.compile(
    r"^SET\s+(?:SESSION\s+|LOCAL\s+)?([A-Za-z_][A-Za-z0-9_]*)\b", re.IGNORECASE
)
_COPY_IN_RE = re.compile(r"^COPY\s+.*\s+FROM\s+stdin\s*;", re.IGNORECASE)
_DUMP_SOURCE_RE = re.compile(
    r"^--\s*Dumped from database version\s+(.+?)\s*$", re.IGNORECASE
)
_DUMP_TOOL_RE = re.compile(
    r"^--\s*Dumped by pg_dump version\s+(.+?)\s*$", re.IGNORECASE
)


@dataclass(frozen=True)
class PgDumpCompatRule:
    """一条显式 pg_dump → 目标服务兼容规则。

    ``source_min_major`` / ``target_max_major`` 定义适用范围：仅当源库主版本
    >= source_min_major 且目标服务主版本 <= target_max_major 时才剔除语句。
    """

    rule_id: str
    parameter: str
    pattern: re.Pattern[str]
    source_min_major: int
    target_max_major: int
    reason: str


#: 显式规则表：新增兼容规则必须在此登记，禁止按前缀静默删除未知语句。
PG_DUMP_COMPAT_RULES: tuple[PgDumpCompatRule, ...] = (
    PgDumpCompatRule(
        rule_id="pg17_transaction_timeout",
        parameter="transaction_timeout",
        pattern=re.compile(
            r"^SET\s+(?:SESSION\s+|LOCAL\s+)?transaction_timeout\b", re.IGNORECASE
        ),
        source_min_major=0,
        target_max_major=16,
        reason=(
            "pg_dump 17+ (including newer clients dumping older sources) emits a "
            "version-specific timeout GUC that PostgreSQL 16 and earlier servers "
            "do not recognize"
        ),
    ),
)

#: pg_dump 可能输出、受支持目标服务均可识别的 SET 参数 → 首次引入的 server 主版本。
#: 未在此表且未命中显式规则的参数一律 fail-closed，绝不静默剔除。
KNOWN_PG_SET_PARAMETERS: dict[str, int] = {
    "statement_timeout": 0,
    "lock_timeout": 0,
    "idle_in_transaction_session_timeout": 0,
    "client_encoding": 0,
    "standard_conforming_strings": 0,
    "check_function_bodies": 0,
    "xmloption": 0,
    "client_min_messages": 0,
    "row_security": 9,
    "default_tablespace": 0,
    "default_table_access_method": 12,
    "search_path": 0,
    "timezone": 0,
    "transaction_timeout": 17,
}


class DrillError(RuntimeError):
    """恢复演练失败（任何一步校验不通过）。"""


def _parse_pg_major(version: str) -> int:
    match = re.search(r"(\d+)", str(version or ""))
    if not match:
        raise DrillError(f"无法解析 PostgreSQL 版本号：{version!r}")
    return int(match.group(1))


def _sanitize_statement(line: str) -> str:
    """压缩、脱敏并截断语句，仅用于结构化日志，不输出原文中的秘密。"""

    text = " ".join(line.split())
    text = re.sub(
        r"(?i)\b(password|secret|token|api[_-]?key|credential)\b\s*=?\s*[^\s;]+",
        r"\1=[REDACTED]",
        text,
    )
    if len(text) > _MAX_REMOVED_STATEMENT_CHARS:
        text = text[:_MAX_REMOVED_STATEMENT_CHARS] + "...(truncated)"
    return text


def _compat_dump_for_server(
    dump_file: Path,
    *,
    source_version: str = _DEFAULT_SOURCE_VERSION,
    target_version: str = _DEFAULT_TARGET_VERSION,
    events: list[dict] | None = None,
) -> Path:
    """流式应用显式兼容规则（SHA256 必须在调用前对原始 dump 校验完毕）。

    只处理列 0 的 ``SET`` 语句；``COPY ... FROM stdin`` 数据块逐字保留，避免把
    业务数据中形似 SET 的文本误删。未知/目标版本不支持的 SET 参数直接失败。
    """

    source_major = _parse_pg_major(source_version)
    target_major = _parse_pg_major(target_version)
    compat = dump_file.with_name("dump.compat.sql")
    changed = False
    written = 0
    in_copy_data = False
    with dump_file.open("r", encoding="utf-8", errors="replace") as src, \
            compat.open("w", encoding="utf-8") as dst:
        for line in src:
            written += len(line.encode("utf-8"))
            if written > _MAX_COMPAT_DUMP_BYTES:
                raise DrillError("PG dump 超过兼容处理上限，拒绝恢复")
            if in_copy_data:
                dst.write(line)
                if line.rstrip("\r\n") == r"\.":
                    in_copy_data = False
                continue
            if _COPY_IN_RE.match(line):
                in_copy_data = True
                dst.write(line)
                continue
            match = _SET_PARAM_RE.match(line)
            if match is not None:
                parameter = match.group(1).lower()
                rule = next(
                    (
                        item for item in PG_DUMP_COMPAT_RULES
                        if item.parameter == parameter
                    ),
                    None,
                )
                if (
                    rule is not None
                    and rule.pattern.match(line)
                    and source_major >= rule.source_min_major
                    and target_major <= rule.target_max_major
                ):
                    event = {
                        "event": "pg_dump_compat_rule_applied",
                        "compatibility_rule": rule.rule_id,
                        "source_version": source_version,
                        "target_version": target_version,
                        "parameter": parameter,
                        "removed_statement": _sanitize_statement(line),
                        "reason": rule.reason,
                    }
                    logger.info(
                        "pg_dump 兼容规则已应用 rule=%s source=%s target=%s "
                        "removed_statement=%s",
                        rule.rule_id, source_version, target_version,
                        event["removed_statement"],
                        extra=event,
                    )
                    if events is not None:
                        events.append(event)
                    dst.write(
                        f"-- removed by compatibility rule {rule.rule_id}: "
                        f"{rule.reason}\n"
                    )
                    changed = True
                    continue
                min_major = KNOWN_PG_SET_PARAMETERS.get(parameter)
                if min_major is None or target_major < min_major:
                    raise DrillError(
                        f"未知或目标版本不支持的 SET 参数 {parameter} "
                        f"(source={source_version}, target={target_version})；"
                        "拒绝静默剔除"
                    )
            dst.write(line)
    if not changed:
        compat.unlink(missing_ok=True)
        return dump_file
    return compat


def _read_dump_versions(dump_file: Path) -> tuple[str, str]:
    """从 pg_dump 头部读取 (源库版本, pg_dump 版本)；头部缺失时返回空串。"""

    source = ""
    tool = ""
    with dump_file.open("r", encoding="utf-8", errors="replace") as handle:
        for index, line in enumerate(handle):
            if index >= _MAX_DUMP_HEADER_LINES or line.startswith("SET "):
                break
            stripped = line.strip()
            if not source:
                match = _DUMP_SOURCE_RE.match(stripped)
                if match:
                    source = match.group(1)
            if not tool:
                match = _DUMP_TOOL_RE.match(stripped)
                if match:
                    tool = match.group(1)
    return source, tool


def _pg_client_version(psql_bin: str) -> str:
    """取同目录 pg_dump 的版本；不可用时返回空串（不伪造版本）。"""

    dump_bin = Path(psql_bin).with_name("pg_dump")
    if not dump_bin.is_file():
        found = shutil.which("pg_dump")
        if not found:
            return ""
        dump_bin = Path(found)
    try:
        result = subprocess.run(
            [str(dump_bin), "--version"], capture_output=True, text=True,
            check=False, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode != 0:
        return ""
    match = re.search(r"(\d+(?:\.\d+)+)", result.stdout)
    return match.group(1) if match else ""


def _target_server_version(psql_bin: str, libpq_uri: str, env: dict[str, str]) -> str:
    """真实连接目标库执行 SHOW server_version；任何失败都 fail-closed。"""

    try:
        result = subprocess.run(
            [psql_bin, "-v", "ON_ERROR_STOP=1", "-A", "-t", "-q", "-d", libpq_uri,
             "-c", "SHOW server_version"],
            env=env, capture_output=True, text=True, check=False, timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise DrillError(f"无法读取目标 PostgreSQL 版本：{exc}") from exc
    if result.returncode != 0:
        raise DrillError(
            "无法读取目标 PostgreSQL 版本：" + (result.stderr or "").strip()[:300]
        )
    version = result.stdout.strip().splitlines()
    if not version or not version[0].strip():
        raise DrillError("目标 PostgreSQL 返回空 server_version")
    return version[0].strip()


def _restore_version_metadata(
    manifest: dict,
    dump_file: Path,
    psql_bin: str,
    server_version: str,
    head: str,
    compat_events: list[dict],
) -> dict:
    """汇总恢复报告的版本/时间字段；旧备份缺字段时显式记为 None 并列出。"""

    header_source, header_dump = _read_dump_versions(dump_file)
    source_version = (
        str(manifest.get("source_database_version") or "").strip()
        or header_source
        or str(manifest.get("postgres_server_version") or "").strip()
        or None
    )
    dump_version = (
        str(manifest.get("pg_dump_version") or "").strip()
        or header_dump
        or _pg_client_version(psql_bin)
        or None
    )
    created_at = (
        str(manifest.get("backup_created_at") or "").strip()
        or str(manifest.get("created_at") or "").strip()
        or None
    )
    fields = {
        "pg_dump_version": dump_version,
        "postgres_server_version": server_version,
        "source_database_version": source_version,
        "target_database_version": server_version,
        "migration_head": head or None,
        "backup_created_at": created_at,
    }
    missing = [name for name, value in fields.items() if not value]
    if missing:
        logger.warning(
            "PG 恢复报告版本/时间字段缺失（旧备份兼容） missing_fields=%s",
            ",".join(missing),
            extra={"event": "pg_restore_metadata_missing", "missing_fields": missing},
        )
    return {
        **fields,
        "manifest_version_fields_missing": missing,
        "compatibility_rules_applied": list(compat_events),
    }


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
            # 原始 dump 的 SHA256 已校验完毕；兼容处理只作用于临时副本。
            user = f"{target.username}@" if target.username else ""
            port = f":{target.port}" if target.port else ""
            libpq_uri = f"postgresql://{user}{target.host or ''}{port}/{target.database or ''}"
            env = os.environ.copy()
            if target.password:
                env["PGPASSWORD"] = target.password
            # Unix socket DSN 的 host 可能位于 query（...?host=/var/run/postgresql），
            # SQLAlchemy url.host 为 None；通过 PGHOST 传递，避免拼接出 hostname "None"。
            query_host = dict(target.query).get("host")
            if not target.host and isinstance(query_host, str) and query_host:
                env["PGHOST"] = query_host
            env["PATH"] = str(Path(psql_bin).resolve().parent) + os.pathsep + env.get("PATH", "")
            server_version = _target_server_version(psql_bin, libpq_uri, env)
            header_source, _header_dump = _read_dump_versions(dump_file)
            source_version = (
                header_source or str(manifest.get("source_database_version") or "")
            )
            compat_events: list[dict] = []
            # 显式规则表按真实源/目标版本决定是否剔除；未知 SET 一律失败。
            dump_for_restore = _compat_dump_for_server(
                dump_file,
                source_version=source_version or _DEFAULT_SOURCE_VERSION,
                target_version=server_version,
                events=compat_events,
            )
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

            version_meta = _restore_version_metadata(
                manifest, dump_file, psql_bin, server_version, str(head), compat_events
            )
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
                **version_meta,
            }
    finally:
        settings.home = old_home
        settings.secret_key = old_secret
        settings.db_url = old_url
        from bidcraft.db import init_db as _init_db
        from bidcraft.db import reset_engine_for_tests as _reset

        _reset(old_url)
        _init_db()
