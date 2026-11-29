"""v0.34.3 Phase 5：恢复报告版本/时间字段 unit tests（无需真实 PostgreSQL）。

main agent 负责 cli.py 的备份 manifest 写入；本模块只验证恢复侧如何读取
manifest 新字段、如何从 pg_dump 头部 / psql 兜底，以及旧备份缺字段时的
显式 (None + missing list) 行为。
"""

from __future__ import annotations

import os
import stat

import pytest

from bidcraft.services import restore_drill as rd
from bidcraft.services.restore_drill import _pg_client_version, _restore_version_metadata

REPORT_FIELDS = (
    "pg_dump_version",
    "postgres_server_version",
    "source_database_version",
    "target_database_version",
    "migration_head",
    "backup_created_at",
)


def _dump(tmp_path, header: str):
    path = tmp_path / "dump.sql"
    path.write_text(header + "\nSELECT 1;\n", encoding="utf-8")
    return path


def test_manifest_fields_are_recorded_when_present(tmp_path):
    manifest = {
        "pg_dump_version": "17.12",
        "postgres_server_version": "17.12",
        "source_database_version": "17.12",
        "target_database_version": "16.10",
        "backup_created_at": "2026-11-29T00:00:00+00:00",
    }
    meta = _restore_version_metadata(
        manifest, _dump(tmp_path, "-- Dumped by pg_dump version 16.2"),
        "psql", "16.10 (Debian)", "0019_alert_lifecycle", [],
    )
    for field in REPORT_FIELDS:
        assert field in meta
    assert meta["pg_dump_version"] == "17.12"
    assert meta["source_database_version"] == "17.12"
    assert meta["postgres_server_version"] == "16.10 (Debian)"
    assert meta["target_database_version"] == "16.10 (Debian)"
    assert meta["migration_head"] == "0019_alert_lifecycle"
    assert meta["backup_created_at"] == "2026-11-29T00:00:00+00:00"
    assert meta["manifest_version_fields_missing"] == []


def test_dump_header_is_fallback_for_versions(tmp_path):
    dump = _dump(
        tmp_path,
        "-- Dumped from database version 17.12 (Debian 17.12)\n"
        "-- Dumped by pg_dump version 17.12 (Debian 17.12)",
    )
    meta = _restore_version_metadata({}, dump, "psql", "16.10", "0019_alert_lifecycle", [])
    assert meta["source_database_version"] == "17.12 (Debian 17.12)"
    assert meta["pg_dump_version"] == "17.12 (Debian 17.12)"
    assert meta["backup_created_at"] is None
    assert meta["manifest_version_fields_missing"] == ["backup_created_at"]


def test_old_backup_missing_fields_is_explicit(tmp_path, monkeypatch):
    # 隔离 CI 上已安装的 pg_dump：旧备份字段缺失场景不能依赖本机工具链。
    monkeypatch.setattr(rd.shutil, "which", lambda name: None)
    meta = _restore_version_metadata(
        {"created_at": "2026-01-01T00:00:00+00:00"},
        _dump(tmp_path, "-- PostgreSQL database dump"),
        "/nonexistent/psql", "16.10", "0019_alert_lifecycle", [],
    )
    assert meta["pg_dump_version"] is None
    assert meta["source_database_version"] is None
    assert meta["backup_created_at"] == "2026-01-01T00:00:00+00:00"
    assert set(meta["manifest_version_fields_missing"]) == {
        "pg_dump_version", "source_database_version"
    }
    # 缺失字段明确为 None，不能伪造为 "unknown"/"0" 之类的假值。
    assert all(meta[field] is None for field in meta["manifest_version_fields_missing"])


def test_legacy_postgres_server_version_used_as_source_fallback(tmp_path):
    meta = _restore_version_metadata(
        {"postgres_server_version": "16.10", "created_at": "2026-01-01T00:00:00+00:00"},
        _dump(tmp_path, "-- PostgreSQL database dump"),
        "/nonexistent/psql", "17.12", "0019_alert_lifecycle", [],
    )
    assert meta["source_database_version"] == "16.10"
    assert meta["target_database_version"] == "17.12"


def test_compatibility_events_are_echoed_in_report(tmp_path):
    event = {
        "event": "pg_dump_compat_rule_applied",
        "compatibility_rule": "pg17_transaction_timeout",
        "source_version": "17.12",
        "target_version": "16.10",
        "removed_statement": "SET transaction_timeout = 0;",
        "reason": "target server rejects GUC",
    }
    meta = _restore_version_metadata(
        {}, _dump(tmp_path, "-- dump"), "psql", "16.10", "0019_alert_lifecycle", [event]
    )
    assert meta["compatibility_rules_applied"] == [event]


@pytest.mark.skipif(os.name != "posix", reason="需要可执行 shell 脚本模拟 pg_dump")
def test_pg_dump_client_version_fallback(tmp_path):
    fake_dir = tmp_path / "bin"
    fake_dir.mkdir()
    psql = fake_dir / "psql"
    psql.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    dump_bin = fake_dir / "pg_dump"
    dump_bin.write_text(
        "#!/bin/sh\nprintf 'pg_dump (PostgreSQL) 16.10\\n'\n", encoding="utf-8"
    )
    for script in (psql, dump_bin):
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
    assert _pg_client_version(str(psql)) == "16.10"


def test_pg_dump_client_version_missing_is_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "bidcraft.services.restore_drill.shutil.which", lambda name: None
    )
    assert _pg_client_version(str(tmp_path / "missing" / "psql")) == ""
