"""v0.34.4 Phase 5：发布证据一致性 Fail-closed 校验（无网络/无外部 CI）。"""

from __future__ import annotations

import json
from pathlib import Path

from scripts.validate_release_evidence import (
    DEFAULT_MATRIX_LEGS,
    DEFAULT_REQUIRED_JOBS,
    DEFAULT_REQUIRED_SUITES,
    validate,
)

SHA = "a" * 40
BASE = "77188ad8302182dd7216e0a9ff4d67b613869a34"
DOCS = (
    "00_RC_MASTER_ACCEPTANCE_REPORT.md", "06_RELEASE_EVIDENCE_VALIDATION_REPORT.md",
    "10_CI_AND_TEST_MATRIX_REPORT.md", "12_REMAINING_RISKS.md",
    "13_RELEASE_DECISION.md",
)


def _suite(passed: int = 10, failed: int = 0, skipped: int = 0,
           *, junit: str = "junit.xml", reason: str = "") -> dict:
    return {
        "collected": passed + failed + skipped, "passed": passed, "failed": failed,
        "skipped": skipped, "junit": junit, "skip_reason": reason,
        "duration_seconds": 1.5,
    }


def _manifest(docs_root: Path | None = None) -> dict:
    documents = {
        name: {"status": "PASS", "commit_sha": SHA, "version": "0.34.4"}
        for name in DOCS
    }
    if docs_root is not None:
        for name in DOCS:
            (docs_root / name).write_text(
                f"# {name}\nVersion: 0.34.4\nBase: {BASE}\nCommit: {SHA}\n"
                "Overall Status: PASS\nRelease Decision: PASS\nCI Evidence: VERIFIED\n",
                encoding="utf-8",
            )
    return {
        "version": "0.34.4", "base_version": "0.34.3", "base_commit": BASE,
        "release_commit": SHA, "tag": "v0.34.4",
        "git": {"tag_sha": SHA, "release_commit_sha": SHA, "ci_commit_sha": SHA,
                "head_sha": SHA},
        "ci_run_id": "12345678901", "ci_overall_status": "PASS",
        "ci_jobs": {name: {"status": "success"} for name in DEFAULT_REQUIRED_JOBS},
        "required_jobs": list(DEFAULT_REQUIRED_JOBS),
        "required_suites": list(DEFAULT_REQUIRED_SUITES),
        "test_results": {name: _suite() for name in DEFAULT_REQUIRED_SUITES},
        "postgres_matrix": {leg: {"status": "PASS"} for leg in DEFAULT_MATRIX_LEGS},
        "artifacts": [{"name": "ci-report", "path": "ci/CI_REPORT.md",
                       "checksum": "b" * 64}],
        "documents": documents,
        "generated_at": "2026-11-30T00:00:00Z", "decision": "PASS",
    }


def _check(m: dict, *, docs_root: Path | None = None, repo: Path | None = None):
    return validate(m, docs_root=docs_root, repo=repo)


def test_release_evidence_complete_pass(tmp_path):
    errors, incomplete, decision = _check(_manifest(tmp_path), docs_root=tmp_path)
    assert (errors, incomplete, decision) == ([], [], "PASS")


def test_release_evidence_missing_fields_fail():
    m = _manifest()
    del m["ci_jobs"]
    errors, _, decision = _check(m)
    assert any("missing field: ci_jobs" in e for e in errors)
    assert decision == "FAIL"


def test_release_tag_sha_mismatch_fail():
    m = _manifest()
    m["git"]["tag_sha"] = "b" * 40
    errors, _, decision = _check(m)
    assert any("SHA mismatch" in e for e in errors)
    assert decision == "FAIL"


def test_release_commit_ci_commit_mismatch_fail():
    m = _manifest()
    m["git"]["ci_commit_sha"] = "c" * 40
    errors, _, decision = _check(m)
    assert any("SHA mismatch" in e for e in errors)
    assert decision == "FAIL"


def test_missing_required_job_fail():
    m = _manifest()
    del m["ci_jobs"]["reliability-tests"]
    errors, _, decision = _check(m)
    assert any("missing required job: reliability-tests" in e for e in errors)
    assert decision == "FAIL"


def test_failed_required_job_fail():
    m = _manifest()
    m["ci_jobs"]["postgres"]["status"] = "failure"
    errors, _, decision = _check(m)
    assert any("postgres" in e for e in errors)
    assert decision == "FAIL"


def test_skipped_required_job_fail():
    m = _manifest()
    m["ci_jobs"]["web"]["status"] = "skipped"
    errors, _, decision = _check(m)
    assert any("skipped" in e for e in errors)
    assert decision == "FAIL"


