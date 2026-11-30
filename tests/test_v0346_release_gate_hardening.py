"""v0.34.6：发布决策原子性 + 云端证据真实性 + 故障注入防绕过测试。

所有云端调用都通过注入的 ``http_json`` 替身完成；替身只用于**确定性故障注入**
和构造最小可信 Run/Job/Artifact 响应，所有断言都落在最终**落盘文件**上。
"""

from __future__ import annotations

import concurrent.futures
import importlib
import json
from pathlib import Path

import pytest

from scripts import finalize_v0345_evidence as finalize

# 必须与 finalize 内部使用的**同一模块对象**一致（scripts 是 namespace package，
# 顶层模块与 scripts.* 是两个不同对象；finalize 会把 scripts/ 注入 sys.path）。
atomic_io = importlib.import_module("atomic_io")
gen = importlib.import_module("generate_release_evidence")
ge = importlib.import_module("github_evidence")
ve = importlib.import_module("validate_release_evidence")

SHA = "a" * 40
BASE = "b" * 40
RUN_ID = "12345"
REPOSITORY = "owner/bidcraft"
DOCS = (
    "00_RC_MASTER_ACCEPTANCE_REPORT.md", "01_BASELINE_AND_CHANGELOG.md",
    "02_RELEASE_GATE_HARDENING_REPORT.md", "03_ARTIFACT_SHA256_VALIDATION_REPORT.md",
    "04_OUTBOX_ATOMIC_FENCING_REPORT.md", "05_TEST_EVIDENCE_CONSISTENCY_REPORT.md",
    "06_CI_AND_SECURITY_REPORT.md", "07_DATABASE_COMPATIBILITY_REPORT.md",
    "08_REMAINING_RISKS.md", "09_RELEASE_DECISION.md",
)


def _setup(tmp_path: Path, monkeypatch, *, old_pass: bool = False):
    docs = tmp_path / "rc"
    staged = docs / "artifacts" / "ci-download"
    staged.mkdir(parents=True, exist_ok=True)
    for rel in finalize.JUNIT_SUITES:
        path = staged / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        cases = "".join(
            f'<testcase classname="suite" name="case-{i}"/>' for i in range(2))
        path.write_text(
            f'<testsuite name="pytest" tests="2" failures="0" errors="0" skipped="0">'
            f"{cases}</testsuite>",
            encoding="utf-8",
        )
    for name in DOCS:
        (docs / name).write_text(
            "# doc\nOverall Status: PASS\nRelease Decision: PASS\n"
            f"CI Evidence: VERIFIED\nCommit: {SHA}\n",
            encoding="utf-8",
        )
    for key in finalize.JOB_ENV:
        monkeypatch.setenv(key, "success")
    monkeypatch.setenv("GITHUB_SHA", SHA)
    monkeypatch.setenv("GITHUB_RUN_ID", RUN_ID)
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("GITHUB_REPOSITORY", REPOSITORY)
    monkeypatch.setenv("GITHUB_TOKEN", "test-token-not-logged")
    monkeypatch.setattr(finalize.ve, "_git", lambda *a, **k: SHA)
    if old_pass:
        (docs / "release-evidence.json").write_text(
            json.dumps({"decision": "PASS", "release_commit": SHA}), encoding="utf-8")
    output = docs / "release-evidence.json"
    validation = docs / "artifacts" / "evidence-validation.md"
    args = [
        "--junit-dir", str(staged), "--docs-root", str(docs), "--repo", str(tmp_path),
        "--output", str(output), "--validation-output", str(validation),
        "--base-commit", BASE, "--mode", "cloud",
    ]
    return docs, staged, output, validation, args


def _jobs(*, drop=(), conclusion="success", status="completed"):
    jobs = []
    for names in ge.JOB_NAMES.values():
        for name in names:
            if name in drop:
                continue
            jobs.append({
                "id": len(jobs) + 1, "name": name, "status": status,
                "conclusion": conclusion,
            })
    return jobs


