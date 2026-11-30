"""v0.34.5：发布证据一致性自动校验（Fail-closed，不可降级）。

强制策略写在代码里；Manifest 只能**增加**检查项，不能删除、覆盖或降低默认
Required Jobs / Required Suites。发布决策始终由本校验器从证据推导，Manifest
的 ``decision`` 字段只作为申报值参与矛盾检查，绝不作为放行依据。

校验内容：
1. Schema：必需字段完整、类型正确、版本/基线一致；
2. Required：默认门禁项必须完整出现，空数组/重复项/非法项不能绕过；
3. Git：Tag SHA == Release Commit SHA == CI Verified Commit SHA；
4. CI：所有强制 Job success（SKIPPED / 未知状态均失败），CI Run 真实存在；
5. 测试：JUnit XML 是测试数量的唯一事实来源，重新解析并与声明值比对；
6. Artifact：真实文件 SHA256 流式计算、文件大小、来源 Commit、路径安全；
7. 文档：版本/基线/Commit/决策一致，禁止互相矛盾的状态措辞；
8. 决策：PASS / INCOMPLETE / FAIL 由证据推导，INCOMPLETE 不得当 PASS。

退出码：0=PASS，1=FAIL，2=INCOMPLETE（证据尚未齐全，禁止当作 PASS）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BASE_VERSION = "0.34.4"
VERSION = "0.34.5"
TAG = "v0.34.5"

REQUIRED_TOP_FIELDS = (
    "version", "base_version", "base_commit", "release_commit", "tag",
    "git", "ci_run_id", "ci_overall_status", "ci_jobs", "required_jobs",
    "required_suites", "test_results", "postgres_matrix", "artifacts",
    "documents", "generated_at", "decision",
)

REQUIRED_GIT_FIELDS = ("tag_sha", "release_commit_sha", "ci_commit_sha")

# 代码级强制门禁。任何 Manifest 都不能删除、覆盖或降低这些项。
# 不允许为了让当前 CI 结果“看起来通过”而缩减此列表。
DEFAULT_REQUIRED_JOBS = (
    "python-lint", "python-tests", "docker-image", "web", "postgres",
    "postgres-compat-matrix", "docx-render", "security-dependency-audit",
    "security-sast", "security-secret-scan", "reliability-tests",
    "long-running-reliability-smoke", "release-evidence-validation",
)

DEFAULT_REQUIRED_SUITES = (
    "backend pytest", "PostgreSQL", "PG compat 16->16", "PG compat 17->17",
    "PG compat 17->16", "PG compat 16->17", "docx render",
    "reconciliation-scheduler", "sqlite-multiworker", "alert-outbox",
    "alert-delivery-failure", "migration-compatibility",
    "long-running-reliability-smoke", "postgres-reliability",
)

DEFAULT_MATRIX_LEGS = ("pg16->pg16", "pg17->pg17", "pg17->pg16", "pg16->pg17")

FINAL_DECISION_DOC = "09_RELEASE_DECISION.md"

ARTIFACT_FIELDS = ("name", "path", "checksum", "size", "source_commit")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_SHA_RE = re.compile(r"[0-9a-f]{7,40}\Z")

# 当前版本文档中不允许出现的互相矛盾措辞（历史 RC 目录不检查）。
CONTRADICTORY_PATTERNS = (
    re.compile(r"CI\s+Evidence\s*:?\s*PENDING", re.IGNORECASE),
    re.compile(r"Overall\s+Status\s*:?\s*FAIL", re.IGNORECASE),
    re.compile(r"Release\s+Decision\s*:?\s*CONDITIONAL\s+PASS", re.IGNORECASE),
    re.compile(r"Required\s+Job\s+缺失", re.IGNORECASE),
)


class EvidenceFailure(Exception):
    """证据不一致（FAIL 级别）。"""


@dataclass(frozen=True)
class ArtifactCheck:
    """单条 Artifact 的真实校验结果（供 CLI / 报告输出）。"""

    name: str
    path: str
    expected_sha256: str
    actual_sha256: str
    expected_size: int | None
    actual_size: int | None
    source_commit: str
    status: str  # PASS / FAIL / INCOMPLETE
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": self.path,
            "expected_sha256": self.expected_sha256,
            "actual_sha256": self.actual_sha256,
            "expected_size": self.expected_size,
            "actual_size": self.actual_size,
            "source_commit": self.source_commit,
            "status": self.status,
            "reason": self.reason,
        }


# 最近一次 validate_artifacts 的结构化结果（仅供输出，不参与决策）。
ARTIFACT_CHECKS: list[ArtifactCheck] = []


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise EvidenceFailure(message)


def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _effective_required(declared: Any, defaults: tuple[str, ...], field: str
                        ) -> tuple[list[str], list[str]]:
    """返回 (errors, 强制检查项全集)。

    默认项永远以代码为准；Manifest 只能增加额外项。空数组、缺失、重复、
    非法类型均不能让默认项被绕过。
    """

    errors: list[str] = []
    if declared is None:
        errors.append(f"{field} missing (code-level policy still enforced)")
        declared = []
    if not isinstance(declared, list):
        errors.append(f"{field} must be a list")
        declared = []
    if not declared:
        errors.append(f"{field} must not be empty (mandatory gates cannot be waived)")
    seen: set[str] = set()
    clean: list[str] = []
    for item in declared:
        if not _nonempty(item):
            errors.append(f"invalid {field} entry: {item!r}")
            continue
        text = str(item).strip()
        if text in seen:
            errors.append(f"duplicate {field}: {text}")
            continue
        seen.add(text)
        clean.append(text)
    for name in defaults:
        if name not in seen:
            errors.append(f"{field} cannot remove mandatory item: {name}")
    union = [name for name in defaults if name in seen]
    union += [name for name in clean if name not in defaults]
    return errors, union


def _safe_path(root: Path, rel: str) -> Path | None:
    """在 ``root`` 内解析相对路径；拒绝绝对路径、``..`` 和符号链接逃逸。"""

    if not _nonempty(rel):
        return None
    normalized = rel.replace("\\", "/")
    pure = Path(normalized)
    if pure.is_absolute() or any(part in ("", ".", "..") for part in pure.parts):
        return None
    if normalized.startswith(("~", "//")) or re.match(r"^[A-Za-z]:", normalized):
        return None
    try:
        base = root.resolve(strict=True)
    except OSError:
        return None
    try:
        candidate = (base / pure).resolve(strict=False)
        candidate.relative_to(base)
    except (OSError, ValueError):
        return None
    return candidate


def _sha256_file(path: Path) -> tuple[str, int]:
    """流式 SHA256，避免把大型 Artifact 一次性读入内存；同时返回真实字节数。"""

    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def parse_junit(path: Path) -> dict[str, int]:
    """从 JUnit XML 重新计算 collected/passed/failed/skipped（唯一事实来源）。"""

    root = ET.parse(path).getroot()  # noqa: S314 - 本地受控 JUnit 产物
    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))
    if not suites:
        raise ValueError("no testsuite element")
    collected = passed = failed = skipped = 0
    for suite in suites:
        cases = suite.findall("testcase")
        collected += len(cases)
        failed += sum(1 for case in cases if case.find("failure") is not None)
        failed += sum(1 for case in cases if case.find("error") is not None)
        skipped += sum(1 for case in cases if case.find("skipped") is not None)
        # 校验 XML 自身声明的计数，拒绝被篡改的 JUnit。
        if int(suite.get("tests", len(cases))) != len(cases):
            raise ValueError("junit tests attribute mismatch")
    passed = collected - failed - skipped
    return {
        "collected": collected, "passed": passed,
        "failed": failed, "skipped": skipped,
    }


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
    if "decision" in manifest and manifest["decision"] not in (
            "PASS", "CONDITIONAL PASS", "FAIL", "PENDING", "INCOMPLETE"):
        errors.append("decision must be one of PASS/CONDITIONAL PASS/FAIL/PENDING/INCOMPLETE")
    if manifest.get("version") and manifest.get("version") != VERSION:
        errors.append(f"version mismatch: {manifest.get('version')} != {VERSION}")
    if manifest.get("base_version") and manifest.get("base_version") != BASE_VERSION:
        errors.append(f"base_version mismatch: {manifest.get('base_version')} != {BASE_VERSION}")
    if manifest.get("tag") and manifest.get("tag") != TAG:
        errors.append(f"tag mismatch: {manifest.get('tag')} != {TAG}")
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
        elif not _SHA_RE.fullmatch(value):
            errors.append(f"{name} is not a git SHA: {value}")
    values = [v for v in sha_fields.values() if _nonempty(v)]
    if len(set(values)) > 1:
        errors.append("tag/release/ci SHA mismatch")
    release_commit = str(manifest.get("release_commit") or "")
    if _nonempty(release_commit):
        if not _SHA_RE.fullmatch(release_commit):
            errors.append(f"release_commit is not a git SHA: {release_commit}")
        else:
            for name in REQUIRED_GIT_FIELDS:
                value = sha_fields.get(name)
                if _nonempty(value) and not release_commit.startswith(str(value)):
                    errors.append(f"{name} does not match release_commit")
    if _nonempty(manifest.get("base_commit")) and manifest["base_commit"] == release_commit:
        errors.append("base_commit equals release_commit")
    if repo is not None:
        head = _git(repo, "rev-parse", "HEAD")
        if head and release_commit and not head.startswith(release_commit):
            errors.append(f"HEAD {head} != release_commit {release_commit}")
        tag_sha = _git(repo, "rev-parse", f"{TAG}^{{commit}}")
        if tag_sha and sha_fields.get("tag_sha") and not tag_sha.startswith(
                str(sha_fields["tag_sha"])):
            errors.append(f"tag {TAG} SHA mismatch: {tag_sha}")
    return errors, incomplete


def _git(repo: Path, *args: str) -> str:
    try:
        result = subprocess.run(  # noqa: S603 - 固定参数，无 shell
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True, timeout=15,
        )
        return result.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def validate_ci(manifest: dict[str, Any]) -> tuple[list[str], list[str]]:
    """返回 (errors, incomplete)。强制 Job 来自代码策略，Manifest 只能追加。"""

    errors: list[str] = []
    incomplete: list[str] = []
    if not _nonempty(manifest.get("ci_run_id")):
        incomplete.append("ci_run_id missing")
    if manifest.get("ci_overall_status") == "FAIL":
        errors.append("ci_overall_status='FAIL'")
    elif manifest.get("ci_overall_status") != "PASS":
        incomplete.append("ci_overall_status not PASS")
    declared_errors, required = _effective_required(
        manifest.get("required_jobs"), DEFAULT_REQUIRED_JOBS, "required_jobs"
    )
    errors += declared_errors
    jobs = manifest.get("ci_jobs") or {}
    for name in required:
        entry = jobs.get(name)
        if entry is None:
            errors.append(f"missing required job: {name}")
            continue
        status = entry.get("status") if isinstance(entry, dict) else str(entry)
        status = str(status).strip().lower()
        if status in ("skipped", "neutral"):
            errors.append(f"required job skipped: {name}")
        elif status not in ("success", "pass"):
            errors.append(f"required job not successful: {name} ({status})")
    return errors, incomplete


def validate_tests(manifest: dict[str, Any], *, junit_root: Path | None = None
                   ) -> tuple[list[str], list[str]]:
    """测试数量以 JUnit XML 为准；声明值与真实 XML 不一致时 FAIL。"""

    errors: list[str] = []
    incomplete: list[str] = []
    declared_errors, required = _effective_required(
        manifest.get("required_suites"), DEFAULT_REQUIRED_SUITES, "required_suites"
    )
    errors += declared_errors
    results = manifest.get("test_results") or {}
    for name in required:
        entry = results.get(name)
        if not isinstance(entry, dict):
            errors.append(f"missing required suite: {name}")
            continue
        junit = entry.get("junit")
        if not _nonempty(junit):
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
        if junit_root is not None:
            path = _safe_path(junit_root, str(junit))
            if path is None:
                errors.append(f"unsafe junit path: {name} ({junit})")
                continue
            if not path.is_file():
                errors.append(f"junit file missing: {name} ({junit})")
                continue
            try:
                actual = parse_junit(path)
            except (OSError, ET.ParseError, ValueError) as exc:
                errors.append(f"invalid junit: {name} ({type(exc).__name__})")
                continue
            if any(actual[key] != value for key, value in (
                    ("collected", collected), ("passed", passed),
                    ("failed", failed), ("skipped", skipped))):
                errors.append(
                    f"junit counts mismatch: {name} "
                    f"(declared {collected}/{passed}/{failed}/{skipped}, "
                    f"actual {actual['collected']}/{actual['passed']}/"
                    f"{actual['failed']}/{actual['skipped']})"
                )
    for leg in DEFAULT_MATRIX_LEGS:
        entry = (manifest.get("postgres_matrix") or {}).get(leg)
        if not isinstance(entry, dict) or str(entry.get("status", "")).upper() != "PASS":
            errors.append(f"postgres matrix leg missing/failed: {leg}")
    return errors, incomplete


def artifact_report(manifest: dict[str, Any], *, artifacts_root: Path | None = None
                    ) -> list[ArtifactCheck]:
    """逐条执行 Artifact 真实校验并返回结构化结果。"""

    global ARTIFACT_CHECKS
    checks: list[ArtifactCheck] = []
    artifacts = manifest.get("artifacts")
    release_commit = str(manifest.get("release_commit") or "")
    if not isinstance(artifacts, list) or not artifacts:
        ARTIFACT_CHECKS = checks
        return checks
    for item in artifacts:
        if not isinstance(item, dict):
            checks.append(ArtifactCheck("", "", "", "", None, None, "", "FAIL",
                                        "invalid artifact entry"))
            continue
        name = str(item.get("name") or "")
        rel = str(item.get("path") or "")
        checksum = str(item.get("checksum") or "")
        source_commit = str(item.get("source_commit") or "")
        size = item.get("size")
        missing = [field for field in ARTIFACT_FIELDS if field not in item
                   or item.get(field) in (None, "")]
        if not name or missing:
            checks.append(ArtifactCheck(name, rel, checksum, "", None, None, source_commit,
                                        "FAIL", f"missing fields: {','.join(missing)}"))
            continue
        if not _SHA256_RE.fullmatch(checksum.lower()):
            checks.append(ArtifactCheck(name, rel, checksum, "", None, None, source_commit,
                                        "FAIL", "invalid checksum format"))
            continue
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            checks.append(ArtifactCheck(name, rel, checksum, "", size, None, source_commit,
                                        "FAIL", "invalid size"))
            continue
        if not release_commit or not release_commit.startswith(source_commit):
            checks.append(ArtifactCheck(name, rel, checksum, "", size, None, source_commit,
                                        "FAIL", "source_commit mismatch"))
            continue
        if artifacts_root is None:
            # 无根目录时仅做字段/格式校验（供纯 schema 单元测试使用）；
            # CLI / CI 永远显式提供根目录，执行真实文件校验。
            checks.append(ArtifactCheck(name, rel, checksum, "", size, None, source_commit,
                                        "PASS", "schema only (no artifacts root)"))
            continue
        path = _safe_path(artifacts_root, rel)
        if path is None:
            checks.append(ArtifactCheck(name, rel, checksum, "", size, None, source_commit,
                                        "FAIL", "unsafe artifact path"))
            continue
        if not path.is_file():
            checks.append(ArtifactCheck(name, rel, checksum, "", size, None, source_commit,
                                        "FAIL", "artifact file missing"))
            continue
        try:
            actual_sha, actual_size = _sha256_file(path)
        except OSError as exc:
            checks.append(ArtifactCheck(name, rel, checksum, "", size, None, source_commit,
                                        "FAIL", f"unreadable: {type(exc).__name__}"))
            continue
        reasons: list[str] = []
        if actual_sha != checksum.lower():
            reasons.append("sha256 mismatch")
        if actual_size != size:
            reasons.append("size mismatch")
        checks.append(ArtifactCheck(
            name, rel, checksum, actual_sha, size, actual_size, source_commit,
            "FAIL" if reasons else "PASS", "; ".join(reasons),
        ))
    ARTIFACT_CHECKS = checks
    return checks


def validate_artifacts(manifest: dict[str, Any], *, artifacts_root: Path | None = None
                       ) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    incomplete: list[str] = []
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, list) or not artifacts:
        incomplete.append("artifacts missing")
        return errors, incomplete
    for check in artifact_report(manifest, artifacts_root=artifacts_root):
        if check.status == "FAIL":
            errors.append(f"artifact {check.name}: {check.reason}")
        elif check.status == "INCOMPLETE":
            incomplete.append(f"artifact {check.name}: {check.reason}")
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
        status = str(status).upper()
        if status == "FAIL":
            errors.append(f"document reports FAIL: {name}")
        elif status in ("PENDING", "INCOMPLETE", "CONDITIONAL PASS"):
            # CONDITIONAL PASS 同样不是完整证据，不能计入 PASS。
            incomplete.append(f"document PENDING: {name}")
        elif status != "PASS":
            errors.append(f"invalid document status: {name} ({status})")
        if isinstance(entry, dict) and _nonempty(release_commit):
            sha = str(entry.get("commit_sha") or "")
            if sha and not release_commit.startswith(sha):
                errors.append(f"document commit mismatch: {name} ({sha})")
        if docs_root is not None:
            path = _safe_path(docs_root, name) if isinstance(name, str) else None
            if path is None or not path.is_file():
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
    if decision == "PASS" and FINAL_DECISION_DOC not in documents:
        errors.append(f"decision PASS but {FINAL_DECISION_DOC} missing from documents")
    return errors, incomplete


def validate(manifest: dict[str, Any], *, repo: Path | None = None,
             docs_root: Path | None = None, artifacts_root: Path | None = None,
             junit_root: Path | None = None, cloud_remote: Any = None
             ) -> tuple[list[str], list[str], str]:
    """统一入口；返回 (errors, incomplete, derived_decision)。

    ``cloud_remote`` 是调用方重新从 GitHub API 获取的 CloudEvidence；仅当
    Manifest 声明 ``cloud_evidence``（v1 schema）时参与校验。未声明的旧
    Manifest 走原有本地校验路径，保持向后兼容。
    """

    errors = validate_schema(manifest)
    if errors:
        return errors, [], "FAIL"
    git_errors, git_incomplete = validate_git(manifest, repo=repo)
    ci_errors, ci_incomplete = validate_ci(manifest)
    test_errors, test_incomplete = validate_tests(manifest, junit_root=junit_root)
    artifact_errors, artifact_incomplete = validate_artifacts(
        manifest, artifacts_root=artifacts_root
    )
    cloud_errors: list[str] = []
    cloud_incomplete: list[str] = []
    if "cloud_evidence" in manifest:
        import github_evidence as ge  # 延迟导入，避免与生成器形成循环依赖

        if cloud_remote is None:
            cloud_incomplete.append("cloud evidence was not independently re-verified")
        elif not isinstance(cloud_remote, ge.CloudEvidence):
            cloud_errors.append("cloud evidence remote object has invalid type")
        else:
            _, required_jobs_all = _effective_required(
                manifest.get("required_jobs"), DEFAULT_REQUIRED_JOBS, "required_jobs")
            _, required_suites_all = _effective_required(
                manifest.get("required_suites"), DEFAULT_REQUIRED_SUITES, "required_suites")
            cloud_errors, cloud_incomplete = ge.validate_cloud(
                manifest, cloud_remote,
                required_jobs=tuple(required_jobs_all),
                required_suites=tuple(required_suites_all),
            )
    declared = str(manifest.get("decision") or "")
    doc_errors, doc_incomplete = validate_documents(
        manifest, docs_root=docs_root, decision=declared
    )
    errors += (git_errors + ci_errors + test_errors + artifact_errors + doc_errors
               + cloud_errors)
    incomplete = (git_incomplete + ci_incomplete + test_incomplete
                  + artifact_incomplete + doc_incomplete + cloud_incomplete)
    # PENDING / INCOMPLETE 表示证据尚未生成：这类缺口不能当作已验证的 FAIL，
    # 更不能当作 PASS；只有申报 PASS 时缺失证据才是硬性门禁失败。
    if declared in ("PENDING", "INCOMPLETE", "CONDITIONAL PASS"):
        pending_prefixes = (
            "missing required job:", "required job not successful:",
            "required job skipped:", "missing required suite:", "missing JUnit evidence:",
            "junit file missing:", "postgres matrix leg missing/failed:", "no tests executed:",
            "test counts inconsistent:", "invalid test counts:", "junit counts mismatch:",
        )
        deferred = [item for item in errors if item.startswith(pending_prefixes)]
        errors = [item for item in errors if item not in deferred]
        incomplete += deferred
    # v0.34.6：本地预检 PASS 不得被当作生产发布结论；该字段仅在显式声明时参与校验，
    # 未声明的历史 Manifest 保持原有兼容语义。
    if "production_release_allowed" in manifest:
        allowed = bool(manifest["production_release_allowed"])
        has_cloud = "cloud_evidence" in manifest
        if allowed and not has_cloud:
            errors.append("production_release_allowed requires cloud evidence")
        if has_cloud and declared == "PASS" and not allowed:
            errors.append("declared PASS without production_release_allowed (cloud evidence required)")
    derived = "FAIL" if errors else ("INCOMPLETE" if incomplete else "PASS")
    if declared in ("PASS", "FAIL") and declared != derived:
        errors.append(f"declared decision {declared} conflicts with derived {derived}")
        derived = "FAIL"
    return errors, incomplete, derived


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--repo", type=Path, default=None)
    parser.add_argument("--docs-root", type=Path, default=None)
    parser.add_argument("--artifacts-root", type=Path, default=None)
    parser.add_argument("--junit-root", type=Path, default=None)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--cloud-verify", action="store_true",
                        help="independently re-fetch GitHub Run/Job/Artifact identity via API")
    args = parser.parse_args(argv)
    try:
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"FAIL: cannot read manifest: {exc}")
        return 1
    rc_root = args.manifest.resolve().parent
    artifacts_root = args.artifacts_root or rc_root
    junit_root = args.junit_root or artifacts_root
    cloud_remote = None
    if args.cloud_verify:
        import github_evidence as ge

        try:
            cloud_remote = ge.collect_cloud_evidence(
                repository=os.getenv("GITHUB_REPOSITORY", ""),
                run_id=os.getenv("GITHUB_RUN_ID", ""),
                token=os.getenv("GITHUB_TOKEN", ""),
                run_attempt=os.getenv("GITHUB_RUN_ATTEMPT", ""),
            )
        except ge.GitHubEvidenceError as exc:
            print(f"FAIL: cloud evidence unavailable: {exc}")
            return 1
    errors, incomplete, derived = validate(
        manifest, repo=args.repo, docs_root=args.docs_root,
        artifacts_root=artifacts_root, junit_root=junit_root,
        cloud_remote=cloud_remote,
    )
    checks = ARTIFACT_CHECKS
    lines = [
        f"# Release Evidence Validation ({VERSION})",
        "",
        f"- Manifest: `{args.manifest}`",
        f"- Declared decision: `{manifest.get('decision')}`",
        f"- Derived decision: `{derived}`",
        f"- Errors: {len(errors)}",
        f"- Incomplete: {len(incomplete)}",
        "",
        "## Artifact SHA256",
        "",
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
