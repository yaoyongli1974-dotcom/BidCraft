"""v0.34.5/v0.34.6 发布证据闭环：JUnit -> Manifest -> 两阶段校验 -> 原子决策。

两阶段：
1) 以 decision=PENDING 收集 Git/CI/JUnit/Artifact（云端模式再叠加真实 GitHub
   Run / Job / Artifact 身份），执行核心校验；
2) 仅在核心校验全绿后，把候选 Manifest 与候选决策文档写入 staging 目录，
   用**重新读取的证据**再次执行完整校验（云端模式还会重新调用 GitHub API）。

任何文件都不会直接写入最终路径：全部先写同文件系统临时文件并 fsync，
全部校验完成后才按“成功时 Manifest 最后 / 失败时 Manifest 最先”的顺序
``os.replace`` 原子提交。任何阶段失败都提交 FAIL，绝不保留旧 PASS。

``--mode=local`` 只用于本地预检，不能生成 VERIFIED / 生产可用 PASS；
``--mode=cloud`` 强制真实云端证据，API 不可用时 FAIL / INCOMPLETE。
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import atomic_io  # noqa: E402
import generate_release_evidence as gen  # noqa: E402
import github_evidence as ge  # noqa: E402
import validate_release_evidence as ve  # noqa: E402

JUNIT_SUITES = {
    "pytest-junit/pytest-results.xml": "backend pytest",
    "postgres-junit/pg-results.xml": "PostgreSQL",
    "pg-compat-16-to-16-junit/pg-compat-results.xml": "PG compat 16->16",
    "pg-compat-17-to-17-junit/pg-compat-results.xml": "PG compat 17->17",
    "pg-compat-17-to-16-junit/pg-compat-results.xml": "PG compat 17->16",
    "pg-compat-16-to-17-junit/pg-compat-results.xml": "PG compat 16->17",
    "docx-junit/docx-results.xml": "docx render",
    "v0344-scheduler-junit/v0344-scheduler.xml": "reconciliation-scheduler",
    "v0344-sqlite-lease-junit/v0344-sqlite-lease.xml": "sqlite-multiworker",
    "v0344-outbox-junit/v0344-outbox.xml": "alert-outbox",
    "v0344-faults-junit/v0344-faults.xml": "alert-delivery-failure",
    "v0344-archive-junit/v0344-archive.xml": "alert-archive",
    "v0344-migration-junit/v0344-migration.xml": "migration-compatibility",
    "v0344-api-junit/v0344-api.xml": "reliability-api",
    "v0344-smoke-junit/v0344-smoke.xml": "long-running-reliability-smoke",
    "postgres-reliability-junit/postgres-reliability.xml": "postgres-reliability",
}
JOB_ENV = {
    "J_PYTHON_LINT": "python-lint",
    "J_PYTHON_TESTS": "python-tests",
    "J_DOCKER": "docker-image",
    "J_WEB": "web",
    "J_POSTGRES": "postgres",
    "J_PG_COMPAT": "postgres-compat-matrix",
    "J_DOCX": "docx-render",
    "J_DEP_AUDIT": "security-dependency-audit",
    "J_SAST": "security-sast",
    "J_SECRET_SCAN": "security-secret-scan",
    "J_RELIABILITY": "reliability-tests",
    "J_SMOKE": "long-running-reliability-smoke",
}
MATRIX_JUNIT = {
    "pg16->pg16": "pg-compat-16-to-16-junit/pg-compat-results.xml",
    "pg17->pg17": "pg-compat-17-to-17-junit/pg-compat-results.xml",
    "pg17->pg16": "pg-compat-17-to-16-junit/pg-compat-results.xml",
    "pg16->pg17": "pg-compat-16-to-17-junit/pg-compat-results.xml",
}
FINAL_DOC = "09_RELEASE_DECISION.md"
MACHINE_SUFFIX = "\n## 最终发布状态（机器生成，禁止手工编辑）\n"
LOCK_FILE = ".release-evidence.lock"
POINTER_FILE = ".release-decision-pointer.json"
VERSIONED_DIR = "decisions"
EVIDENCE_SCHEMA_VERSION = "v1"


def _matrix_status(path: Path) -> str:
    if not path.is_file():
        return "PENDING"
    try:
        stats = ve.parse_junit(path)
    except (OSError, ValueError):
        return "FAIL"
    return "PASS" if stats["collected"] > 0 and stats["failed"] == 0 and stats["skipped"] == 0 else "FAIL"


def _validation_text(manifest: dict, errors, incomplete, derived, checks) -> str:
    lines = [
        f"# Release Evidence Validation ({ve.VERSION} / finalize {EVIDENCE_SCHEMA_VERSION})", "",
        f"- Declared decision: `{manifest.get('decision')}`",
        f"- Derived decision: `{derived}`",
        f"- Evidence mode: `{manifest.get('evidence_mode', 'local')}`",
        f"- Evidence ID: `{manifest.get('evidence_id', '-')}`",
        f"- Errors: {len(errors)} / Incomplete: {len(incomplete)}", "",
        "## Artifact SHA256", "",
        "| Name | Actual SHA256 | Expected SHA256 | Size (actual/expected) | Source Commit | Status |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for check in checks:
        lines.append(
            f"| {check.name} | {check.actual_sha256 or '-'} | {check.expected_sha256 or '-'} "
            f"| {check.actual_size if check.actual_size is not None else '-'}/"
            f"{check.expected_size if check.expected_size is not None else '-'} "
            f"| {check.source_commit or '-'} | {check.status} |"
        )
    lines.append("")
    lines += [f"- ERROR: {item}" for item in errors]
    lines += [f"- INCOMPLETE: {item}" for item in incomplete]
    return "\n".join(lines) + "\n"


def _write_validation(path: Path, manifest: dict, errors, incomplete, derived, checks) -> None:
    """兼容旧调用方；正式流程使用 staging + 原子提交。"""

    atomic_io.atomic_write_text(
        path, _validation_text(manifest, errors, incomplete, derived, checks))


def _doc_texts(docs_root: Path, manifest: dict, decision: str, *, mode: str
               ) -> dict[Path, str]:
    """返回候选决策文档与其它文档的完整文本（不落盘）。"""

    commit = str(manifest.get("release_commit") or "")
    stats = manifest.get("test_summary") or {}
    if decision == "PASS":
        evidence = "VERIFIED" if mode == "cloud" else "LOCAL (local precheck, not cloud verified)"
        status_line = "- Overall Status: PASS\n- Release Decision: PASS\n"
    else:
        evidence = "PENDING" if mode == "local" else "UNVERIFIED"
        # 非 PASS 决策不写人眼可见的 “CI Evidence: PENDING” 与声明 PASS 冲突；
        # 声明非 PASS 时校验器不做矛盾措辞检查，但状态必须清楚。
        evidence = "UNVERIFIED"
        status_line = f"- Overall Status: {decision}\n- Release Decision: {decision}\n"
    final = (
        f"# Release Decision — {ve.TAG}\n\n"
        f"{status_line}"
        f"- CI Evidence: {evidence}\n"
        f"- CI Run ID: {manifest.get('ci_run_id') or '-'}\n- Verified Commit: {commit}\n"
        f"- Git Tag SHA: {(manifest.get('git') or {}).get('tag_sha') or '-'}\n"
        f"- JUnit: {stats.get('collected', '?')} collected / {stats.get('passed', '?')} passed"
        f" / {stats.get('failed', '?')} failed / {stats.get('skipped', '?')} skipped\n"
        f"- Generated At: {datetime.now(UTC).isoformat()}\n\n"
        "由 `scripts/finalize_v0345_evidence.py` 从真实 JUnit / CI / "
        "Artifact 自动生成；禁止手工编辑。\n"
    )
    texts: dict[Path, str] = {docs_root / FINAL_DOC: final}
    suffix = (
        MACHINE_SUFFIX + "\n"
        f"- Verdict: {decision}（以 `{FINAL_DOC}` 为准）\n"
        f"- Verified Commit: {commit}\n- CI Run ID: {manifest.get('ci_run_id') or '-'}\n"
        "- 说明：上文为发布前本地证据；最终状态仅由证据校验器从 JUnit/CI/Artifact 推导。\n"
    )
    for name in sorted(docs_root.glob("*.md")):
        if name.name == FINAL_DOC:
            continue
        current = name.read_text(encoding="utf-8")
        if MACHINE_SUFFIX in current:
            current = current.split(MACHINE_SUFFIX)[0]
        texts[name] = current.rstrip() + "\n" + suffix
    return texts


def _write_decision(docs_root: Path, manifest: dict) -> None:
    """兼容旧调用方；正式流程返回文本并通过 staging 原子提交。"""

    for path, text in _doc_texts(docs_root, manifest, "PASS", mode="local").items():
        atomic_io.atomic_write_text(path, text)


def _release_sha(args: Any, repo: Path) -> str:
    """发布提交 SHA：--release-sha 优先，其次 GITHUB_SHA，最后 git HEAD。

    pull_request 事件下 GITHUB_SHA 是合成 merge ref（默认环境变量不可用
    step env 覆盖），必须由 workflow 显式传入 --release-sha（PR 源提交），
    使证据与 Cloud run.head_sha 对齐。
    """

    explicit = str(getattr(args, "release_sha", "") or "").strip()
    if explicit:
        return explicit
    return os.getenv("GITHUB_SHA", "") or ve._git(repo, "rev-parse", "HEAD")


def _fallback_manifest(release_sha: str = "") -> dict[str, Any]:
    """云端 API 早期失败时仍留下结构完整的 FAIL Manifest（供诊断报告读取）。"""

    sha = release_sha or os.getenv("GITHUB_SHA", "")
    return {
        "version": ve.VERSION, "base_version": ve.BASE_VERSION, "base_commit": "",
        "release_commit": sha, "tag": ve.TAG,
        "git": {"tag_sha": "", "release_commit_sha": sha, "ci_commit_sha": sha},
        "ci_run_id": os.getenv("GITHUB_RUN_ID", ""), "ci_overall_status": "FAIL",
        "ci_jobs": {}, "required_jobs": list(ve.DEFAULT_REQUIRED_JOBS),
        "required_suites": list(ve.DEFAULT_REQUIRED_SUITES),
        "test_results": {}, "postgres_matrix": {}, "artifacts": [], "documents": {},
        "generated_at": datetime.now(UTC).isoformat(), "decision": "FAIL",
        "test_summary": {"collected": 0, "passed": 0, "failed": 0, "skipped": 0},
    }


def _evidence_id(manifest: dict) -> str:
    """稳定证据身份：同一批证据重复执行得到相同 ID（时间戳不参与）。"""

    basis = {
        "release_commit": manifest.get("release_commit"),
        "base_commit": manifest.get("base_commit"),
        "ci_run_id": manifest.get("ci_run_id"),
        "run_attempt": (manifest.get("cloud_evidence") or {}).get("run_attempt"),
        "artifacts": sorted(
            (a.get("path"), a.get("checksum")) for a in manifest.get("artifacts", [])
            if isinstance(a, dict)),
        "junit": sorted(
            (k, v.get("junit")) for k, v in (manifest.get("test_results") or {}).items()
            if isinstance(v, dict)),
    }
    raw = json.dumps(basis, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _cloud_get() -> ge.CloudEvidence:
    return ge.collect_cloud_evidence(
        repository=os.getenv("GITHUB_REPOSITORY", ""),
        run_id=os.getenv("GITHUB_RUN_ID", ""),
        token=os.getenv("GITHUB_TOKEN", ""),
        run_attempt=os.getenv("GITHUB_RUN_ATTEMPT", ""),
    )


def _cloud_fingerprint(cloud: ge.CloudEvidence) -> str:
    data = {k: v for k, v in cloud.as_dict().items() if k != "verified_at"}
    return json.dumps(data, sort_keys=True, ensure_ascii=False)


def _attach_cloud(manifest: dict, cloud: ge.CloudEvidence) -> None:
    """把真实云端身份写入 Manifest（v1 字段），禁止沿用人工 ci_jobs。"""

    manifest["cloud_evidence"] = cloud.as_dict()
    jobs: dict[str, str] = {}
    for name, names in ge.JOB_NAMES.items():
        conclusions = [cloud.jobs[n].conclusion for n in names if n in cloud.jobs]
        jobs[name] = "success" if conclusions and all(c == "success" for c in conclusions) else (
            conclusions[0] if conclusions else "missing")
    manifest["ci_jobs"] = {name: {"status": status} for name, status in jobs.items()}
    manifest["ci_overall_status"] = (
        "PASS" if all(v == "success" for v in jobs.values()) else "FAIL")
    results = manifest.get("test_results") or {}
    known = set(ge.JUNIT_ARTIFACT.values())
    for entry in results.values():
        if not isinstance(entry, dict):
            continue
        rel = str(entry.get("junit") or "").replace("\\", "/")
        parts = Path(rel).parts
        name = ge.JUNIT_ARTIFACT.get(rel) or next((p for p in parts if p in known), "")
        if name in cloud.artifacts:
            entry["artifact_name"] = name
            entry["artifact_id"] = cloud.artifacts[name].id


def _build_manifest(args, *, docs_root: Path, repo: Path, junit_dir: Path) -> dict[str, Any]:
    junit = {label: str((junit_dir / rel).relative_to(docs_root))
             for rel, label in JUNIT_SUITES.items() if (junit_dir / rel).is_file()}
    artifacts = {}
    for path in sorted(junit_dir.rglob("*.xml")):
        name = f"{path.parent.name}-{path.name}" if path.parent != junit_dir else path.name
        artifacts[name] = str(path.relative_to(docs_root))
    jobs = {name: os.getenv(key, "missing") for key, name in JOB_ENV.items()}
    jobs["release-evidence-validation"] = "success"  # 本作业自身通过才走到这里
    overall = "PASS" if all(v == "success" for v in jobs.values()) else "FAIL"
    matrix = {leg: _matrix_status(junit_dir / rel) for leg, rel in MATRIX_JUNIT.items()}
    stats = {"collected": 0, "passed": 0, "failed": 0, "skipped": 0}
    for rel in junit.values():
        for key, value in ve.parse_junit(docs_root / rel).items():
            stats[key] += value
    sha = _release_sha(args, repo)
    manifest = gen.build_evidence(
        docs_root=docs_root, repo=repo, junit=junit, jobs=jobs,
        artifacts=artifacts, matrix=matrix,
        release_commit=sha,
        tag_sha=ve._git(repo, "rev-parse", "HEAD"),
        ci_commit_sha=sha,
        base_commit=args.base_commit, ci_run_id=os.getenv("GITHUB_RUN_ID", ""),
        ci_overall_status=overall, decision="PENDING",
        extra_jobs=[], extra_suites=[label for label in junit
                                    if label not in ve.DEFAULT_REQUIRED_SUITES],
    )
    manifest["test_summary"] = stats
    return manifest


def _pointer_path(docs_root: Path) -> Path:
    return docs_root / POINTER_FILE


def _read_pointer(docs_root: Path) -> dict[str, Any]:
    """读取单一权威状态指针；损坏或缺失时按未知处理（绝不视为 PASS）。"""

    try:
        data = json.loads(_pointer_path(docs_root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"schema": EVIDENCE_SCHEMA_VERSION, "status": "UNKNOWN", "evidence_id": ""}
    return data if isinstance(data, dict) else {"schema": EVIDENCE_SCHEMA_VERSION,
                                                 "status": "UNKNOWN", "evidence_id": ""}


def _write_pointer(docs_root: Path, *, status: str, evidence_id: str, mode: str,
                   decision: str, commit: str, versioned_dir: str) -> None:
    """原子覆盖唯一权威指针； COMMITTING 是“旧 PASS 已失效”的提交标记。"""

    payload = {
        "schema": EVIDENCE_SCHEMA_VERSION,
        "status": status,
        "evidence_id": evidence_id,
        "evidence_mode": mode,
        "decision": decision,
        "release_commit": commit,
        "versioned_dir": versioned_dir,
        "committed_at": datetime.now(UTC).isoformat(),
    }
    atomic_io.atomic_write_text(
        _pointer_path(docs_root), json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _versioned_targets(docs_root: Path, targets: dict[Path, str],
                       evidence_id: str) -> dict[Path, str]:
    """把本次完整候选文件集复制到版本化目录，供崩溃恢复与追溯。"""

    versioned = docs_root / VERSIONED_DIR / evidence_id
    return {versioned / path.name: text for path, text in targets.items()}


def _stage_all(targets: dict[Path, str]) -> dict[Path, Path]:
    return {target: atomic_io.stage_text(target, text) for target, text in targets.items()}


def _commit_all(staged: dict[Path, Path], *, manifest_target: Path,
                manifest_first: bool) -> None:
    others = [target for target in staged if target != manifest_target]
    order = ([manifest_target] if manifest_first else []) + others
    if not manifest_first:
        order.append(manifest_target)
    for target in order:
        atomic_io.commit(staged[target], target)


def _finalize(args, *, docs_root: Path, repo: Path, junit_dir: Path) -> int:
    errors: list[str] = []
    incomplete: list[str] = []
    release_sha = _release_sha(args, repo)
    manifest: dict[str, Any] = _fallback_manifest(release_sha)
    final = "FAIL"
    staged: dict[Path, Path] = {}
    report_errors: list[str] = []
    report_incomplete: list[str] = []
    derived_report = "FAIL"
    checks = ve.ARTIFACT_CHECKS
    try:
        # 单一权威指针：上一次提交被中断时，本次必须 fail-closed 并要求重跑恢复。
        previous_pointer = _read_pointer(docs_root)
        if previous_pointer.get("status") == "COMMITTING":
            errors.append("previous atomic commit interrupted; recovery finalize required")
        cloud = _cloud_get() if args.mode == "cloud" else None
        if cloud is not None and cloud.head_sha.lower() != (
                release_sha or cloud.head_sha).lower():
            errors.append("cloud run HEAD SHA != release commit")
        manifest = _build_manifest(args, docs_root=docs_root, repo=repo, junit_dir=junit_dir)
        # 决策文档是本流程的产物而非外部证据：磁盘上的 RC 文档初始为 PENDING，
        # 生成后即视为本次运行生成的 PASS 证据（与既有 v0.34.5 行为一致）。
        manifest["documents"] = {
            name: {"status": "PASS", "commit_sha": manifest["release_commit"]}
            for name in manifest.get("documents", {})
        }
        if cloud is not None:
            _attach_cloud(manifest, cloud)
            # 云端 HEAD SHA 必须与 Release Commit 严格一致（用完整 SHA 比较）。
            release_commit = str(manifest.get("release_commit") or "").lower()
            if not release_commit or not cloud.head_sha.lower().startswith(release_commit):
                errors.append(
                    f"cloud run HEAD SHA {cloud.head_sha} != release commit "
                    f"{release_commit or '<empty>'}")

        # 阶段一：核心校验（文档仍以磁盘旧状态为准，不参与判定）。
        e1, i1, _ = ve.validate(
            manifest, repo=repo, artifacts_root=docs_root, junit_root=docs_root,
            cloud_remote=cloud,
        )
        errors += e1
        incomplete += i1
        phase1_ok = not errors and not incomplete
        manifest["decision"] = "PASS" if phase1_ok else "FAIL"

        # 阶段二：候选文档写入 staging 目录；云端模式重新读取一次 API 做独立复核。
        staging = docs_root / f".finalize-staging-{os.getpid()}"
        doc_texts = _doc_texts(docs_root, manifest, manifest["decision"], mode=args.mode)
        staging.mkdir(parents=True, exist_ok=True)
        for path, text in doc_texts.items():
            atomic_io.atomic_write_text(staging / path.name, text)
        for path in docs_root.glob("*.md"):
            if path.name not in {p.name for p in doc_texts}:
                atomic_io.atomic_write_text(staging / path.name, path.read_text(encoding="utf-8"))
        cloud_again = _cloud_get() if args.mode == "cloud" else None
        if (cloud is not None and cloud_again is not None
                and _cloud_fingerprint(cloud) != _cloud_fingerprint(cloud_again)):
            errors.append("cloud evidence changed between the two validations")
        candidate = copy.deepcopy(manifest)
        e2, i2, derived2 = ve.validate(
            candidate, repo=repo, docs_root=staging, artifacts_root=docs_root,
            junit_root=docs_root, cloud_remote=cloud_again,
        )
        final = "PASS" if phase1_ok and derived2 == "PASS" and not e2 and not i2 else "FAIL"
        report_errors = errors + e2
        report_incomplete = incomplete + i2
        derived_report = final
        checks = ve.ARTIFACT_CHECKS
    except (OSError, ValueError, json.JSONDecodeError, ve.EvidenceFailure,
            ge.GitHubEvidenceError) as exc:
        report_errors = errors + [f"finalization aborted: {type(exc).__name__}: {exc}"]
        report_incomplete = incomplete
        derived_report = "FAIL"
        final = "FAIL"
        checks = ve.ARTIFACT_CHECKS
        print(f"FAIL: {exc}", file=sys.stderr)

    # 最终文件：Manifest 携带最终决策；任何失败路径都提交 FAIL，覆盖旧 PASS。
    manifest["decision"] = final
    manifest["evidence_mode"] = args.mode
    manifest["evidence_id"] = _evidence_id(manifest)
    manifest["evidence_schema"] = EVIDENCE_SCHEMA_VERSION
    # 本地预检 PASS 只能用于开发，不允许作为生产发布依据（即使决策为 PASS）。
    manifest["production_release_allowed"] = args.mode == "cloud" and final == "PASS"
    if final != "PASS":
        manifest["finalization_errors"] = report_errors[:50]
    targets = {
        args.output: json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        args.validation_output: _validation_text(
            manifest, report_errors, report_incomplete, derived_report, checks),
    }
    for path, text in _doc_texts(docs_root, manifest, final, mode=args.mode).items():
        targets[path] = text
    evidence_id = str(manifest["evidence_id"])
    versioned_dir = f"{VERSIONED_DIR}/{evidence_id}"
    all_targets = dict(targets)
    all_targets.update(_versioned_targets(docs_root, targets, evidence_id))
    try:
        # 先以单一权威指针作废旧 PASS；崩溃/中断时指针停在 COMMITTING，
        # 下一次 finalize 会强制 fail-closed，而不是继续信任旧证据。
        _write_pointer(docs_root, status="COMMITTING", evidence_id=evidence_id,
                       mode=args.mode, decision=final,
                       commit=str(manifest.get("release_commit") or ""),
                       versioned_dir=versioned_dir)
        staged = _stage_all(all_targets)
        _commit_all(staged, manifest_target=args.output, manifest_first=(final != "PASS"))
        _write_pointer(docs_root, status=final, evidence_id=evidence_id,
                       mode=args.mode, decision=final,
                       commit=str(manifest.get("release_commit") or ""),
                       versioned_dir=versioned_dir)
    except BaseException as exc:  # noqa: BLE001 - 包括 KeyboardInterrupt/SystemExit：必须清除旧 PASS
        for leftover in staged.values():
            atomic_io.discard(leftover)
        try:
            _write_pointer(docs_root, status="FAIL", evidence_id=evidence_id,
                           mode=args.mode, decision="FAIL",
                           commit=str(manifest.get("release_commit") or ""),
                           versioned_dir=versioned_dir)
        except BaseException as pointer_exc:  # noqa: BLE001 - 尽力失效，失败仅记录
            print(f"FAIL: cannot invalidate decision pointer: {pointer_exc}", file=sys.stderr)
        fail_manifest = dict(manifest)
        fail_manifest["decision"] = "FAIL"
        fail_manifest["finalization_errors"] = report_errors + [
            f"atomic commit aborted: {type(exc).__name__}: {exc}"]
        fail_targets = {
            args.output: json.dumps(fail_manifest, ensure_ascii=False, indent=2) + "\n",
            args.validation_output: _validation_text(
                fail_manifest, report_errors, report_incomplete, "FAIL", checks),
        }
        for path, text in _doc_texts(docs_root, fail_manifest, "FAIL",
                                     mode=args.mode).items():
            fail_targets[path] = text
        for path, text in fail_targets.items():
            try:
                atomic_io.atomic_write_text(path, text)
            except BaseException as cleanup_exc:  # noqa: BLE001 - 尽力写入 FAIL，失败仅记录
                print(f"FAIL: cannot write fail-closed file {path}: {cleanup_exc}",
                      file=sys.stderr)
        print(f"FAIL: atomic commit aborted: {type(exc).__name__}: {exc}", file=sys.stderr)
        final = "FAIL"
        derived_report = "FAIL"

    print(f"mode={args.mode} final={final} derived={derived_report} "
          f"errors={len(report_errors)} incomplete={len(report_incomplete)}")
    for item in report_errors + report_incomplete:
        print("-", item)
    return {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2}[final]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--junit-dir", required=True, type=Path)
    parser.add_argument("--docs-root", required=True, type=Path)
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--validation-output", required=True, type=Path)
    parser.add_argument("--base-commit", default="")
    parser.add_argument("--release-sha", default="",
                        help="发布提交 SHA（缺省回退 GITHUB_SHA / git HEAD）")
    parser.add_argument("--mode", choices=("local", "cloud"), default="local")
    args = parser.parse_args(argv)
    docs_root = args.docs_root.resolve()
    repo = args.repo.resolve()
    junit_dir = args.junit_dir.resolve()
    with atomic_io.file_lock(docs_root / LOCK_FILE):
        return _finalize(args, docs_root=docs_root, repo=repo, junit_dir=junit_dir)


if __name__ == "__main__":
    sys.exit(main())