def _artifacts(*, other_run=(), expired=(), drop=()):
    items = []
    for name in sorted(set(ge.JUNIT_ARTIFACT.values())):
        if name in drop:
            continue
        items.append({
            "id": 1000 + len(items), "name": name,
            "run_id": 999 if name in other_run else int(RUN_ID),
            "created_at": "2026-11-30T00:00:00Z",
            "expired": name in expired,
        })
    return items


def _fake_github(*, run_sha=SHA, run_attempt=1, jobs=None, artifacts=None,
                 error=None, hook=None):
    jobs = _jobs() if jobs is None else jobs
    artifacts = _artifacts() if artifacts is None else artifacts

    def get(url, headers, timeout):
        if hook is not None:
            hook()
        assert timeout > 0
        assert headers.get("Authorization") == "Bearer test-token-not-logged"
        if error is not None:
            raise ge.GitHubEvidenceError(error, f"injected {error}")
        if "/actions/runs/" in url and "/jobs?" in url:
            return jobs
        if "/actions/runs/" in url and "/artifacts?" in url:
            return artifacts
        if "/actions/workflows?" in url:
            return [{"id": 42, "name": "CI", "path": ".github/workflows/ci.yml"}]
        if url.endswith(f"/actions/runs/{RUN_ID}"):
            return {
                "repository": {"full_name": REPOSITORY}, "head_sha": run_sha,
                "run_attempt": run_attempt, "workflow_id": 42,
                "status": "in_progress", "conclusion": None,
            }
        raise AssertionError(f"unexpected GitHub API URL: {url}")

    return get


def _assert_no_pass(output: Path, docs: Path):
    manifest = json.loads(output.read_text(encoding="utf-8"))
    assert manifest["decision"] != "PASS"
    assert manifest["evidence_mode"] == "cloud"
    text = (docs / finalize.FINAL_DOC).read_text(encoding="utf-8")
    assert "- Release Decision: FAIL" in text
    assert "CI Evidence: UNVERIFIED" in text
    return manifest


def _run(tmp_path, monkeypatch, *, get=None, args_mutator=None, old_pass=False):
    docs, _staged, output, _validation, args = _setup(
        tmp_path, monkeypatch, old_pass=old_pass)
    if get is not None:
        monkeypatch.setattr(ge, "http_json", get)
    if args_mutator is not None:
        args = args_mutator(args)
    rc = finalize.main(args)
    return rc, docs, output, _validation


def test_cloud_happy_path_is_verified_and_idempotent(tmp_path, monkeypatch):
    get = _fake_github()
    rc, docs, output, _ = _run(tmp_path, monkeypatch, get=get)
    assert rc == 0
    first = json.loads(output.read_text(encoding="utf-8"))
    assert first["decision"] == "PASS"
    assert first["evidence_mode"] == "cloud"
    assert first["evidence_schema"] == "v1"
    assert len(first["evidence_id"]) == 64
    assert first["cloud_evidence"]["head_sha"] == SHA
    assert "- CI Evidence: VERIFIED" in (docs / finalize.FINAL_DOC).read_text(encoding="utf-8")

    rc2, _, output2, _ = _run(tmp_path, monkeypatch, get=_fake_github())
    assert rc2 == 0
    second = json.loads(output2.read_text(encoding="utf-8"))
    assert second["evidence_id"] == first["evidence_id"]
    assert second["decision"] == first["decision"]
    assert second["cloud_evidence"]["run_id"] == first["cloud_evidence"]["run_id"]
    assert "test-token-not-logged" not in output2.read_text(encoding="utf-8")


def test_pending_source_docs_are_generated_before_validation(tmp_path, monkeypatch):
    """仓库中 RC 文档初始为 PENDING；决策文档是本流程产物，不能误判为未完成证据。"""

    docs, _staged, output, _validation, args = _setup(tmp_path, monkeypatch)
    for name in DOCS:
        (docs / name).write_text(
            "# doc\nOverall Status: PENDING\nRelease Decision: PENDING\n", encoding="utf-8")
    monkeypatch.setattr(ge, "http_json", _fake_github())
    assert finalize.main(args) == 0
    manifest = json.loads(output.read_text(encoding="utf-8"))
    assert manifest["decision"] == "PASS"
    assert all(entry["status"] == "PASS" for entry in manifest["documents"].values())


