"""v0.34.5：发布证据生成器 / 报告生成器的集成测试（JUnit 为唯一事实来源）。"""

from __future__ import annotations

import json
from pathlib import Path

from scripts import finalize_v0345_evidence as finalize
from scripts import generate_release_evidence as gen
from scripts import generate_v0345_reports as reports
from scripts import validate_release_evidence as ve


def _junit(root: Path, rel: str, *, tests: int = 3, skipped: int = 0) -> str:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    cases = []
    for index in range(tests):
        body = "<skipped message='opt-in env missing'/>" if index < skipped else ""
        cases.append(f'<testcase classname="suite" name="case-{index}">{body}</testcase>')
    path.write_text(
        f'<testsuite name="pytest" tests="{tests}" failures="0" errors="0" '
        f'skipped="{skipped}">' + "".join(cases) + "</testsuite>",
        encoding="utf-8",
    )
    return rel


def test_generated_manifest_passes_full_validation(tmp_path):
    docs = tmp_path / "rc"
    docs.mkdir()
    junit = {}
    for index, name in enumerate(ve.DEFAULT_REQUIRED_SUITES):
        rel = f"artifacts/junit-{index}.xml"
        junit[name] = _junit(docs, rel, tests=index + 2,
                             skipped=1 if index == 0 else 0)
    jobs = {name: "success" for name in ve.DEFAULT_REQUIRED_JOBS}
    artifacts = {"junit-0": junit["backend pytest"]}
    commit = "a" * 40
    for doc_name in (
        "00_RC_MASTER_ACCEPTANCE_REPORT.md", "01_BASELINE_AND_CHANGELOG.md",
        "02_RELEASE_GATE_HARDENING_REPORT.md", "03_ARTIFACT_SHA256_VALIDATION_REPORT.md",
        "04_OUTBOX_ATOMIC_FENCING_REPORT.md", "05_TEST_EVIDENCE_CONSISTENCY_REPORT.md",
        "06_CI_AND_SECURITY_REPORT.md", "07_DATABASE_COMPATIBILITY_REPORT.md",
        "08_REMAINING_RISKS.md", "09_RELEASE_DECISION.md",
    ):
        (docs / doc_name).write_text(
            "# doc\nOverall Status: PASS\nRelease Decision: PASS\n"
            f"CI Evidence: VERIFIED\nCommit: {commit}\n",
            encoding="utf-8",
        )
    manifest = gen.build_evidence(
        docs_root=docs, repo=tmp_path, junit=junit, jobs=jobs, artifacts=artifacts,
        matrix={leg: "PASS" for leg in ve.DEFAULT_MATRIX_LEGS},
        release_commit=commit, tag_sha=commit, ci_commit_sha=commit,
        base_commit="b" * 40, ci_run_id="12345", ci_overall_status="PASS",
        decision="PASS", extra_jobs=[], extra_suites=[],
    )
    errors, incomplete, derived = ve.validate(
        manifest, docs_root=docs, artifacts_root=docs, junit_root=docs,
    )
    assert (errors, incomplete, derived) == ([], [], "PASS")
    artifact = manifest["artifacts"][0]
    assert len(artifact["checksum"]) == 64
    assert artifact["size"] > 0 and artifact["source_commit"] == commit
    assert manifest["test_results"]["backend pytest"]["collected"] == 2
    assert manifest["test_results"]["backend pytest"]["skipped"] == 1
    assert "opt-in env missing" in manifest["test_results"]["backend pytest"]["skip_reason"]


