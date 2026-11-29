"""v0.34.3 Phase 5：PG16 dump → PG17 server 真实恢复（opt-in，反向跨版本组合）。

需要 BIDCRAFT_TEST_PG16_URL / BIDCRAFT_TEST_PG17_URL 与匹配主版本的
pg_dump/psql；缺失时明确 SKIP，不伪造通过结论。
"""

from __future__ import annotations

from pathlib import Path

try:
    from postgres.test_v0343_pg_matrix_common import run_matrix_scenario
except ImportError:  # 以 repo root 为 sys.path 的调用方式
    from tests.postgres.test_v0343_pg_matrix_common import run_matrix_scenario


def test_pg16_dump_to_pg17_server_real_restore(tmp_path: Path) -> None:
    report = run_matrix_scenario(16, 17, tmp_path)
    assert report["source_database_version"].startswith("16")
    assert report["target_database_version"].startswith("17")
    assert report["compatibility_rules_applied"] == []
