"""v0.34.5 发布证据闭环：JUnit -> Manifest -> 校验 -> 机器生成决策。

两阶段：
1) 以 decision=PENDING 收集 Git/CI/JUnit/Artifact，执行核心校验；
2) 仅当核心校验全绿时，才从真实统计生成发布决策文档并把 decision 置为 PASS，
   随后再次执行完整校验（含文档一致性），任何一步不通过都不放行。

CI 与本地使用同一脚本，不允许人工填写 PASS。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import generate_release_evidence as gen  # noqa: E402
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


def _matrix_status(path: Path) -> str:
    if not path.is_file():
        return "PENDING"
    try:
        stats = ve.parse_junit(path)
    except (OSError, ValueError):
        return "FAIL"
    return "PASS" if stats["collected"] > 0 and stats["failed"] == 0 and stats["skipped"] == 0 else "FAIL"


def _write_validation(path: Path, manifest: dict, errors, incomplete, derived, checks) -> None:
    lines = [
        f"# Release Evidence Validation ({ve.VERSION})", "",
        f"- Declared decision: `{manifest.get('decision')}`",
        f"- Derived decision: `{derived}`",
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
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_decision(docs_root: Path, manifest: dict) -> None:
    commit = str(manifest["release_commit"])
    stats = manifest.get("test_summary", {})
    text = (
        f"# Release Decision — {ve.TAG}\n\n"
        f"- Overall Status: PASS\n- Release Decision: PASS\n- CI Evidence: VERIFIED\n"
        f"- CI Run ID: {manifest.get('ci_run_id')}\n- Verified Commit: {commit}\n"
        f"- Git Tag SHA: {manifest['git']['tag_sha']}\n"
        f"- JUnit: {stats.get('collected', '?')} collected / {stats.get('passed', '?')} passed"
        f" / {stats.get('failed', '?')} failed / {stats.get('skipped', '?')} skipped\n"
        f"- Generated At: {datetime.now(UTC).isoformat()}\n\n"
        "由 `scripts/finalize_v0345_evidence.py` 从真实 JUnit / CI / Artifact 自动生成；"
        "禁止手工编辑。\n"
    )
    (docs_root / FINAL_DOC).write_text(text, encoding="utf-8")
    suffix = (
        MACHINE_SUFFIX + "\n"
        f"- Verdict: PASS（以 `{FINAL_DOC}` 为准）\n"
        f"- Verified Commit: {commit}\n- CI Run ID: {manifest.get('ci_run_id')}\n"
        "- 说明：上文为发布前本地证据；最终状态仅由证据校验器从 JUnit/CI/Artifact 推导。\n"
    )
    for name in sorted(docs_root.glob("*.md")):
        if name.name == FINAL_DOC:
            continue
        current = name.read_text(encoding="utf-8")
        if MACHINE_SUFFIX in current:
            current = current.split(MACHINE_SUFFIX)[0]
        name.write_text(current.rstrip() + "\n" + suffix, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--junit-dir", required=True, type=Path)
    parser.add_argument("--docs-root", required=True, type=Path)
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--validation-output", required=True, type=Path)
    parser.add_argument("--base-commit", default="")
    args = parser.parse_args(argv)
    docs_root = args.docs_root.resolve()
    repo = args.repo.resolve()
    junit_dir = args.junit_dir.resolve()
    try:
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
            suite = ve.parse_junit(docs_root / rel)
            for key in stats:
                stats[key] += suite[key]
        manifest = gen.build_evidence(
            docs_root=docs_root, repo=repo, junit=junit, jobs=jobs,
            artifacts=artifacts, matrix=matrix,
            release_commit=os.getenv("GITHUB_SHA", "") or ve._git(repo, "rev-parse", "HEAD"),
            tag_sha=ve._git(repo, "rev-parse", "HEAD"),
            ci_commit_sha=os.getenv("GITHUB_SHA", "") or ve._git(repo, "rev-parse", "HEAD"),
            base_commit=args.base_commit, ci_run_id=os.getenv("GITHUB_RUN_ID", ""),
            ci_overall_status=overall, decision="PENDING",
            # junit 的 key 是套件标签，value 才是相对路径；附加项必须用标签。
            extra_jobs=[], extra_suites=[label for label in junit
                                        if label not in ve.DEFAULT_REQUIRED_SUITES],
        )
        manifest["test_summary"] = stats
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                               encoding="utf-8")
        core_errors: list[str] = []
        core_incomplete: list[str] = []
        for fn, kwargs in (
            (ve.validate_git, {"repo": repo}),
            (ve.validate_ci, {}),
            (ve.validate_tests, {"junit_root": docs_root}),
            (ve.validate_artifacts, {"artifacts_root": docs_root}),
        ):
            errs, inc = fn(manifest, **kwargs)
            core_errors += errs
            core_incomplete += inc
        core = "FAIL" if core_errors else ("INCOMPLETE" if core_incomplete else "PASS")
        if core == "PASS":
            _write_decision(docs_root, manifest)
            manifest["decision"] = "PASS"
            manifest["documents"] = {
                name: {"status": "PASS", "commit_sha": manifest["release_commit"]}
                for name in manifest["documents"]
            }
            args.output.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                                   encoding="utf-8")
        errors, incomplete, derived = ve.validate(
            manifest, repo=repo, docs_root=docs_root,
            artifacts_root=docs_root, junit_root=docs_root,
        )
        _write_validation(args.validation_output, manifest, errors, incomplete, derived,
                          ve.ARTIFACT_CHECKS)
        print(f"core={core} derived={derived} errors={len(errors)} incomplete={len(incomplete)}")
        for item in errors + incomplete:
            print("-", item)
        return {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2}[derived]
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
