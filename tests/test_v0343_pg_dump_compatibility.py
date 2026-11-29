"""v0.34.3 Phase 5：pg_dump 兼容规则表的单元验证（无需真实 PostgreSQL）。

覆盖：显式 rule id / 适用范围 / reason、结构化日志、未知 SET 失败关闭、
COPY 数据块与同版本恢复不受影响、原始 dump 不被改写（SHA256 不变）。
"""

from __future__ import annotations

import hashlib
import logging

import pytest

from bidcraft.services import restore_drill
from bidcraft.services.restore_drill import (
    PG_DUMP_COMPAT_RULES,
    DrillError,
    _compat_dump_for_server,
    _parse_pg_major,
    _read_dump_versions,
    _sanitize_statement,
)

RULE_ID = "pg17_transaction_timeout"


def _dump(tmp_path, text: str):
    path = tmp_path / "dump.sql"
    path.write_text(text, encoding="utf-8")
    return path


def test_rule_table_is_explicit_and_has_required_metadata():
    assert PG_DUMP_COMPAT_RULES, "必须存在显式兼容规则表"
    ids = {rule.rule_id for rule in PG_DUMP_COMPAT_RULES}
    assert RULE_ID in ids
    rule = next(item for item in PG_DUMP_COMPAT_RULES if item.rule_id == RULE_ID)
    assert rule.parameter == "transaction_timeout"
    # 该 GUC 由 pg_dump 客户端生成（17+），源库版本不影响其出现。
    assert rule.source_min_major == 0
    assert rule.target_max_major == 16
    assert rule.reason and rule.pattern.match("SET transaction_timeout = 0;")


def test_known_set_lines_are_untouched(tmp_path):
    known = (
        "-- Dumped from database version 17.12\n"
        "-- Dumped by pg_dump version 17.12\n"
        "SET statement_timeout = 0;\n"
        "SET lock_timeout = 0;\n"
        "SET idle_in_transaction_session_timeout = 0;\n"
        "SET client_encoding = 'UTF8';\n"
        "SELECT pg_catalog.set_config('search_path', '', false);\n"
        "SET default_table_access_method = heap;\n"
        "SELECT 1;\n"
    )
    dump = _dump(tmp_path, known)
    assert _compat_dump_for_server(dump, source_version="17.12", target_version="16.10") == dump
    assert (tmp_path / "dump.compat.sql").exists() is False


def test_rule_filters_only_for_declared_version_applicability(tmp_path, caplog):
    dump = _dump(
        tmp_path,
        "SET transaction_timeout = 0;\nSET statement_timeout = 0;\nSELECT 1;\n",
    )
    original_sha = hashlib.sha256(dump.read_bytes()).hexdigest()
    events: list[dict] = []
    with caplog.at_level(logging.INFO, logger="bidcraft.services.restore_drill"):
        compat = _compat_dump_for_server(
            dump, source_version="17.12 (Debian 17.12)", target_version="16.10",
            events=events,
        )
    assert compat != dump
    body = compat.read_text(encoding="utf-8")
    assert "SET transaction_timeout" not in body
    assert "SET statement_timeout = 0;" in body
    assert "SELECT 1;" in body
    # 原始 dump 一字不改，兼容副本与 SHA256 校验对象严格分离。
    assert hashlib.sha256(dump.read_bytes()).hexdigest() == original_sha

    assert len(events) == 1
    event = events[0]
    assert event["event"] == "pg_dump_compat_rule_applied"
    assert event["compatibility_rule"] == RULE_ID
    assert event["source_version"] == "17.12 (Debian 17.12)"
    assert event["target_version"] == "16.10"
    assert event["removed_statement"] == "SET transaction_timeout = 0;"
    assert event["reason"]

    records = [
        record for record in caplog.records
        if getattr(record, "compatibility_rule", None) == RULE_ID
    ]
    assert len(records) == 1
    assert records[0].source_version == "17.12 (Debian 17.12)"
    assert records[0].target_version == "16.10"
    assert records[0].removed_statement == "SET transaction_timeout = 0;"


