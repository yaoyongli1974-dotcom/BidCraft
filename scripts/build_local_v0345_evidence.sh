#!/usr/bin/env bash
# 从本地真实 JUnit / CI job 结果 / Artifact 文件生成 v0.34.5 发布证据。
# 仅用于本地预检；正式放行仍由 CI 中 finalize_v0345_evidence.py 依据云端证据生成。
set -euo pipefail
cd "$(dirname "$0")/.."

RC=docs/development/rc/v0.34.5
ART=$RC/artifacts
PY=.venv/bin/python
BASE=2d02268ffac77f2f7b83b76f7383d71e11196d44
SHA=$(git rev-parse HEAD)

JUNIT=(
  --junit "backend pytest=artifacts/backend-pytest.xml"
  --junit "PostgreSQL=artifacts/postgresql.xml"
  --junit "PG compat 16->16=artifacts/pg-compat-matrix.xml"
  --junit "PG compat 17->17=artifacts/pg-compat-matrix.xml"
  --junit "PG compat 17->16=artifacts/pg-compat-matrix.xml"
  --junit "PG compat 16->17=artifacts/pg-compat-matrix.xml"
  --junit "docx render=artifacts/docx-render.xml"
  --junit "reconciliation-scheduler=artifacts/reconciliation-scheduler.xml"
  --junit "sqlite-multiworker=artifacts/sqlite-multiworker.xml"
  --junit "alert-outbox=artifacts/alert-outbox.xml"
  --junit "alert-delivery-failure=artifacts/alert-delivery-failure.xml"
  --junit "migration-compatibility=artifacts/migration-compatibility.xml"
  --junit "long-running-reliability-smoke=artifacts/long-running-reliability-smoke.xml"
  --junit "postgres-reliability=artifacts/postgres-reliability.xml"
  --junit "reliability-api=artifacts/postgres-reliability.xml"
  --junit "alert-archive=artifacts/alert-delivery-failure.xml"
)

ARTIFACTS=()
for f in "$ART"/*.xml "$ART"/bandit.json; do
  [ -f "$f" ] || continue
  ARTIFACTS+=(--artifact "$(basename "$f")=artifacts/$(basename "$f")")
done

JOBS=()
for name in python-lint python-tests docker-image web postgres postgres-compat-matrix \
            docx-render security-dependency-audit security-sast security-secret-scan \
            reliability-tests long-running-reliability-smoke release-evidence-validation; do
  # 本地仅预检：云端 job 尚未运行，不声明 success —— 与 CI 证据闭环保持诚实。
  JOBS+=(--job "$name=PENDING")
done

$PY scripts/generate_release_evidence.py \
  --docs-root "$RC" --repo . --output "$RC/release-evidence.json" \
  --release-commit "$SHA" --base-commit "$BASE" \
  --ci-commit-sha "$SHA" \
  --decision PENDING \
  "${JUNIT[@]}" "${ARTIFACTS[@]}" "${JOBS[@]}" \
  --matrix-leg "pg16->pg16=PENDING" --matrix-leg "pg17->pg17=PENDING" \
  --matrix-leg "pg17->pg16=PENDING" --matrix-leg "pg16->pg17=PENDING"

$PY scripts/generate_v0345_reports.py --manifest "$RC/release-evidence.json" \
  --docs-root "$RC" --repo .

$PY scripts/write_v0345_decision.py --manifest "$RC/release-evidence.json" \
  --docs-root "$RC" --repo .

set +e
$PY scripts/validate_release_evidence.py --manifest "$RC/release-evidence.json" \
  --repo . --docs-root "$RC" --artifacts-root "$RC" --junit-root "$RC" \
  --output "$ART/evidence-validation.md"
VALIDATOR_RC=$?
set -e
echo "Local precheck manifest generated at $RC/release-evidence.json (validator rc=$VALIDATOR_RC)"
