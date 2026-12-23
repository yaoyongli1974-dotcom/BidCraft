#!/usr/bin/env python3
"""Check whether an official Pillow release contains the CVE-2026-137940 fix.

The monitor is intentionally read-only and fail-closed:
- PyPI JSON must report the same latest version as the latest official GitHub Release.
- The GitHub Release tag must resolve to a commit.
- The upstream fix commit must be proven to be an ancestor of that release commit
  via the GitHub compare API; version numbers and release notes alone never count.
- Any network, rate-limit, missing-data or ancestry ambiguity yields ``UNKNOWN``.

This script never modifies project dependencies, lock files, CI gates or reviews.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]

CVE_ID = "CVE-2026-137940"
GHSA_ID = "GHSA-rr9w-vmjp-9cg9"
UPSTREAM_FIX_COMMIT = "f1d7ae17507a9131ee5f7599dd045a6ef4d40e08"
UPSTREAM_FIX_PR = "10641"
AFFECTED_MAX_RELEASE = "13.0.0"

PILLOW_REPO = "python-pillow/Pillow"
GITHUB_API = "https://api.github.com"
PYPI_URL = "https://pypi.org/pypi/Pillow/json"
ADVISORY_URL = f"https://github.com/advisories/{GHSA_ID}"
FIX_PR_URL = f"https://github.com/{PILLOW_REPO}/pull/{UPSTREAM_FIX_PR}"
FIX_COMMIT_URL = f"https://github.com/{PILLOW_REPO}/commit/{UPSTREAM_FIX_COMMIT}"
RELEASES_URL = f"https://github.com/{PILLOW_REPO}/releases"
TAGS_URL = f"https://github.com/{PILLOW_REPO}/tags"
PYPI_PROJECT_URL = "https://pypi.org/project/pillow/"

STATUS_NOT_MERGED = "UPSTREAM_FIX_NOT_MERGED"
STATUS_MERGED_NOT_RELEASED = "UPSTREAM_FIX_MERGED_NOT_RELEASED"
STATUS_RELEASE_CANDIDATE = "OFFICIAL_RELEASE_CANDIDATE_FOUND"
STATUS_RELEASE_FIX_VERIFIED = "OFFICIAL_RELEASE_FIX_VERIFIED"
STATUS_UPGRADE_PENDING = "DEPENDENCY_UPGRADE_PENDING"
STATUS_UPGRADE_VERIFIED = "DEPENDENCY_UPGRADE_VERIFIED"
STATUS_UNKNOWN = "UNKNOWN"

ALL_STATUSES = {
    STATUS_NOT_MERGED,
    STATUS_MERGED_NOT_RELEASED,
    STATUS_RELEASE_CANDIDATE,
    STATUS_RELEASE_FIX_VERIFIED,
    STATUS_UPGRADE_PENDING,
    STATUS_UPGRADE_VERIFIED,
    STATUS_UNKNOWN,
}

RECOMMENDED_ACTIONS = {
    STATUS_NOT_MERGED: "等待 Pillow 上游修复提交合并到主分支；不得仅凭版本号或公告判定修复。",
    STATUS_MERGED_NOT_RELEASED: "等待 Pillow 官方正式发行包含修复提交的版本；不得将 main 分支修复视作已发布。",
    STATUS_RELEASE_CANDIDATE: "已发现官方正式发行但无法确认其包含修复提交；保持 pip-audit 失败并人工核验祖先关系。",
    STATUS_RELEASE_FIX_VERIFIED: "负责人启动独立 Pillow 依赖升级专项；本监控不自动修改依赖或创建 PR。",
    STATUS_UPGRADE_PENDING: "依赖升级专项待执行；完成后需重新运行安全审计和 CI。",
    STATUS_UPGRADE_VERIFIED: "依赖升级已通过独立专项验证；保留历史审计证据。",
    STATUS_UNKNOWN: "检查失败或结果未知，按 fail-closed 处理；不得视为漏洞已修复。",
}

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_VERSION_RE = re.compile(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?$")


class UpstreamError(RuntimeError):
    """Base error for fail-closed upstream verification failures."""


class UpstreamApiError(UpstreamError):
    """Network/API failure while querying PyPI or GitHub."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class UpstreamDataError(UpstreamError):
    """Upstream returned incomplete, ambiguous or inconsistent data."""


def utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def read_locked_pillow_version(project_root: Path) -> str:
    lock_path = project_root / "uv.lock"
    try:
        raw = lock_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise UpstreamDataError(f"unable to read uv.lock: {exc}") from exc
    try:
        data = tomllib.loads(raw)
    except tomllib.TOMLDecodeError as exc:
        raise UpstreamDataError(f"unable to parse uv.lock: {exc}") from exc
    packages = data.get("package")
    if not isinstance(packages, list):
        raise UpstreamDataError("uv.lock has no package list")
    matches = [
        pkg
        for pkg in packages
        if isinstance(pkg, dict) and str(pkg.get("name", "")).lower() == "pillow"
    ]
    if len(matches) != 1:
        raise UpstreamDataError(f"expected exactly one Pillow package in uv.lock, found {len(matches)}")
    version = matches[0].get("version")
    if not isinstance(version, str) or not version.strip():
        raise UpstreamDataError("uv.lock Pillow package has no version")
    return version.strip()


def _version_key(version: str) -> tuple[int, int, int]:
    match = _VERSION_RE.fullmatch(version)
    if not match:
        raise UpstreamDataError(f"unrecognized Pillow version: {version!r}")
    return (int(match.group(1)), int(match.group(2) or 0), int(match.group(3) or 0))


