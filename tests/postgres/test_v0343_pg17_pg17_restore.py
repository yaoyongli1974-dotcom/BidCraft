"""v0.34.3 Phase 5：PG17 dump → PG17 server 真实恢复（opt-in）。

需要 BIDCRAFT_TEST_PG17_URL 与匹配主版本的 pg_dump/psql；缺失时明确 SKIP。
"""

from __future__ import annotations

from pathlib import Path

try:
    from postgres.test_v0343_pg_matrix_common import run_matrix_scenario
except ImportError:  # 以 repo root 为 sys.path 的调用方式
    from tests.postgres.test_v0343_pg_matrix_common import run_matrix_scenario


def test_pg17_to_pg17_real_restore(tmp_path: Path) -> None:
    report = run_matrix_scenario(17, 17, tmp_path)
    assert report["source_database_version"].startswith("17")
    assert report["target_database_version"].startswith("17")
