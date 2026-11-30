"""v0.34.5：发布证据一致性 Fail-closed 校验与不可降级门禁（无网络/无外部 CI）。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from scripts.validate_release_evidence import (
    DEFAULT_MATRIX_LEGS,
    DEFAULT_REQUIRED_JOBS,
    DEFAULT_REQUIRED_SUITES,
    artifact_report,
    validate,
)

SHA = "a" * 40
BASE = "4bc2fd37076048a4ad026f5a3aa5e42cd02e4c4e"
DOCS = (
    "00_RC_MASTER_ACCEPTANCE_REPORT.md", "01_BASELINE_AND_CHANGELOG.md",
    "02_RELEASE_GATE_HARDENING_REPORT.md", "03_ARTIFACT_SHA256_VALIDATION_REPORT.md",
    "04_OUTBOX_ATOMIC_FENCING_REPORT.md", "05_TEST_EVIDENCE_CONSISTENCY_REPORT.md",
    "06_CI_AND_SECURITY_REPORT.md", "07_DATABASE_COMPATIBILITY_REPORT.md",
    "08_REMAINING_RISKS.md", "09_RELEASE_DECISION.md",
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
                f"# {name}\nVersion: 0.34.5\nBase: {BASE}\nCommit: {SHA}\n"
                "Overall Status: PASS\nRelease Decision: PASS\nCI Evidence: VERIFIED\n",
                encoding="utf-8",
            )
    return {
        "version": "0.34.5", "base_version": "0.34.4", "base_commit": BASE,
        "release_commit": SHA, "tag": "v0.34.5",
        "git": {"tag_sha": SHA, "release_commit_sha": SHA, "ci_commit_sha": SHA,
                "head_sha": SHA},
        "ci_run_id": "12345678901", "ci_overall_status": "PASS",
        "ci_jobs": {name: {"status": "success"} for name in DEFAULT_REQUIRED_JOBS},
        "required_jobs": list(DEFAULT_REQUIRED_JOBS),
        "required_suites": list(DEFAULT_REQUIRED_SUITES),
        "test_results": {name: _suite() for name in DEFAULT_REQUIRED_SUITES},
        "postgres_matrix": {leg: {"status": "PASS"} for leg in DEFAULT_MATRIX_LEGS},
        "artifacts": [{"name": "ci-report", "path": "ci/CI_REPORT.md",
                       "checksum": "b" * 64, "size": 1234, "source_commit": SHA}],
        "documents": documents,
        "generated_at": "2026-11-30T00:00:00Z", "decision": "PASS",
    }


def _check(m: dict, *, docs_root: Path | None = None, repo: Path | None = None,
           artifacts_root: Path | None = None, junit_root: Path | None = None):
    return validate(m, docs_root=docs_root, repo=repo, artifacts_root=artifacts_root,
                    junit_root=junit_root)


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
    (tmp_path / "06_CI_AND_SECURITY_REPORT.md").write_text(
        "Overall Status: PASS\nCI Evidence PENDING\n", encoding="utf-8"
    )
    errors, _, decision = _check(m, docs_root=tmp_path)
    assert any("contradictory status" in e for e in errors)
    assert decision == "FAIL"


def test_release_decision_doc_fail_marker_blocks_pass(tmp_path):
    """Markdown 强调标记不能成为绕过证据一致性的漏洞。"""
    m = _manifest(tmp_path)
    (tmp_path / "09_RELEASE_DECISION.md").write_text(
        "Overall Status: **FAIL**\nRelease Decision: **FAIL**\n", encoding="utf-8"
    )
    errors, _, decision = _check(m, docs_root=tmp_path)
    assert decision == "FAIL"
    assert any("contradicts PASS with FAIL" in e for e in errors)
    assert any("does not declare PASS" in e for e in errors)


def test_remaining_risk_closed_pending_conflict_fail(tmp_path):
    m = _manifest(tmp_path)
    m["decision"] = "PENDING"
    m["documents"]["08_REMAINING_RISKS.md"]["status"] = "PENDING"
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


# ---------------------------------------------------------------------------
# v0.34.5：不可降级门禁（Manifest 只能增加，不能删改强制项）
# ---------------------------------------------------------------------------


def test_manifest_cannot_remove_required_job():
    m = _manifest()
    m["required_jobs"] = [name for name in m["required_jobs"] if name != "postgres"]
    errors, _, decision = _check(m)
    assert any("required_jobs cannot remove mandatory item: postgres" in e for e in errors)
    assert decision == "FAIL"


def test_manifest_cannot_remove_required_suite():
    m = _manifest()
    m["required_suites"] = [name for name in m["required_suites"]
                            if name != "alert-outbox"]
    errors, _, decision = _check(m)
    assert any("required_suites cannot remove mandatory item: alert-outbox" in e
               for e in errors)
    assert decision == "FAIL"


@pytest.mark.parametrize("field", ["required_jobs", "required_suites"])
def test_empty_required_array_cannot_bypass(field):
    m = _manifest()
    m[field] = []
    errors, _, decision = _check(m)
    assert any(f"{field} must not be empty" in e for e in errors)
    assert decision == "FAIL"


@pytest.mark.parametrize("field", ["required_jobs", "required_suites"])
def test_missing_required_array_still_enforces_defaults(field):
    m = _manifest()
    del m[field]
    errors, _, decision = _check(m)
    assert any(f"missing field: {field}" in e for e in errors)
    assert decision == "FAIL"


@pytest.mark.parametrize("field", ["required_jobs", "required_suites"])
def test_duplicate_required_entries_fail(field):
    m = _manifest()
    m[field] = list(m[field]) + [m[field][0]]
    errors, _, decision = _check(m)
    assert any(f"duplicate {field}" in e for e in errors)
    assert decision == "FAIL"


def test_extra_required_entries_allowed(tmp_path):
    m = _manifest(tmp_path)
    m["required_jobs"] = list(m["required_jobs"]) + ["extra-ci-job"]
    m["ci_jobs"]["extra-ci-job"] = {"status": "success"}
    m["required_suites"] = list(m["required_suites"]) + ["extra-suite"]
    m["test_results"]["extra-suite"] = _suite()
    errors, incomplete, decision = _check(m, docs_root=tmp_path)
    assert (errors, incomplete, decision) == ([], [], "PASS")


@pytest.mark.parametrize("status", ["SKIPPED", "skipped", "neutral"])
def test_required_job_skipped_variants_fail(status):
    m = _manifest()
    m["ci_jobs"]["python-tests"]["status"] = status
    errors, _, decision = _check(m)
    assert any("required job skipped: python-tests" in e for e in errors)
    assert decision == "FAIL"


def test_required_job_unknown_status_fails():
    m = _manifest()
    m["ci_jobs"]["python-tests"]["status"] = "unknown-state"
    errors, _, decision = _check(m)
    assert any("required job not successful: python-tests" in e for e in errors)
    assert decision == "FAIL"


def test_declared_pass_with_incomplete_evidence_fails():
    m = _manifest()
    m["ci_run_id"] = ""
    m["ci_overall_status"] = ""
    errors, _, decision = _check(m)
    assert decision == "FAIL"
    assert any("declared decision PASS" in e for e in errors)


# ---------------------------------------------------------------------------
# v0.34.5：Artifact 真实 SHA256 / 大小 / 路径安全 / 来源 Commit
# ---------------------------------------------------------------------------


def _artifact_manifest(root: Path, content: bytes = b"real artifact payload",
                       *, rel: str = "artifacts/report.txt", **overrides):
    """构造带真实文件与正确 SHA256 的 Manifest。"""

    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    m = _manifest()
    m["artifacts"] = [{
        "name": "report",
        "path": rel,
        "checksum": hashlib.sha256(content).hexdigest(),
        "size": len(content),
        "source_commit": SHA,
    }]
    m["artifacts"][0].update(overrides)
    return m, target


def test_artifact_real_sha256_pass(tmp_path):
    m, _ = _artifact_manifest(tmp_path)
    checks = artifact_report(m, artifacts_root=tmp_path)
    assert len(checks) == 1 and checks[0].status == "PASS"
    assert checks[0].actual_sha256 == checks[0].expected_sha256
    assert checks[0].actual_size == checks[0].expected_size
    errors, incomplete, decision = _check(m, artifacts_root=tmp_path)
    assert (errors, incomplete, decision) == ([], [], "PASS")


def test_artifact_content_modified_fail(tmp_path):
    m, target = _artifact_manifest(tmp_path)
    target.write_bytes(b"tampered content")
    errors, _, decision = _check(m, artifacts_root=tmp_path)
    assert any("sha256 mismatch" in e for e in errors)
    assert decision == "FAIL"


def test_artifact_wrong_checksum_fail(tmp_path):
    m, _ = _artifact_manifest(tmp_path, checksum="0" * 64)
    errors, _, decision = _check(m, artifacts_root=tmp_path)
    assert any("sha256 mismatch" in e for e in errors)
    assert decision == "FAIL"


def test_artifact_missing_file_fail(tmp_path):
    m, target = _artifact_manifest(tmp_path)
    target.unlink()
    errors, _, decision = _check(m, artifacts_root=tmp_path)
    assert any("artifact file missing" in e for e in errors)
    assert decision == "FAIL"


@pytest.mark.parametrize("rel", ["../outside.txt", "a/../../outside.txt", r"\..\outside.txt"])
def test_artifact_path_traversal_fail(tmp_path, rel):
    m = _manifest()
    m["artifacts"] = [{"name": "report", "path": rel, "checksum": "0" * 64,
                       "size": 1, "source_commit": SHA}]
    errors, _, decision = _check(m, artifacts_root=tmp_path)
    assert any("unsafe artifact path" in e for e in errors)
    assert decision == "FAIL"


def test_artifact_absolute_path_fail(tmp_path):
    m = _manifest()
    m["artifacts"] = [{"name": "report", "path": "/etc/passwd", "checksum": "0" * 64,
                       "size": 1, "source_commit": SHA}]
    errors, _, decision = _check(m, artifacts_root=tmp_path)
    assert any("unsafe artifact path" in e for e in errors)
    assert decision == "FAIL"


def test_artifact_symlink_escape_fail(tmp_path):
    outside = tmp_path.parent / "v0345-outside-target.txt"
    outside.write_bytes(b"secret outside repo")
    (tmp_path / "artifacts").mkdir(parents=True, exist_ok=True)
    link = tmp_path / "artifacts" / "escape.txt"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlink unsupported on this filesystem")
    m = _manifest()
    m["artifacts"] = [{"name": "report", "path": "artifacts/escape.txt",
                       "checksum": hashlib.sha256(outside.read_bytes()).hexdigest(),
                       "size": outside.stat().st_size, "source_commit": SHA}]
    try:
        errors, _, decision = _check(m, artifacts_root=tmp_path)
        assert any("unsafe artifact path" in e for e in errors)
        assert decision == "FAIL"
    finally:
        link.unlink()
        outside.unlink()


def test_artifact_size_mismatch_fail(tmp_path):
    m, _ = _artifact_manifest(tmp_path, size=99999)
    errors, _, decision = _check(m, artifacts_root=tmp_path)
    assert any("size mismatch" in e for e in errors)
    assert decision == "FAIL"


def test_artifact_source_commit_mismatch_fail(tmp_path):
    m, _ = _artifact_manifest(tmp_path, source_commit="f" * 40)
    errors, _, decision = _check(m, artifacts_root=tmp_path)
    assert any("source_commit mismatch" in e for e in errors)
    assert decision == "FAIL"


def test_artifact_report_outputs_both_hashes(tmp_path):
    m, _ = _artifact_manifest(tmp_path)
    check = artifact_report(m, artifacts_root=tmp_path)[0].as_dict()
    assert check["actual_sha256"] == check["expected_sha256"] == hashlib.sha256(
        b"real artifact payload").hexdigest()
    assert check["status"] == "PASS"


# ---------------------------------------------------------------------------
# v0.34.5：JUnit XML 是测试数量的唯一事实来源
# ---------------------------------------------------------------------------


def test_junit_counts_recomputed_and_tamper_detected(tmp_path):
    junit = tmp_path / "artifacts" / "junit.xml"
    junit.parent.mkdir(parents=True, exist_ok=True)
    junit.write_text(
        '<testsuite name="pytest" tests="2" failures="0" errors="0" skipped="0">'
        '<testcase classname="a" name="one"/>'
        '<testcase classname="a" name="two"/>'
        '</testsuite>',
        encoding="utf-8",
    )
    m = _manifest()
    m["test_results"] = {name: _suite() for name in DEFAULT_REQUIRED_SUITES}
    m["test_results"]["backend pytest"] = {
        "collected": 999, "passed": 999, "failed": 0, "skipped": 0,
        "junit": "artifacts/junit.xml", "skip_reason": "",
    }
    errors, _, decision = _check(m, junit_root=tmp_path)
    assert any("junit counts mismatch: backend pytest" in e for e in errors)
    assert decision == "FAIL"


def test_junit_consistent_counts_pass(tmp_path):
    generic = tmp_path / "junit.xml"
    cases = "".join(f'<testcase classname="a" name="case-{i}"/>' for i in range(10))
    generic.write_text(
        f'<testsuite name="pytest" tests="10" failures="0" errors="0" skipped="0">'
        f'{cases}</testsuite>',
        encoding="utf-8",
    )
    junit = tmp_path / "artifacts" / "junit.xml"
    junit.parent.mkdir(parents=True, exist_ok=True)
    junit.write_text(
        '<testsuite name="pytest" tests="2" failures="0" errors="0" skipped="1">'
        '<testcase classname="a" name="one"/>'
        '<testcase classname="a" name="two"><skipped type="pytest.skip"/></testcase>'
        '</testsuite>',
        encoding="utf-8",
    )
    m = _manifest()
    m["test_results"] = {name: _suite() for name in DEFAULT_REQUIRED_SUITES}
    m["test_results"]["backend pytest"] = {
        "collected": 2, "passed": 1, "failed": 0, "skipped": 1,
        "junit": "artifacts/junit.xml", "skip_reason": "显式原因",
    }
    errors, incomplete, decision = _check(m, junit_root=tmp_path)
    assert (errors, incomplete, decision) == ([], [], "PASS")