def test_missing_required_job_fails_closed(tmp_path, monkeypatch):
    missing = "python (lint + static checks)"
    rc, docs, output, _ = _run(
        tmp_path, monkeypatch, get=_fake_github(jobs=_jobs(drop=(missing,))))
    assert rc != 0
    manifest = _assert_no_pass(output, docs)
    assert any("cloud required job missing" in e
               for e in manifest["finalization_errors"])


@pytest.mark.parametrize("conclusion", ["cancelled", "skipped", "failure", ""])
def test_non_success_required_job_fails_closed(tmp_path, monkeypatch, conclusion):
    rc, docs, output, _ = _run(
        tmp_path, monkeypatch,
        get=_fake_github(jobs=_jobs(conclusion=conclusion)))
    assert rc != 0
    _assert_no_pass(output, docs)


def test_incomplete_required_job_fails_closed(tmp_path, monkeypatch):
    rc, docs, output, _ = _run(
        tmp_path, monkeypatch,
        get=_fake_github(jobs=_jobs(status="in_progress", conclusion="")))
    assert rc != 0
    _assert_no_pass(output, docs)


def test_run_sha_mismatch_fails_closed(tmp_path, monkeypatch):
    rc, docs, output, _ = _run(
        tmp_path, monkeypatch, get=_fake_github(run_sha=BASE))
    assert rc != 0
    _assert_no_pass(output, docs)


def test_run_attempt_mismatch_fails_closed(tmp_path, monkeypatch):
    rc, docs, output, _ = _run(
        tmp_path, monkeypatch, get=_fake_github(run_attempt=2))
    assert rc != 0
    _assert_no_pass(output, docs)


def test_artifact_from_another_run_fails_closed(tmp_path, monkeypatch):
    rc, docs, output, _ = _run(
        tmp_path, monkeypatch,
        get=_fake_github(artifacts=_artifacts(other_run=("pytest-junit",))))
    assert rc != 0
    _assert_no_pass(output, docs)


def test_expired_artifact_fails_closed(tmp_path, monkeypatch):
    rc, docs, output, _ = _run(
        tmp_path, monkeypatch,
        get=_fake_github(artifacts=_artifacts(expired=("postgres-junit",))))
    assert rc != 0
    _assert_no_pass(output, docs)


def test_artifact_content_tampered_fails_closed(tmp_path, monkeypatch):
    real = gen._sha256_and_size

    def tampered(path):
        _checksum, size = real(path)
        return "0" * 64, size

    monkeypatch.setattr(gen, "_sha256_and_size", tampered)
    rc, docs, output, _ = _run(tmp_path, monkeypatch, get=_fake_github())
    assert rc != 0
    _assert_no_pass(output, docs)


def test_missing_junit_fails_closed(tmp_path, monkeypatch):
    docs, staged, output, _validation, args = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(ge, "http_json", _fake_github())
    (staged / "pytest-junit" / "pytest-results.xml").unlink()
    assert finalize.main(args) != 0
    _assert_no_pass(output, docs)


def test_damaged_junit_fails_closed(tmp_path, monkeypatch):
    docs, staged, output, _validation, args = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(ge, "http_json", _fake_github())
    (staged / "pytest-junit" / "pytest-results.xml").write_text(
        "<testsuite tests='3'><testcase name='x'/></testsuite>", encoding="utf-8")
    assert finalize.main(args) != 0
    _assert_no_pass(output, docs)


def test_junit_count_inconsistency_fails_closed(tmp_path, monkeypatch):
    docs, staged, output, _validation, args = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(ge, "http_json", _fake_github())
    (staged / "pytest-junit" / "pytest-results.xml").write_text(
        '<testsuite name="pytest" tests="99" failures="0" errors="0" skipped="0">'
        '<testcase classname="suite" name="case-0"/></testsuite>', encoding="utf-8")
    assert finalize.main(args) != 0
    _assert_no_pass(output, docs)