def test_missing_postgres_matrix_leg_fail():
    m = _manifest()
    del m["postgres_matrix"]["pg16->pg17"]
    errors, _, decision = _check(m)
    assert any("pg16->pg17" in e for e in errors)
    assert decision == "FAIL"


def test_matrix_leg_failure_fail():
    m = _manifest()
    m["postgres_matrix"]["pg17->pg16"]["status"] = "FAIL"
    errors, _, decision = _check(m)
    assert any("pg17->pg16" in e for e in errors)
    assert decision == "FAIL"


def test_missing_junit_fail():
    m = _manifest()
    m["test_results"]["alert-outbox"]["junit"] = ""
    errors, _, decision = _check(m)
    assert any("JUnit" in e for e in errors)
    assert decision == "FAIL"


def test_junit_failure_fail():
    m = _manifest()
    m["test_results"]["sqlite-multiworker"] = _suite(failed=2)
    errors, _, decision = _check(m)
    assert any("JUnit failures" in e for e in errors)
    assert decision == "FAIL"


def test_artifact_missing_fail():
    m = _manifest()
    m["decision"] = "PENDING"
    m["artifacts"] = []
    _errors, incomplete, decision = _check(m)
    assert any("artifacts missing" in i for i in incomplete)
    assert decision == "INCOMPLETE"


def test_artifact_checksum_mismatch_fail():
    m = _manifest()
    m["artifacts"][0]["checksum"] = ""
    errors, _, decision = _check(m)
    assert any("checksum" in e for e in errors)
    assert decision == "FAIL"


def test_report_status_conflict_fail(tmp_path):
    m = _manifest(tmp_path)
    (tmp_path / "10_CI_AND_TEST_MATRIX_REPORT.md").write_text(
        "Overall Status: PASS\nCI Evidence PENDING\n", encoding="utf-8"
    )
    errors, _, decision = _check(m, docs_root=tmp_path)
    assert any("contradictory status" in e for e in errors)
    assert decision == "FAIL"


def test_release_decision_doc_fail_marker_blocks_pass(tmp_path):
    """Markdown 强调标记不能成为绕过证据一致性的漏洞。"""
    m = _manifest(tmp_path)
    (tmp_path / "13_RELEASE_DECISION.md").write_text(
        "Overall Status: **FAIL**\nRelease Decision: **FAIL**\n", encoding="utf-8"
    )
    errors, _, decision = _check(m, docs_root=tmp_path)
    assert decision == "FAIL"
    assert any("contradicts PASS with FAIL" in e for e in errors)
    assert any("does not declare PASS" in e for e in errors)


def test_remaining_risk_closed_pending_conflict_fail(tmp_path):
    m = _manifest(tmp_path)
    m["decision"] = "PENDING"
    m["documents"]["12_REMAINING_RISKS.md"]["status"] = "PENDING"
    _errors, incomplete, decision = _check(m, docs_root=tmp_path)
    assert any("PENDING" in i for i in incomplete)
    assert decision == "INCOMPLETE"


def test_release_decision_generated_from_evidence():
    m = _manifest()
    m["decision"] = "PASS"
    m["test_results"]["alert-outbox"] = _suite(failed=1)
    errors, _, decision = _check(m)
    assert any("declared decision PASS" in e for e in errors)
    assert decision == "FAIL"


def test_release_manifest_schema_validation():
    m = _manifest()
    m["decision"] = "UNKNOWN"
    errors, _, decision = _check(m)
    assert any("decision must be one of" in e for e in errors)
    assert decision == "FAIL"


def test_unauthorized_skip_fail():
    m = _manifest()
    m["test_results"]["backend pytest"] = _suite(skipped=3)
    errors, _, decision = _check(m)
    assert any("unauthorized skipped" in e for e in errors)
    assert decision == "FAIL"


def test_pending_manifest_incomplete_not_fail():
    """PENDING 表示证据尚未生成：必须 INCOMPLETE，不能冒充 PASS 或硬性 FAIL。"""
    m = _manifest()
    m["decision"] = "PENDING"
    m["ci_jobs"] = {}
    m["test_results"] = {}
    m["postgres_matrix"] = {}
    m["artifacts"] = []
    errors, incomplete, decision = _check(m)
    assert errors == [] and decision == "INCOMPLETE"
    assert any("missing required job" in i for i in incomplete)
    assert any("postgres matrix leg" in i for i in incomplete)


def test_manifest_json_roundtrip(tmp_path):
    m = _manifest(tmp_path)
    path = tmp_path / "release-evidence.json"
    path.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
    loaded = json.loads(path.read_text(encoding="utf-8"))
    errors, incomplete, decision = _check(loaded, docs_root=tmp_path)
    assert decision == "PASS" and not errors and not incomplete