def _get_mapping(value: Any, context: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise UpstreamDataError(f"{context}: expected JSON object")
    return value


def _get_str(mapping: dict[str, Any], key: str, context: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip():
        raise UpstreamDataError(f"{context}: missing or invalid {key!r}")
    return value.strip()


def _normalize_tag_version(tag: str) -> str:
    return tag.removeprefix("v")


def _validate_sha(value: Any, context: str) -> str:
    if not isinstance(value, str) or not _SHA_RE.fullmatch(value):
        raise UpstreamDataError(f"{context}: missing or invalid commit SHA")
    return value


def _resolve_tag_commit(http_get: Callable[[str], Any], tag: str) -> str:
    encoded = urllib.parse.quote(tag, safe="")
    ref_url = f"{GITHUB_API}/repos/{PILLOW_REPO}/git/ref/tags/{encoded}"
    ref_payload = _get_mapping(http_get(ref_url), "GitHub tag ref response")
    expected_ref = f"refs/tags/{tag}"
    if ref_payload.get("ref") != expected_ref:
        raise UpstreamDataError("GitHub tag ref does not match release tag")
    obj = _get_mapping(ref_payload.get("object"), "GitHub tag ref object")
    obj_type = _get_str(obj, "type", "GitHub tag ref object")
    sha = _validate_sha(obj.get("sha"), "GitHub tag ref object")
    if obj_type == "commit":
        return sha
    if obj_type != "tag":
        raise UpstreamDataError(f"GitHub tag ref points to unsupported object type: {obj_type}")
    tag_obj = _get_mapping(http_get(f"{GITHUB_API}/repos/{PILLOW_REPO}/git/tags/{sha}"), "GitHub tag object")
    target = _get_mapping(tag_obj.get("object"), "GitHub tag object target")
    if _get_str(target, "type", "GitHub tag object target") != "commit":
        raise UpstreamDataError("GitHub annotated tag does not resolve to a commit")
    return _validate_sha(target.get("sha"), "GitHub tag object target")


def _compare_contains_base(
    payload: Any,
    base_sha: str,
    context: str,
) -> bool:
    compare = _get_mapping(payload, context)
    status = compare.get("status")
    if status not in {"ahead", "behind", "identical", "diverged"}:
        raise UpstreamDataError(f"{context}: missing or invalid compare status")
    if status in {"ahead", "identical"}:
        merge_base = _get_mapping(compare.get("merge_base_commit"), f"{context} merge_base_commit")
        merge_base_sha = _validate_sha(merge_base.get("sha"), f"{context} merge_base_commit")
        if merge_base_sha != base_sha:
            raise UpstreamDataError(f"{context}: ancestry proof does not match fix commit")
        return True
    return False


def _base_result(project_version: str | None, checked_at: str) -> dict[str, Any]:
    return {
        "checked_at": checked_at,
        "current_project_version": project_version,
        "latest_pypi_version": None,
        "candidate_release_version": None,
        "release_tag": None,
        "release_commit": None,
        "upstream_fix_commit": UPSTREAM_FIX_COMMIT,
        "fix_commit_in_release_history": None,
        "pypi_release_available": None,
        "verification_status": STATUS_UNKNOWN,
        "evidence_urls": [ADVISORY_URL, FIX_PR_URL, FIX_COMMIT_URL, RELEASES_URL, TAGS_URL],
        "failure_reason": None,
        "fix_commit_in_main": None,
        "recommended_action": RECOMMENDED_ACTIONS[STATUS_UNKNOWN],
    }


def _set_unknown(result: dict[str, Any], reason: str) -> None:
    result["verification_status"] = STATUS_UNKNOWN
    result["failure_reason"] = reason
    result["recommended_action"] = RECOMMENDED_ACTIONS[STATUS_UNKNOWN]


def _append_url(result: dict[str, Any], url: str) -> None:
    if url not in result["evidence_urls"]:
        result["evidence_urls"].append(url)


def _populate_result(result: dict[str, Any], http_get: Callable[[str], Any]) -> None:
    pypi = _get_mapping(http_get(PYPI_URL), "PyPI response")
    info = _get_mapping(pypi.get("info"), "PyPI info")
    latest_pypi = _get_str(info, "version", "PyPI info")
    result["latest_pypi_version"] = latest_pypi
    releases = _get_mapping(pypi.get("releases"), "PyPI releases")
    files = releases.get(latest_pypi)
    if not isinstance(files, list):
        raise UpstreamDataError(f"PyPI releases missing version {latest_pypi}")
    usable_files = [
        file_info
        for file_info in files
        if isinstance(file_info, dict)
        and not file_info.get("yanked")
        and isinstance(file_info.get("url"), str)
        and file_info["url"].startswith("https://")
    ]
    result["pypi_release_available"] = bool(usable_files)
    if not usable_files:
        raise UpstreamDataError(f"PyPI release files unavailable for version {latest_pypi}")
    _append_url(result, f"{PYPI_PROJECT_URL}{latest_pypi}/")

    release_url = f"{GITHUB_API}/repos/{PILLOW_REPO}/releases/latest"
    release = _get_mapping(http_get(release_url), "GitHub latest release response")
    if release.get("draft") is True or release.get("prerelease") is True:
        raise UpstreamDataError("GitHub latest release is not an official stable release")
    tag = _get_str(release, "tag_name", "GitHub latest release")
    release_version = _normalize_tag_version(tag)
    if release_version != latest_pypi:
        raise UpstreamDataError(
            f"GitHub latest release {tag!r} does not match PyPI latest version {latest_pypi!r}"
        )
    result["candidate_release_version"] = release_version
    result["release_tag"] = tag
    html_url = release.get("html_url")
    if isinstance(html_url, str) and html_url.startswith("https://"):
        _append_url(result, html_url)
    else:
        _append_url(result, f"{RELEASES_URL}/tag/{tag}")

    release_commit = _resolve_tag_commit(http_get, tag)
    result["release_commit"] = release_commit

    release_compare_url = (
        f"{GITHUB_API}/repos/{PILLOW_REPO}/compare/{UPSTREAM_FIX_COMMIT}...{release_commit}"
    )
    release_compare = http_get(release_compare_url)
    fix_in_release = _compare_contains_base(
        release_compare, UPSTREAM_FIX_COMMIT, "GitHub compare (fix → release)"
    )
    result["fix_commit_in_release_history"] = fix_in_release

    main_compare_url = f"{GITHUB_API}/repos/{PILLOW_REPO}/compare/{UPSTREAM_FIX_COMMIT}...main"
    main_compare = http_get(main_compare_url)
    fix_in_main = _compare_contains_base(main_compare, UPSTREAM_FIX_COMMIT, "GitHub compare (fix → main)")
    result["fix_commit_in_main"] = fix_in_main

    if fix_in_release:
        status = STATUS_RELEASE_FIX_VERIFIED
    elif _version_key(release_version) > _version_key(AFFECTED_MAX_RELEASE):
        status = STATUS_RELEASE_CANDIDATE
    elif fix_in_main:
        status = STATUS_MERGED_NOT_RELEASED
    else:
        status = STATUS_NOT_MERGED
    result["verification_status"] = status
    result["recommended_action"] = RECOMMENDED_ACTIONS[status]


def verify_pillow_upstream_fix(
    http_get: Callable[[str], Any],
    current_project_version: str | None,
    *,
    checked_at: str | None = None,
) -> dict[str, Any]:
    """Return a fail-closed upstream fix verification record."""
    result = _base_result(current_project_version, checked_at or utc_now())
    try:
        if not current_project_version:
            raise UpstreamDataError("unable to determine current project Pillow version")
        _populate_result(result, http_get)
    except UpstreamError as exc:
        _set_unknown(result, str(exc))
    except (KeyError, TypeError, ValueError) as exc:
        _set_unknown(result, f"invalid upstream data: {exc}")
    return result


def http_get_json(url: str, *, token: str | None = None, timeout: float = 20.0) -> Any:
    headers = {
        "Accept": "application/vnd.github+json" if "api.github.com" in url else "application/json",
        "User-Agent": "bidcraft-pillow-upstream-monitor",
    }
    if token and "api.github.com" in url:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:200]
        except (OSError, ValueError):
            detail = ""
        message = f"HTTP {exc.code} for {url}"
        if detail:
            message = f"{message}: {detail}"
        raise UpstreamApiError(message, status=exc.code) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpstreamApiError(f"request failed for {url}: {exc}") from exc
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpstreamApiError(f"invalid JSON response from {url}: {exc}") from exc


def write_status(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f"{path.name}.tmp")
    temp_path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp_path, path)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--project-root",
        default=str(ROOT),
        help="Repository root containing uv.lock (default: repository root)",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="JSON report path (default: <project-root>/artifacts/security/pillow_upstream_status.json)",
    )
    parser.add_argument("--timeout", type=float, default=20.0, help="HTTP timeout in seconds")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    project_root = Path(args.project_root).resolve()
    checked_at = utc_now()
    current_version: str | None = None
    try:
        current_version = read_locked_pillow_version(project_root)
        record = verify_pillow_upstream_fix(
            lambda url: http_get_json(
                url,
                token=os.environ.get("GITHUB_TOKEN"),
                timeout=args.timeout,
            ),
            current_version,
            checked_at=checked_at,
        )
    except UpstreamError as exc:
        record = _base_result(current_version, checked_at)
        _set_unknown(record, str(exc))

    output_path = (
        Path(args.output).resolve()
        if args.output
        else project_root / "artifacts" / "security" / "pillow_upstream_status.json"
    )
    write_status(output_path, record)
    print(
        f"verification_status={record['verification_status']} "
        f"current={record['current_project_version']} "
        f"latest_pypi={record['latest_pypi_version']} "
        f"release_tag={record['release_tag']} "
        f"failure_reason={record['failure_reason'] or '-'}"
    )
    return 0 if record["verification_status"] != STATUS_UNKNOWN else 2


if __name__ == "__main__":
    sys.exit(main())