def test_second_phase_failure_fails_closed(tmp_path, monkeypatch):
    real = finalize.ve.validate
    calls = {"n": 0}

    def validate_twice(manifest, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            return ["injected phase-2 failure"], [], "FAIL"
        return real(manifest, **kwargs)

    monkeypatch.setattr(finalize.ve, "validate", validate_twice)
    rc, docs, output, _ = _run(tmp_path, monkeypatch, get=_fake_github())
    assert rc != 0
    assert calls["n"] == 2
    manifest = _assert_no_pass(output, docs)
    assert any("injected phase-2 failure" in e
               for e in manifest["finalization_errors"])


def test_atomic_commit_write_failure_fails_closed(tmp_path, monkeypatch):
    real_replace = atomic_io.os.replace
    state = {"n": 0}

    def fail_replace(src, dst):
        state["n"] += 1
        if state["n"] == 1:
            raise OSError("injected disk write failure")
        return real_replace(src, dst)

    monkeypatch.setattr(atomic_io.os, "replace", fail_replace)
    rc, docs, output, _ = _run(tmp_path, monkeypatch, get=_fake_github())
    assert rc != 0
    _assert_no_pass(output, docs)


def test_termination_during_commit_leaves_no_pass(tmp_path, monkeypatch):
    """提交阶段被中断（KeyboardInterrupt/SystemExit）也必须清除旧 PASS。"""

    def interrupted_commit(staged, *, manifest_target, manifest_first):
        raise KeyboardInterrupt("simulated process termination during commit")

    monkeypatch.setattr(finalize, "_commit_all", interrupted_commit)
    rc, docs, output, _ = _run(tmp_path, monkeypatch, get=_fake_github(), old_pass=True)
    assert rc != 0
    _assert_no_pass(output, docs)


def test_fsync_failure_fails_closed(tmp_path, monkeypatch):
    def fail_fsync(fd):
        raise OSError("injected fsync failure")

    monkeypatch.setattr(atomic_io.os, "fsync", fail_fsync)
    rc, _docs, output, _ = _run(tmp_path, monkeypatch, get=_fake_github())
    assert rc != 0
    assert output.exists() is False or json.loads(
        output.read_text(encoding="utf-8"))["decision"] != "PASS"


def test_old_pass_is_overwritten_by_new_failure(tmp_path, monkeypatch):
    rc, docs, output, _ = _run(
        tmp_path, monkeypatch,
        get=_fake_github(jobs=_jobs(drop=("python (lint + static checks)",))),
        old_pass=True,
    )
    assert rc != 0
    _assert_no_pass(output, docs)


def test_concurrent_finalize_is_serialized(tmp_path, monkeypatch):
    docs, _staged, output, _validation, args = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(ge, "http_json", _fake_github())
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: finalize.main(args), range(2)))
    assert results == [0, 0]
    manifest = json.loads(output.read_text(encoding="utf-8"))
    assert manifest["decision"] == "PASS"
    assert len(manifest["evidence_id"]) == 64
    assert not list(docs.glob(".finalize-staging-*")) or all(
        p.is_dir() for p in docs.glob(".finalize-staging-*"))


@pytest.mark.parametrize("kind", ["timeout", "auth", "not_found", "server", "rate_limited"])
def test_github_api_errors_never_produce_pass(tmp_path, monkeypatch, kind):
    rc, docs, output, _ = _run(
        tmp_path, monkeypatch, get=_fake_github(error=kind), old_pass=True)
    assert rc != 0
    _assert_no_pass(output, docs)


def test_local_mode_never_claims_cloud_verified(tmp_path, monkeypatch):
    docs, _staged, output, _validation, args = _setup(tmp_path, monkeypatch)
    args[args.index("--mode") + 1] = "local"
    monkeypatch.setattr(ge, "http_json", _fake_github(error="server"))
    assert finalize.main(args) == 0
    text = (docs / finalize.FINAL_DOC).read_text(encoding="utf-8")
    assert "CI Evidence: LOCAL (local precheck, not cloud verified)" in text
    assert "CI Evidence: VERIFIED" not in text
    manifest = json.loads(output.read_text(encoding="utf-8"))
    assert manifest["evidence_mode"] == "local"
    assert "cloud_evidence" not in manifest