def test_generated_reports_use_junit_counts(tmp_path):
    docs = tmp_path / "rc"
    docs.mkdir()
    junit_rel = _junit(docs, "artifacts/junit.xml", tests=7, skipped=2)
    manifest = {
        "version": ve.VERSION, "base_version": ve.BASE_VERSION,
        "base_commit": "b" * 40, "release_commit": "a" * 40, "tag": ve.TAG,
        "git": {"tag_sha": "a" * 40, "release_commit_sha": "a" * 40,
                "ci_commit_sha": "a" * 40},
        "ci_run_id": "", "ci_overall_status": "PENDING",
        "ci_jobs": {}, "required_jobs": [], "required_suites": [],
        "test_results": {"backend pytest": {
            "collected": 7, "passed": 5, "failed": 0, "skipped": 2,
            "junit": junit_rel, "skip_reason": "opt-in env missing",
        }},
        "postgres_matrix": {}, "artifacts": [], "documents": {},
        "generated_at": "2026-11-30T00:00:00Z", "decision": "PENDING",
    }
    (docs / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    generated = reports.build_docs(
        manifest, docs_root=docs, repo=tmp_path, derived="INCOMPLETE",
        errors=[], incomplete=["cloud CI missing"],
    )
    consistency = generated["05_TEST_EVIDENCE_CONSISTENCY_REPORT.md"]
    assert "7 collected / 5 passed /" in consistency
    assert junit_rel in consistency
    assert "opt-in env missing" in consistency


def test_finalize_required_suites_are_labels_not_paths(tmp_path, monkeypatch):
    """CI 回归：finalize 不得把 JUnit 相对路径当成附加必需套件标签。"""

    docs = tmp_path / "rc"
    staged = docs / "artifacts" / "ci-download"
    staged.mkdir(parents=True)
    for rel in finalize.JUNIT_SUITES:
        _junit(staged, rel, tests=2)
    for doc_name in (
        "00_RC_MASTER_ACCEPTANCE_REPORT.md", "01_BASELINE_AND_CHANGELOG.md",
        "02_RELEASE_GATE_HARDENING_REPORT.md", "03_ARTIFACT_SHA256_VALIDATION_REPORT.md",
        "04_OUTBOX_ATOMIC_FENCING_REPORT.md", "05_TEST_EVIDENCE_CONSISTENCY_REPORT.md",
        "06_CI_AND_SECURITY_REPORT.md", "07_DATABASE_COMPATIBILITY_REPORT.md",
        "08_REMAINING_RISKS.md", "09_RELEASE_DECISION.md",
    ):
        (docs / doc_name).write_text(
            "# doc\nOverall Status: PASS\nRelease Decision: PASS\nCommit: " + "a" * 40 + "\n",
            encoding="utf-8",
        )
    for key in finalize.JOB_ENV:
        monkeypatch.setenv(key, "success")
    monkeypatch.setenv("GITHUB_SHA", "a" * 40)
    monkeypatch.setenv("GITHUB_RUN_ID", "12345")
    monkeypatch.setattr(finalize.ve, "_git", lambda *a, **k: "a" * 40)
    output = docs / "release-evidence.json"
    rc = finalize.main([
        "--junit-dir", str(staged), "--docs-root", str(docs), "--repo", str(tmp_path),
        "--output", str(output), "--validation-output",
        str(docs / "artifacts" / "evidence-validation.md"), "--base-commit", "b" * 40,
    ])
    assert rc == 0
    manifest = json.loads(output.read_text(encoding="utf-8"))
    assert set(ve.DEFAULT_REQUIRED_SUITES) <= set(manifest["required_suites"])
    assert all("/" not in name and ".xml" not in name
               for name in manifest["required_suites"])


def test_finalize_release_sha_overrides_env_for_pr_head(tmp_path, monkeypatch):
    """pull_request 事件：GITHUB_SHA 是 merge ref，--release-sha 显式指定源提交。"""

    docs = tmp_path / "rc"
    staged = docs / "artifacts" / "ci-download"
    staged.mkdir(parents=True)
    for rel in finalize.JUNIT_SUITES:
        _junit(staged, rel, tests=2)
    pr_head = "c" * 40
    for doc_name in (
        "00_RC_MASTER_ACCEPTANCE_REPORT.md", "01_BASELINE_AND_CHANGELOG.md",
        "02_RELEASE_GATE_HARDENING_REPORT.md", "03_ARTIFACT_SHA256_VALIDATION_REPORT.md",
        "04_OUTBOX_ATOMIC_FENCING_REPORT.md", "05_TEST_EVIDENCE_CONSISTENCY_REPORT.md",
        "06_CI_AND_SECURITY_REPORT.md", "07_DATABASE_COMPATIBILITY_REPORT.md",
        "08_REMAINING_RISKS.md", "09_RELEASE_DECISION.md",
    ):
        (docs / doc_name).write_text(
            "# doc\nOverall Status: PASS\nRelease Decision: PASS\nCommit: " + pr_head + "\n",
            encoding="utf-8",
        )
    for key in finalize.JOB_ENV:
        monkeypatch.setenv(key, "success")
    monkeypatch.setenv("GITHUB_SHA", "a" * 40)  # 合成 merge ref（默认环境变量）
    monkeypatch.setenv("GITHUB_RUN_ID", "12345")
    monkeypatch.setattr(finalize.ve, "_git", lambda *a, **k: pr_head)
    output = docs / "release-evidence.json"
    rc = finalize.main([
        "--junit-dir", str(staged), "--docs-root", str(docs), "--repo", str(tmp_path),
        "--output", str(output), "--validation-output",
        str(docs / "artifacts" / "evidence-validation.md"), "--base-commit", "b" * 40,
        "--release-sha", pr_head,
    ])
    assert rc == 0
    manifest = json.loads(output.read_text(encoding="utf-8"))
    assert manifest["release_commit"] == pr_head
    assert manifest["git"]["release_commit_sha"] == pr_head
    assert manifest["git"]["ci_commit_sha"] == pr_head
    assert manifest["decision"] == "PASS"