@pytest.mark.parametrize("version", ["17.12", "18.0"])
def test_no_filter_when_target_is_not_affected(tmp_path, version):
    dump = _dump(tmp_path, "SET transaction_timeout = 0;\nSELECT 1;\n")
    assert _compat_dump_for_server(dump, source_version="17.12", target_version=version) == dump
    assert "SET transaction_timeout = 0;" in dump.read_text(encoding="utf-8")


def test_unknown_set_parameter_fails_closed(tmp_path):
    dump = _dump(tmp_path, "SET future_new_guc = 'x';\nSELECT 1;\n")
    with pytest.raises(DrillError, match="future_new_guc|拒绝静默剔除"):
        _compat_dump_for_server(dump, source_version="17.12", target_version="16.10")
    compat = tmp_path / "dump.compat.sql"
    if compat.exists():
        assert "SET future_new_guc" not in compat.read_text(encoding="utf-8")


def test_newer_pg_dump_emits_timeout_for_older_source_too(tmp_path):
    """云端实证：pg_dump 18 对 PG16 源库也会输出该 GUC。

    该 GUC 只由客户端生成，目标服务端 <17 时必须过滤；不能因为源库版本低
    就误判为未知参数。真正的未知 SET 仍然 fail-closed（见上一个测试）。
    """

    dump = _dump(tmp_path, "SET transaction_timeout = 0;\nSELECT 1;\n")
    compat = _compat_dump_for_server(dump, source_version="16.10", target_version="16.10")
    assert "SET transaction_timeout" not in compat.read_text(encoding="utf-8")

    dump17 = _dump(tmp_path, "SET transaction_timeout = 0;\nSELECT 1;\n")
    assert _compat_dump_for_server(
        dump17, source_version="16.10", target_version="17.12"
    ) == dump17


def test_session_and_local_prefixes_are_filtered(tmp_path):
    dump = _dump(
        tmp_path,
        "SET SESSION transaction_timeout = 0;\nSET LOCAL transaction_timeout = 5;\n",
    )
    compat = _compat_dump_for_server(dump, source_version="17", target_version="16")
    body = compat.read_text(encoding="utf-8")
    assert "transaction_timeout = 0" not in body
    assert "transaction_timeout = 5" not in body


def test_copy_data_block_is_preserved_verbatim(tmp_path):
    dump = _dump(
        tmp_path,
        "COPY public.t (note) FROM stdin;\n"
        "SET transaction_timeout = 0;\n"
        "\\.\n"
        "SELECT 1;\n",
    )
    compat = _compat_dump_for_server(dump, source_version="17", target_version="16")
    body = compat.read_text(encoding="utf-8")
    assert "SET transaction_timeout = 0;" in body  # 业务数据中被逐字保留
    assert "SELECT 1;" in body


def test_sanitize_statement_truncates_and_redacts():
    long_line = "SET password = 'hunter2'; -- " + ("a" * 500)
    sanitized = _sanitize_statement(long_line)
    assert "hunter2" not in sanitized
    assert "[REDACTED]" in sanitized
    assert len(sanitized) <= 160 + len("...(truncated)")
    assert "...(truncated)" in sanitized


def test_read_dump_versions_and_major_parser(tmp_path):
    dump = _dump(
        tmp_path,
        "-- PostgreSQL database dump\n"
        "-- Dumped from database version 17.12 (Debian 17.12-0+deb13u1)\n"
        "-- Dumped by pg_dump version 16.10 (Ubuntu 16.10)\n"
        "SELECT 1;\n",
    )
    assert _read_dump_versions(dump) == (
        "17.12 (Debian 17.12-0+deb13u1)",
        "16.10 (Ubuntu 16.10)",
    )
    assert _parse_pg_major("17.12 (Debian ...)") == 17
    with pytest.raises(DrillError, match="无法解析"):
        _parse_pg_major("not-a-version")


def test_compat_requires_explicit_rule_not_prefix_deletion(tmp_path):
    """没有登记的未知 SET 不允许因“看起来像版本参数”而被静默去掉。"""

    dump = _dump(tmp_path, "SET made_up_guc = on;\n")
    with pytest.raises(DrillError):
        _compat_dump_for_server(dump)
    assert restore_drill.PG_DUMP_COMPAT_RULES[0].rule_id == RULE_ID