def test_validator_rejects_manifest_claiming_ci_without_cloud():
    manifest = {
        "version": ve.VERSION, "base_version": ve.BASE_VERSION,
        "base_commit": BASE, "release_commit": SHA, "tag": ve.TAG,
        "git": {"tag_sha": SHA, "release_commit_sha": SHA, "ci_commit_sha": SHA},
        "ci_run_id": RUN_ID, "ci_overall_status": "PASS",
        "ci_jobs": {name: {"status": "success"} for name in ve.DEFAULT_REQUIRED_JOBS},
        "required_jobs": list(ve.DEFAULT_REQUIRED_JOBS),
        "required_suites": [],
        "test_results": {}, "postgres_matrix": {}, "artifacts": [], "documents": {},
        "generated_at": "2026-11-30T00:00:00Z", "decision": "PASS",
        "cloud_evidence": {
            "schema": "1", "repository": REPOSITORY, "run_id": RUN_ID,
            "run_attempt": 1, "workflow_id": 42,
            "workflow_path": ".github/workflows/ci.yml", "head_sha": SHA,
        },
    }
    cloud = ge.CloudEvidence(
        schema="1", repository=REPOSITORY, api_url="https://api.github.com",
        run_id=RUN_ID, run_attempt=1, workflow_id=42, workflow_name="CI",
        workflow_path=".github/workflows/ci.yml", head_sha=SHA, status="in_progress",
        conclusion="", jobs={}, artifacts={}, verified_at="",
    )
    errors, _incomplete, derived = ve.validate(manifest, cloud_remote=cloud)
    assert derived == "FAIL"
    assert any("cloud required job missing" in e for e in errors)
    _errors2, incomplete2, derived2 = ve.validate(manifest, cloud_remote=None)
    assert derived2 == "FAIL"
    assert any("not independently re-verified" in i for i in incomplete2)
    # 缺少独立云端复核时绝不能得到 PASS 结论。
    assert derived2 in ("FAIL", "INCOMPLETE")


def test_collect_cloud_evidence_accepts_real_github_object_responses(monkeypatch):
    """GitHub API 实际返回 {total_count, workflows/jobs/artifacts}，不是裸列表。"""

    jobs = _jobs()
    # 真实 API 的 artifact 没有顶层 run_id，Run ID 位于 workflow_run.id。
    artifacts = []
    for item in _artifacts():
        entry = dict(item)
        entry["workflow_run"] = {"id": entry.pop("run_id"), "head_sha": SHA}
        artifacts.append(entry)

    def get(url, headers, timeout):
        if "/actions/workflows?" in url:
            return {"total_count": 1, "workflows": [
                {"id": 42, "name": "CI", "path": ".github/workflows/ci.yml"}]}
        if "/jobs?" in url:
            return {"total_count": len(jobs), "jobs": jobs}
        if "/artifacts?" in url:
            return {"total_count": len(artifacts), "artifacts": artifacts}
        return {
            "repository": {"full_name": REPOSITORY}, "head_sha": SHA,
            "run_attempt": 1, "workflow_id": 42, "status": "in_progress",
            "conclusion": None,
        }

    monkeypatch.setattr(ge, "http_json", get)
    cloud = ge.collect_cloud_evidence(
        repository=REPOSITORY, run_id=RUN_ID, token="test-token-not-logged")
    assert cloud.head_sha == SHA
    assert len(cloud.jobs) == len({j["name"] for j in jobs})
    assert len(cloud.artifacts) == len(artifacts)
    assert all(j.status == "completed" for j in cloud.jobs.values())
    assert all(a.run_id == int(RUN_ID) for a in cloud.artifacts.values())


def test_early_api_failure_still_writes_diagnosable_fail_manifest(tmp_path, monkeypatch):
    rc, docs, output, _ = _run(tmp_path, monkeypatch, get=_fake_github(error="auth"))
    assert rc == 1
    manifest = _assert_no_pass(output, docs)
    # 诊断报告生成器直接读取 manifest['git']，失败路径也必须保留完整骨架。
    assert isinstance(manifest.get("git"), dict)
    assert manifest.get("tag") == ve.TAG
    assert manifest.get("required_jobs") == list(ve.DEFAULT_REQUIRED_JOBS)
    assert any("finalization aborted" in e for e in manifest["finalization_errors"])


