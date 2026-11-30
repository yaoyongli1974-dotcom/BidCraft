#!/usr/bin/env bash
# v0.34.5：从真实 pytest 执行生成 RC JUnit 证据（JUnit 是测试数字唯一来源）。
set -euo pipefail
umask 077
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
OUT="docs/development/rc/v0.34.5/artifacts"
mkdir -p "$OUT"
# shellcheck disable=SC1090
set -a; source "$HOME/.local/share/bidcraft-local-test/env"; set +a

run() {
  local label="$1"; shift
  echo "[junit] $label"
  TMPDIR=/tmp/opencode .venv/bin/python -m pytest -o addopts="" -q --junitxml="$OUT/$label.xml" "$@"
}

run reconciliation-scheduler tests/test_v0344_schedule_persistence.py
run sqlite-multiworker tests/test_v0344_sqlite_lease.py
run alert-outbox tests/test_v0344_alert_outbox.py tests/test_v0345_outbox_atomic_fencing.py
run alert-delivery-failure tests/test_v0344_reliability_faults.py
run migration-compatibility tests/test_v0344_migration_compat.py
run postgres-reliability tests/test_v0344_reliability_api.py tests/test_v0344_release_evidence.py
run long-running-reliability-smoke "tests/test_v0344_reliability_faults.py::test_four_worker_concurrent_lease_and_schedule_integrity"
run docx-render tests/test_docx_renderer.py tests/test_docx_validator.py tests/test_batch4_export_engine.py tests/test_batch4_golden.py
echo "[junit] targeted suites done"
