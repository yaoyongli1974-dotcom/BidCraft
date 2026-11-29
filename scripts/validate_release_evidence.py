"""v0.34.4 Phase 5：发布证据一致性自动校验（Fail-closed）。

校验内容：
1. Schema：必需字段完整、类型正确；
2. Git：Tag SHA == Release Commit SHA == CI Verified Commit SHA；
3. CI：Required Jobs 全部存在且成功、无跳过；CI Run 真实存在；
4. 测试：Required Suites 齐全、JUnit 完整且无失败；未授权 skip 视为失败；
5. PostgreSQL：四组合矩阵完整且全部通过；
6. 文档：版本/基线/Commit/决策一致，禁止互相矛盾的状态措辞；
7. 决策：Release Decision 必须由证据推导，不能手写 PASS。

退出码：0=PASS，1=FAIL，2=INCOMPLETE（证据尚未齐全，禁止当作 PASS）。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

BASE_VERSION = "0.34.3"
VERSION = "0.34.4"
TAG = "v0.34.4"

REQUIRED_TOP_FIELDS = (
    "version", "base_version", "base_commit", "release_commit", "tag",
    "git", "ci_run_id", "ci_overall_status", "ci_jobs", "required_jobs",
    "required_suites", "test_results", "postgres_matrix", "artifacts",
    "documents", "generated_at", "decision",
)

REQUIRED_GIT_FIELDS = ("tag_sha", "release_commit_sha", "ci_commit_sha")

DEFAULT_REQUIRED_JOBS = (
    "python-lint", "python-tests", "docker-image", "web", "postgres",
    "postgres-compat-matrix", "docx-render", "security-dependency-audit",
    "security-sast", "security-secret-scan", "reliability-tests",
    "release-evidence-validation",
)

DEFAULT_REQUIRED_SUITES = (
    "backend pytest", "PostgreSQL", "PG compat 16->16", "PG compat 17->17",
    "PG compat 17->16", "PG compat 16->17", "docx render",
    "reconciliation-scheduler", "sqlite-multiworker", "alert-outbox",
    "alert-delivery-failure", "migration-compatibility",
    "long-running-reliability-smoke", "postgres-reliability",
)

DEFAULT_MATRIX_LEGS = ("pg16->pg16", "pg17->pg17", "pg17->pg16", "pg16->pg17")

FINAL_DECISION_DOC = "13_RELEASE_DECISION.md"

# 当前版本文档中不允许出现的互相矛盾措辞（历史 RC 目录不检查）。
CONTRADICTORY_PATTERNS = (
    re.compile(r"CI\s+Evidence\s*:?\s*PENDING", re.IGNORECASE),
    re.compile(r"Overall\s+Status\s*:?\s*FAIL", re.IGNORECASE),
    re.compile(r"Release\s+Decision\s*:?\s*CONDITIONAL\s+PASS", re.IGNORECASE),
    re.compile(r"Required\s+Job\s+缺失", re.IGNORECASE),
)


class EvidenceFailure(Exception):
    """证据不一致（FAIL 级别）。"""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise EvidenceFailure(message)


def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_schema(manifest: dict[str, Any]) -> list[str]:
    errors = [f"missing field: {name}" for name in REQUIRED_TOP_FIELDS if name not in manifest]
    git = manifest.get("git")
    if isinstance(git, dict):
        errors += [f"git missing field: {name}" for name in REQUIRED_GIT_FIELDS
                   if name not in git]
    else:
        errors.append("git must be an object")
    for key in ("ci_jobs", "test_results", "postgres_matrix", "documents"):
        if key in manifest and not isinstance(manifest[key], dict):
            errors.append(f"{key} must be an object")
    for key in ("required_jobs", "required_suites", "artifacts"):
        if key in manifest and not isinstance(manifest[key], list):
            errors.append(f"{key} must be a list")
    if "decision" in manifest and manifest["decision"] not in ("PASS", "CONDITIONAL PASS",
                                                                "FAIL", "PENDING"):
        errors.append("decision must be one of PASS/CONDITIONAL PASS/FAIL/PENDING")
    return errors


def validate_git(manifest: dict[str, Any], *, repo: Path | None = None
                 ) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    incomplete: list[str] = []
    git = manifest.get("git") or {}
    sha_fields = {name: git.get(name) for name in REQUIRED_GIT_FIELDS}
    for name, value in sha_fields.items():
        if not _nonempty(value):
            incomplete.append(f"{name} is empty")
        elif not re.fullmatch(r"[0-9a-f]{7,40}", value):
            errors.append(f"{name} is not a git SHA: {value}")
    values = [v for v in sha_fields.values() if _nonempty(v)]
    if len(set(values)) > 1:
        errors.append("tag/release/ci SHA mismatch")
    if _nonempty(manifest.get("base_commit")) and manifest["base_commit"] == manifest.get(
            "release_commit"):
        errors.append("base_commit equals release_commit")
    if repo is not None:
        head = _git(repo, "rev-parse", "HEAD")
        if head and manifest.get("release_commit") and not head.startswith(
                str(manifest["release_commit"])):
            errors.append(f"HEAD {head} != release_commit {manifest['release_commit']}")
        tag_sha = _git(repo, "rev-parse", f"{TAG}^{{commit}}")
        if tag_sha and sha_fields.get("tag_sha") and not tag_sha.startswith(
                str(sha_fields["tag_sha"])):
            errors.append(f"tag {TAG} SHA mismatch: {tag_sha}")
    return errors, incomplete


def _git(repo: Path, *args: str) -> str:
    try:
        result = subprocess.run(  # noqa: S603 - 固定参数，无 shell，仓库路径由调用方给出
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True, timeout=15,
        )
        return result.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def validate_ci(manifest: dict[str, Any]) -> tuple[list[str], list[str]]:
    """返回 (errors, incomplete)。"""

    errors: list[str] = []
    incomplete: list[str] = []
    if not _nonempty(manifest.get("ci_run_id")):
        incomplete.append("ci_run_id missing")
    if manifest.get("ci_overall_status") == "FAIL":
        errors.append("ci_overall_status='FAIL'")
    elif manifest.get("ci_overall_status") != "PASS":
        incomplete.append("ci_overall_status not PASS")
    required = manifest.get("required_jobs") or list(DEFAULT_REQUIRED_JOBS)
    jobs = manifest.get("ci_jobs") or {}
    for name in required:
        entry = jobs.get(name)
        if entry is None:
            errors.append(f"missing required job: {name}")
            continue
        status = entry.get("status") if isinstance(entry, dict) else str(entry)
        if status in ("skipped", "SKIPPED"):
            errors.append(f"required job skipped: {name}")
        elif status not in ("success", "SUCCESS", "PASS"):
            errors.append(f"required job not successful: {name} ({status})")
    return errors, incomplete


def validate_tests(manifest: dict[str, Any]) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    incomplete: list[str] = []
    required = manifest.get("required_suites") or list(DEFAULT_REQUIRED_SUITES)
    results = manifest.get("test_results") or {}
    for name in required:
        entry = results.get(name)
        if not isinstance(entry, dict):
            errors.append(f"missing required suite: {name}")
            continue
        if not entry.get("junit"):
            errors.append(f"missing JUnit evidence: {name}")
            continue
        try:
            collected = int(entry.get("collected", 0))
            passed = int(entry.get("passed", 0))
            failed = int(entry.get("failed", 0))
            skipped = int(entry.get("skipped", 0))
        except (TypeError, ValueError):
            errors.append(f"invalid test counts: {name}")
            continue
        if failed:
            errors.append(f"JUnit failures: {name} ({failed})")
        if collected <= 0 or passed <= 0:
            errors.append(f"no tests executed: {name}")
        if collected != passed + failed + skipped:
            errors.append(f"test counts inconsistent: {name}")
        if skipped and not _nonempty(entry.get("skip_reason")):
            errors.append(f"unauthorized skipped tests: {name} ({skipped})")
    for leg in DEFAULT_MATRIX_LEGS:
        entry = (manifest.get("postgres_matrix") or {}).get(leg)
        if not isinstance(entry, dict) or entry.get("status") != "PASS":
            errors.append(f"postgres matrix leg missing/failed: {leg}")
    return errors, incomplete


def validate_artifacts(manifest: dict[str, Any]) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    incomplete: list[str] = []
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, list) or not artifacts:
        incomplete.append("artifacts missing")
        return errors, incomplete
    for item in artifacts:
        if not isinstance(item, dict) or not _nonempty(item.get("name")):
            errors.append("invalid artifact entry")
        elif not _nonempty(item.get("checksum")):
            errors.append(f"artifact checksum missing: {item['name']}")
    return errors, incomplete


def validate_documents(manifest: dict[str, Any], *, docs_root: Path | None = None,
                       decision: str = "PENDING") -> tuple[list[str], list[str]]:
    errors: list[str] = []
    incomplete: list[str] = []
    documents = manifest.get("documents") or {}
    if not documents:
        incomplete.append("documents missing")
    release_commit = str(manifest.get("release_commit") or "")
    for name, entry in documents.items():
        status = entry.get("status") if isinstance(entry, dict) else str(entry)
        if status == "FAIL":
            errors.append(f"document reports FAIL: {name}")
        elif status == "PENDING":
            incomplete.append(f"document PENDING: {name}")
        elif status not in ("PASS",):
            errors.append(f"invalid document status: {name} ({status})")
        if isinstance(entry, dict) and _nonempty(release_commit):
            sha = str(entry.get("commit_sha") or "")
            if sha and not release_commit.startswith(sha):
                errors.append(f"document commit mismatch: {name} ({sha})")
        if docs_root is not None:
            path = docs_root / name
            if not path.is_file():
                incomplete.append(f"document not found: {name}")
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if decision == "PASS":
                for pattern in CONTRADICTORY_PATTERNS:
                    if pattern.search(text):
                        errors.append(f"contradictory status in {name}: {pattern.pattern}")
                if name == FINAL_DECISION_DOC:
                    if not re.search(r"Release\s+Decision\s*:?\s*\*{0,2}\s*PASS", text):
                        errors.append("release decision doc does not declare PASS")
                    if re.search(r"Overall\s+Status\s*:?\s*\*{0,2}\s*FAIL", text):
                        errors.append("release decision doc contradicts PASS with FAIL")
    if decision == "PASS" and any("PENDING" in item for item in incomplete):
        errors.append("decision PASS but evidence incomplete")
    return errors, incomplete


def validate(manifest: dict[str, Any], *, repo: Path | None = None,
             docs_root: Path | None = None) -> tuple[list[str], list[str], str]:
    """统一入口；返回 (errors, incomplete, derived_decision)。"""

    errors = validate_schema(manifest)
    if errors:
        return errors, [], "FAIL"
    git_errors, git_incomplete = validate_git(manifest, repo=repo)
    errors += git_errors
    ci_errors, ci_incomplete = validate_ci(manifest)
    test_errors, test_incomplete = validate_tests(manifest)
    artifact_errors, artifact_incomplete = validate_artifacts(manifest)
    declared = manifest.get("decision")
    doc_errors, doc_incomplete = validate_documents(
        manifest, docs_root=docs_root, decision=str(declared)
    )
    errors += ci_errors + test_errors + artifact_errors + doc_errors
    incomplete = (git_incomplete + ci_incomplete + test_incomplete
                  + artifact_incomplete + doc_incomplete)
    # PENDING 清单表示“证据尚未生成”，这类缺口不能当作已验证的 FAIL，更不能当作
    # PASS；只有声明 PASS 时缺失证据才是硬性门禁失败。
    if declared == "PENDING":
        pending_prefixes = (
            "missing required job:", "required job not successful:",
            "missing required suite:", "missing JUnit evidence:",
            "postgres matrix leg missing/failed:", "no tests executed:",
            "test counts inconsistent:", "invalid test counts:",
        )
        deferred = [item for item in errors if item.startswith(pending_prefixes)]
        errors = [item for item in errors if item not in deferred]
        incomplete += deferred
    derived = "FAIL" if errors else ("INCOMPLETE" if incomplete else "PASS")
    if derived != "PASS" and declared == "PASS":
        errors.append("declared decision PASS but evidence does not support it")
        derived = "FAIL"
    return errors, incomplete, derived


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--repo", type=Path, default=None)
    parser.add_argument("--docs-root", type=Path, default=None)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args(argv)
    try:
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"FAIL: cannot read manifest: {exc}")
        return 1
    errors, incomplete, derived = validate(
        manifest, repo=args.repo, docs_root=args.docs_root
    )
    lines = [
        f"# Release Evidence Validation ({VERSION})",
        "",
        f"- Manifest: `{args.manifest}`",
        f"- Declared decision: `{manifest.get('decision')}`",
        f"- Derived decision: `{derived}`",
        f"- Errors: {len(errors)}",
        f"- Incomplete: {len(incomplete)}",
        "",
    ]
    for item in errors:
        lines.append(f"- ERROR: {item}")
    for item in incomplete:
        lines.append(f"- INCOMPLETE: {item}")
    text = "\n".join(lines) + "\n"
    print(text)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    return {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2}[derived]


if __name__ == "__main__":
    sys.exit(main())