def test_authoritative_pointer_and_versioned_evidence_after_cloud_pass(tmp_path, monkeypatch):
    docs, _staged, output, _validation, args = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(ge, "http_json", _fake_github())
    assert finalize.main(args) == 0
    manifest = json.loads(output.read_text(encoding="utf-8"))
    pointer = json.loads((docs / finalize.POINTER_FILE).read_text(encoding="utf-8"))
    assert pointer["status"] == "PASS"
    assert pointer["decision"] == "PASS"
    assert pointer["evidence_id"] == manifest["evidence_id"]
    assert pointer["release_commit"] == SHA
    assert pointer["evidence_mode"] == "cloud"
    versioned = docs / finalize.VERSIONED_DIR / manifest["evidence_id"]
    assert (versioned / output.name).is_file()
    assert (versioned / finalize.FINAL_DOC).is_file()
    assert (versioned / _validation.name).is_file()
    assert json.loads((versioned / output.name).read_text(encoding="utf-8"))["decision"] == "PASS"


def test_stale_pass_pointer_is_invalidated_by_failed_run(tmp_path, monkeypatch):
    docs, _staged, output, _validation, args = _setup(tmp_path, monkeypatch, old_pass=True)
    pointer_path = docs / finalize.POINTER_FILE
    pointer_path.write_text(json.dumps({
        "schema": finalize.EVIDENCE_SCHEMA_VERSION, "status": "PASS",
        "decision": "PASS", "evidence_id": "deadbeef", "evidence_mode": "cloud",
        "release_commit": "f" * 40, "versioned_dir": "decisions/deadbeef",
    }), encoding="utf-8")
    monkeypatch.setattr(ge, "http_json", _fake_github(
        jobs=_jobs(drop=["python (lint + static checks)"])))
    assert finalize.main(args) != 0
    pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
    assert pointer["status"] != "PASS"
    assert json.loads(output.read_text(encoding="utf-8"))["decision"] != "PASS"


def test_interrupted_commit_recovery_forces_fail_closed(tmp_path, monkeypatch):
    docs, _staged, output, _validation, args = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(ge, "http_json", _fake_github())
    pointer_path = docs / finalize.POINTER_FILE
    pointer_path.write_text(json.dumps({
        "schema": finalize.EVIDENCE_SCHEMA_VERSION, "status": "COMMITTING",
        "decision": "PASS", "evidence_id": "cafebabe", "evidence_mode": "cloud",
        "release_commit": SHA, "versioned_dir": "decisions/cafebabe",
    }), encoding="utf-8")
    assert finalize.main(args) != 0
    pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
    assert pointer["status"] != "PASS"
    assert any("recovery finalize required" in item
               for item in json.loads(output.read_text(encoding="utf-8")).get(
                   "finalization_errors", []))


def test_local_pass_never_allows_production_release(tmp_path, monkeypatch):
    docs, _staged, output, _validation, args = _setup(tmp_path, monkeypatch)
    args = list(args)
    args[args.index("--mode") + 1] = "local"
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert finalize.main(args) == 0
    manifest = json.loads(output.read_text(encoding="utf-8"))
    assert manifest["decision"] == "PASS"
    assert manifest["evidence_mode"] == "local"
    assert manifest["production_release_allowed"] is False
    text = (docs / finalize.FINAL_DOC).read_text(encoding="utf-8")
    assert "VERIFIED" not in text
    assert "LOCAL" in text
    errors, _incomplete, derived = ve.validate(
        manifest, repo=tmp_path, docs_root=docs, artifacts_root=docs, junit_root=docs)
    # 历史兼容：本地预检 PASS 仍是本地 PASS，但不得作为生产发布证据。
    assert derived == "PASS"
    assert not any("production_release_allowed" in item for item in errors)
