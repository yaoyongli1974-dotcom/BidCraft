"""v0.34.6：GitHub Actions 云端证据真实性（只读 API、超时、有限重试、错误分类）。

原则：
- 只接受来自 GitHub API 的 Run / Job / Artifact 身份；Manifest 中人工填写的
  ``ci_jobs`` 状态永远不能替代云端证据；
- 认证失败、404、5xx、超时、结构异常一律抛 ``GitHubEvidenceError``，由调用方
  转成 FAIL / INCOMPLETE，绝不降级为本地 PASS；
- Token 只进入 HTTP 头，不进入异常文本、日志或 Manifest。

新增 Manifest 字段使用版本化 schema：``cloud_evidence.schema == "1"``；
``test_results[*].artifact_name / artifact_id`` 为 v1 附加字段，旧 Manifest
（无这些字段）在纯本地校验路径上保持兼容。
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

SCHEMA = "1"
DEFAULT_API_URL = "https://api.github.com"
DEFAULT_TIMEOUT = 10.0
MAX_RETRIES = 2
MAX_PAGES = 10
EXPECTED_WORKFLOW_PATH = ".github/workflows/ci.yml"
EXPECTED_WORKFLOW_NAME = "CI"

HttpJson = Callable[[str, dict[str, str], float], Any]

# Required Job（代码策略 key）到 GitHub Actions 真实 job name 的映射。
# matrix job 展开为全部 leg；缺任一 leg 即视为 Required Job 缺失。
JOB_NAMES: dict[str, tuple[str, ...]] = {
    "python-lint": ("python (lint + static checks)",),
    "python-tests": ("python (pytest + regression)",),
    "docker-image": ("docker (production image + compose hardening)",),
    "web": ("web (lint + test + build)",),
    "postgres": ("postgres (real integration)",),
    "postgres-compat-matrix": tuple(
        f"pg-compat ({src}→{dst})" for src in ("16", "17") for dst in ("16", "17")
    ),
    "docx-render": ("docx (CJK render + fidelity)",),
    "security-dependency-audit": ("security (dependency audit)",),
    "security-sast": ("security (bandit SAST)",),
    "security-secret-scan": ("security (secret scanning)",),
    "reliability-tests": (
        "reliability (scheduler / sqlite lease / outbox / migration)",
    ),
    "long-running-reliability-smoke": ("reliability (long-running smoke)",),
    "release-evidence-validation": ("release evidence validation (fail-closed)",),
}

# JUnit 相对路径 -> 上传该 JUnit 的 GitHub Artifact 名称（与 ci.yml 中的 name 一致）。
JUNIT_ARTIFACT: dict[str, str] = {
    "pytest-junit/pytest-results.xml": "pytest-junit",
    "postgres-junit/pg-results.xml": "postgres-junit",
    "pg-compat-16-to-16-junit/pg-compat-results.xml": "pg-compat-16-to-16-junit",
    "pg-compat-17-to-17-junit/pg-compat-results.xml": "pg-compat-17-to-17-junit",
    "pg-compat-17-to-16-junit/pg-compat-results.xml": "pg-compat-17-to-16-junit",
    "pg-compat-16-to-17-junit/pg-compat-results.xml": "pg-compat-16-to-17-junit",
    "docx-junit/docx-results.xml": "docx-junit",
    "v0344-scheduler-junit/v0344-scheduler.xml": "v0344-scheduler-junit",
    "v0344-sqlite-lease-junit/v0344-sqlite-lease.xml": "v0344-sqlite-lease-junit",
    "v0344-outbox-junit/v0344-outbox.xml": "v0344-outbox-junit",
    "v0344-faults-junit/v0344-faults.xml": "v0344-faults-junit",
    "v0344-archive-junit/v0344-archive.xml": "v0344-archive-junit",
    "v0344-migration-junit/v0344-migration.xml": "v0344-migration-junit",
    "v0344-api-junit/v0344-api.xml": "v0344-api-junit",
    "v0344-smoke-junit/v0344-smoke.xml": "v0344-smoke-junit",
    "postgres-reliability-junit/postgres-reliability.xml": "postgres-reliability-junit",
}

NON_SUCCESS_CONCLUSIONS = frozenset({
    "skipped", "cancelled", "canceled", "failure", "timed_out", "neutral",
    "action_required", "stale", "startup_failure", "null", "none", "",
})


class GitHubEvidenceError(Exception):
    """云端证据获取/解析失败，携带稳定错误分类。"""

    kind: str

    def __init__(self, kind: str, message: str) -> None:
        self.kind = kind
        super().__init__(f"[{kind}] {message}")


def _request(url: str, headers: dict[str, str], timeout: float) -> Any:
    request = urllib.request.Request(url, headers=headers, method="GET")  # noqa: S310
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        raw = response.read()
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GitHubEvidenceError("malformed", f"invalid JSON from {url}: {type(exc).__name__}")


def http_json(url: str, headers: dict[str, str], timeout: float) -> Any:
    """带超时、有限重试与错误分类的只读 JSON GET。"""

    last: GitHubEvidenceError | None = None
    for attempt in range(MAX_RETRIES + 1):
        try:
            return _request(url, headers, timeout)
        except urllib.error.HTTPError as exc:
            code = exc.code
            if code in (401, 403):
                raise GitHubEvidenceError("auth", f"HTTP {code} for {url}")
            if code == 404:
                raise GitHubEvidenceError("not_found", f"HTTP 404 for {url}")
            if code == 429:
                raise GitHubEvidenceError("rate_limited", f"HTTP 429 for {url}")
            if code >= 500:
                last = GitHubEvidenceError("server", f"HTTP {code} for {url}")
            else:
                raise GitHubEvidenceError("malformed", f"HTTP {code} for {url}")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if isinstance(exc, urllib.error.URLError) and isinstance(
                    getattr(exc, "reason", None), TimeoutError):
                last = GitHubEvidenceError("timeout", f"timeout for {url}")
            else:
                last = GitHubEvidenceError("network", f"network error for {url}")
        if attempt < MAX_RETRIES and last is not None and last.kind in (
                "server", "timeout", "network"):
            time.sleep(0.2 * (attempt + 1))
    assert last is not None
    raise last


@dataclass(frozen=True)
class CloudJob:
    name: str
    id: int
    status: str
    conclusion: str

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "id": self.id, "status": self.status,
                "conclusion": self.conclusion}


@dataclass(frozen=True)
class CloudArtifact:
    id: int
    name: str
    run_id: int
    created_at: str
    expired: bool

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "run_id": self.run_id,
                "created_at": self.created_at, "expired": self.expired}


@dataclass(frozen=True)
class CloudEvidence:
    schema: str
    repository: str
    api_url: str
    run_id: str
    run_attempt: int
    workflow_id: int
    workflow_name: str
    workflow_path: str
    head_sha: str
    status: str
    conclusion: str
    jobs: dict[str, CloudJob] = field(default_factory=dict)
    artifacts: dict[str, CloudArtifact] = field(default_factory=dict)
    verified_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "repository": self.repository,
            "api_url": self.api_url,
            "run_id": self.run_id,
            "run_attempt": self.run_attempt,
            "workflow_id": self.workflow_id,
            "workflow_name": self.workflow_name,
            "workflow_path": self.workflow_path,
            "head_sha": self.head_sha,
            "run_status": self.status,
            "run_conclusion": self.conclusion,
            "jobs": {name: job.as_dict() for name, job in self.jobs.items()},
            "artifacts": {name: art.as_dict() for name, art in self.artifacts.items()},
            "verified_at": self.verified_at,
        }


def _headers(token: str) -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "bidcraft-release-evidence",
    }


def _paginate(base: str, get: HttpJson, headers: dict[str, str], timeout: float,
              key: str | None = None) -> list[Any]:
    """读取分页列表；GitHub 对 workflows/jobs/artifacts 返回 ``{key: [...]}``。"""

    items: list[Any] = []
    for page in range(1, MAX_PAGES + 1):
        sep = "&" if "?" in base else "?"
        response = get(f"{base}{sep}per_page=100&page={page}", headers, timeout)
        batch = response
        if isinstance(response, dict):
            if key is None or key not in response:
                raise GitHubEvidenceError(
                    "malformed", f"expected {key or 'list'} from {base}")
            batch = response[key]
        if not isinstance(batch, list):
            raise GitHubEvidenceError("malformed", f"expected list from {base}")
        items.extend(batch)
        if len(batch) < 100:
            return items
    raise GitHubEvidenceError("malformed", f"pagination exceeded {MAX_PAGES} pages for {base}")


def collect_cloud_evidence(
    *, repository: str, run_id: str, token: str, run_attempt: str | int | None = None,
    workflow_path: str = EXPECTED_WORKFLOW_PATH,
    workflow_name: str = EXPECTED_WORKFLOW_NAME,
    api_url: str | None = None, timeout: float = DEFAULT_TIMEOUT,
    get: HttpJson | None = None, verified_at: str = "",
) -> CloudEvidence:
    """从真实 GitHub API 收集 Run / Workflow / Jobs / Artifacts 身份。"""

    if not repository or "/" not in repository:
        raise GitHubEvidenceError("config", "GITHUB_REPOSITORY missing or invalid")
    if not str(run_id).isdigit():
        raise GitHubEvidenceError("config", "GITHUB_RUN_ID missing or invalid")
    if not token:
        raise GitHubEvidenceError("config", "GITHUB_TOKEN missing (cloud evidence requires auth)")
    base = (api_url or os.getenv("GITHUB_API_URL") or DEFAULT_API_URL).rstrip("/")
    get = get or http_json
    headers = _headers(token)
    run = get(f"{base}/repos/{repository}/actions/runs/{run_id}", headers, timeout)
    if not isinstance(run, dict):
        raise GitHubEvidenceError("malformed", "workflow run response is not an object")
    actual_repo = str((run.get("repository") or {}).get("full_name") or "").lower()
    if actual_repo != repository.lower():
        raise GitHubEvidenceError(
            "malformed", f"run belongs to repository {actual_repo or '<unknown>'}, expected {repository}")
    head_sha = str(run.get("head_sha") or "")
    if len(head_sha) != 40 or any(c not in "0123456789abcdefABCDEF" for c in head_sha):
        raise GitHubEvidenceError("malformed", "run head_sha is not a full commit SHA")
    if run_attempt not in (None, "") and str(run.get("run_attempt")) != str(run_attempt):
        raise GitHubEvidenceError("malformed", "run_attempt mismatch")
    workflows = _paginate(
        f"{base}/repos/{repository}/actions/workflows", get, headers, timeout, key="workflows")
    workflow = next(
        (w for w in workflows if isinstance(w, dict)
         and w.get("path") == workflow_path and w.get("name") == workflow_name), None,
    )
    if workflow is None:
        raise GitHubEvidenceError(
            "not_found", f"expected workflow {workflow_name} ({workflow_path}) not in repository")
    if str(run.get("workflow_id")) != str(workflow.get("id")):
        raise GitHubEvidenceError("malformed", "run workflow_id does not match expected workflow")
    jobs_raw = _paginate(
        f"{base}/repos/{repository}/actions/runs/{run_id}/jobs", get, headers, timeout,
        key="jobs")
    jobs: dict[str, CloudJob] = {}
    for item in jobs_raw:
        if not isinstance(item, dict):
            raise GitHubEvidenceError("malformed", "job entry is not an object")
        name = str(item.get("name") or "")
        if name in jobs:
            raise GitHubEvidenceError("malformed", f"duplicate cloud job name: {name}")
        jobs[name] = CloudJob(
            name=name, id=int(item.get("id") or 0), status=str(item.get("status") or ""),
            conclusion=str(item.get("conclusion") or ""),
        )
    artifacts_raw = _paginate(
        f"{base}/repos/{repository}/actions/runs/{run_id}/artifacts", get, headers, timeout,
        key="artifacts")
    artifacts: dict[str, CloudArtifact] = {}
    for item in artifacts_raw:
        if not isinstance(item, dict):
            raise GitHubEvidenceError("malformed", "artifact entry is not an object")
        name = str(item.get("name") or "")
        created = str(item.get("created_at") or "")
        try:
            datetime.fromisoformat(created)
        except ValueError as exc:
            raise GitHubEvidenceError(
                "malformed", f"artifact {name} has invalid created_at: {created}") from exc
        # GitHub REST 把 Run ID 放在 workflow_run.id（无顶层 run_id 字段）。
        workflow_run = item.get("workflow_run") or {}
        artifact_run_id = int(item.get("run_id") or workflow_run.get("id") or 0)
        if not artifact_run_id:
            raise GitHubEvidenceError("malformed", f"artifact {name} has no workflow run id")
        artifact_sha = str(workflow_run.get("head_sha") or "")
        if artifact_sha and artifact_sha.lower() != head_sha.lower():
            raise GitHubEvidenceError(
                "malformed", f"artifact {name} head_sha {artifact_sha} != run head_sha")
        artifacts[name] = CloudArtifact(
            id=int(item.get("id") or 0), name=name,
            run_id=artifact_run_id, created_at=created,
            expired=bool(item.get("expired")),
        )
    return CloudEvidence(
        schema=SCHEMA, repository=repository, api_url=base, run_id=str(run_id),
        run_attempt=int(run.get("run_attempt") or 0),
        workflow_id=int(workflow["id"]), workflow_name=str(workflow.get("name") or ""),
        workflow_path=str(workflow.get("path") or ""), head_sha=head_sha,
        status=str(run.get("status") or ""), conclusion=str(run.get("conclusion") or ""),
        jobs=jobs, artifacts=artifacts, verified_at=verified_at,
    )


def validate_cloud(
    manifest: dict[str, Any], cloud: CloudEvidence, *, required_jobs: tuple[str, ...],
    required_suites: tuple[str, ...],
    junit_artifact: dict[str, str] | None = None,
) -> tuple[list[str], list[str]]:
    """把云端身份与 Manifest 逐项对照；任何不一致都是 FAIL，不允许降级。"""

    errors: list[str] = []
    incomplete: list[str] = []
    declared = manifest.get("cloud_evidence")
    if not isinstance(declared, dict):
        incomplete.append("cloud evidence missing from manifest")
        return errors, incomplete
    if declared.get("schema") != SCHEMA:
        errors.append(f"cloud evidence schema unsupported: {declared.get('schema')}")
    for key in ("repository", "run_id", "run_attempt", "workflow_id", "workflow_path", "head_sha"):
        expected = getattr(cloud, key)
        actual = declared.get(key)
        if key in ("run_id", "workflow_id", "run_attempt"):
            ok = str(actual) == str(expected)
        else:
            ok = str(actual).lower() == str(expected).lower()
        if not ok:
            errors.append(f"manifest cloud {key} != GitHub run {key}: {actual!r} vs {expected!r}")
    release_commit = str(manifest.get("release_commit") or "")
    if not release_commit or not cloud.head_sha.lower().startswith(release_commit.lower()):
        errors.append(
            f"cloud run HEAD SHA {cloud.head_sha} != release commit {release_commit or '<empty>'}")
    for key in ("head_sha", "release_commit_sha", "ci_commit_sha", "tag_sha"):
        value = (manifest.get("git") or {}).get(key)
        if value and not cloud.head_sha.lower().startswith(str(value).lower()):
            errors.append(f"git.{key} {value} != cloud run HEAD SHA {cloud.head_sha}")

    # Required Jobs：按真实 GitHub job name 逐项核对，只接受 success。
    manifest_jobs = manifest.get("ci_jobs") or {}
    for name in required_jobs:
        expected_names = JOB_NAMES.get(name)
        if not expected_names:
            errors.append(f"no canonical cloud job mapping for required job: {name}")
            continue
        found = [cloud.jobs[n] for n in expected_names if n in cloud.jobs]
        if len(found) != len(expected_names):
            missing = [n for n in expected_names if n not in cloud.jobs]
            errors.append(f"cloud required job missing: {name} ({', '.join(missing)})")
        for job in found:
            if job.status != "completed" or job.conclusion != "success":
                errors.append(
                    f"cloud required job not successful: {job.name} "
                    f"(status={job.status}, conclusion={job.conclusion or 'unknown'})")
        entry = manifest_jobs.get(name)
        declared_status = str(
            entry.get("status") if isinstance(entry, dict) else entry).strip().lower()
        if declared_status in ("success", "pass") and any(
                j.conclusion != "success" for j in found):
            errors.append(
                f"manifest ci_jobs claims success for {name} without cloud evidence")

    # 任何已完成的云端 job 的非 success 结论都不允许被“未知 job 名”绕过；
    # 仍在运行中的 job（例如做决策的作业本身）不算失败证据。
    required_names = {n for name in required_jobs for n in JOB_NAMES.get(name, ())}
    for job in cloud.jobs.values():
        if job.name in required_names:
            continue  # 上面已经精确报出
        if job.status != "completed":
            continue
        if job.conclusion != "success":
            errors.append(
                f"cloud job not successful: {job.name} (conclusion={job.conclusion or 'unknown'})")

    mapping = junit_artifact or JUNIT_ARTIFACT
    known_artifacts = set(mapping.values())
    results = manifest.get("test_results") or {}
    for suite in required_suites:
        entry = results.get(suite)
        if not isinstance(entry, dict):
            continue  # validate_tests 已报缺失
        rel = str(entry.get("junit") or "").replace("\\", "/")
        parts = tuple(Path(rel).parts)
        artifact_name = str(entry.get("artifact_name") or "")
        expected_name = mapping.get(rel, "")
        if not expected_name:
            expected_name = next((p for p in parts if p in known_artifacts), "")
        if expected_name and artifact_name != expected_name:
            errors.append(
                f"JUnit {rel} is not linked to cloud artifact {expected_name}: {artifact_name!r}")
        if not artifact_name:
            errors.append(f"required suite has no cloud artifact identity: {suite}")
            continue
        artifact = cloud.artifacts.get(artifact_name)
        if artifact is None:
            errors.append(f"cloud artifact missing for suite {suite}: {artifact_name}")
            continue
        if str(artifact.run_id) != str(cloud.run_id):
            errors.append(
                f"artifact {artifact_name} belongs to run {artifact.run_id}, expected {cloud.run_id}")
        if artifact.expired:
            errors.append(f"artifact expired: {artifact_name} (id={artifact.id})")
        declared_id = entry.get("artifact_id")
        if declared_id is not None and str(declared_id) != str(artifact.id):
            errors.append(
                f"JUnit artifact id mismatch for {suite}: {declared_id} != {artifact.id}")
        if artifact_name not in parts:
            errors.append(
                f"JUnit path {rel} does not come from artifact {artifact_name}")

    # 本地 artifact 条目也必须绑定到本次真实 Run 的 Artifact。
    for item in manifest.get("artifacts") or []:
        if not isinstance(item, dict):
            continue
        rel = str(item.get("path") or "").replace("\\", "/")
        head = next((p for p in Path(rel).parts if p in known_artifacts), "")
        artifact = cloud.artifacts.get(head)
        if artifact is None:
            errors.append(f"local artifact {item.get('name')} has no cloud artifact identity: {rel}")
            continue
        if str(artifact.run_id) != str(cloud.run_id) or artifact.expired:
            errors.append(
                f"artifact {head} not valid for this run: run_id={artifact.run_id}, "
                f"expired={artifact.expired}")
    return errors, incomplete
