#!/usr/bin/env python3
"""Check whether an official Pillow release contains the CVE-2026-137940 fix.

The monitor is intentionally read-only and fail-closed:
- PyPI JSON must report the same latest version as the latest official GitHub Release.
- The GitHub Release tag must resolve to a commit.
- The upstream fix commit must be proven to be an ancestor of that release commit
  via the GitHub compare API; version numbers and release notes alone never count.
- The final production source at the release commit must retain the DIV_I/MOD_I
  INT32_MIN boundary guards (not just a commit in history or a comment).
- PyPI sdist metadata and downloaded sdist bytes must match SHA256 and the sdist's
  production source must retain the same guards; extraction is bounded and safe.
- Any network, rate-limit, missing-data, hash, archive-safety or ancestry ambiguity
  yields ``UNKNOWN`` or an explicit manual-review status, never verified.

This script never modifies project dependencies, lock files, CI gates or reviews.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import http.client
import io
import json
import os
import re
import sys
import tarfile
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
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
RELEASE_SOURCE_PATH = "src/_imagingmath.c"
RELEASE_SOURCE_BLOB_URL = f"https://github.com/{PILLOW_REPO}/blob"

STATUS_NOT_MERGED = "UPSTREAM_FIX_NOT_MERGED"
STATUS_MERGED_NOT_RELEASED = "UPSTREAM_FIX_MERGED_NOT_RELEASED"
STATUS_RELEASE_CANDIDATE = "OFFICIAL_RELEASE_CANDIDATE_FOUND"
STATUS_RELEASE_SOURCE_VERIFIED = "RELEASE_SOURCE_FIX_VERIFIED"
STATUS_PYPI_SDIST_VERIFIED = "PYPI_SDIST_FIX_VERIFIED"
STATUS_RELEASE_FIX_VERIFIED = "OFFICIAL_RELEASE_FIX_VERIFIED"
STATUS_UPGRADE_PENDING = "DEPENDENCY_UPGRADE_PENDING"
STATUS_UPGRADE_VERIFIED = "DEPENDENCY_UPGRADE_VERIFIED"
STATUS_UNKNOWN = "UNKNOWN"

ALL_STATUSES = {
    STATUS_NOT_MERGED,
    STATUS_MERGED_NOT_RELEASED,
    STATUS_RELEASE_CANDIDATE,
    STATUS_RELEASE_SOURCE_VERIFIED,
    STATUS_PYPI_SDIST_VERIFIED,
    STATUS_RELEASE_FIX_VERIFIED,
    STATUS_UPGRADE_PENDING,
    STATUS_UPGRADE_VERIFIED,
    STATUS_UNKNOWN,
}

MANUAL_REVIEW_STATUSES = {
    STATUS_RELEASE_CANDIDATE,
    STATUS_RELEASE_SOURCE_VERIFIED,
    STATUS_PYPI_SDIST_VERIFIED,
    STATUS_UNKNOWN,
}

RECOMMENDED_ACTIONS = {
    STATUS_NOT_MERGED: "等待 Pillow 上游修复提交合并到主分支；不得仅凭版本号或公告判定修复。",
    STATUS_MERGED_NOT_RELEASED: (
        "等待 Pillow 官方正式发行包含修复提交的版本；不得将 main 分支修复视作已发布。"
    ),
    STATUS_RELEASE_CANDIDATE: (
        "已发现官方正式发行但未能完整核验 Release/SDIST 生产源码修复；保持 pip-audit 失败"
        "并人工核验。"
    ),
    STATUS_RELEASE_SOURCE_VERIFIED: (
        "Release 最终生产源码已确认保留修复，但 PyPI sdist 无法证明一致；需负责人人工核验，"
        "不得自动升级依赖。"
    ),
    STATUS_PYPI_SDIST_VERIFIED: (
        "PyPI sdist 源码已确认保留修复，但 Release 最终源码未通过一致核验；需负责人人工核验，"
        "不得自动升级依赖。"
    ),
    STATUS_RELEASE_FIX_VERIFIED: (
        "负责人启动独立 Pillow 依赖升级专项；本监控不自动修改依赖或创建 PR。"
    ),
    STATUS_UPGRADE_PENDING: "依赖升级专项待执行；完成后需重新运行安全审计和 CI。",
    STATUS_UPGRADE_VERIFIED: "依赖升级已通过独立专项验证；保留历史审计证据。",
    STATUS_UNKNOWN: "检查失败或结果未知，按 fail-closed 处理；不得视为漏洞已修复。",
}

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_VERSION_RE = re.compile(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?$")

MAX_SOURCE_BYTES = 2 * 1024 * 1024
MAX_SDIST_DOWNLOAD_BYTES = 128 * 1024 * 1024
MAX_SDIST_MEMBERS = 5000
MAX_SDIST_TOTAL_BYTES = 200 * 1024 * 1024
MAX_SDIST_MEMBER_BYTES = 20 * 1024 * 1024

CANONICAL_DIV_I_PATTERNS = {
    "((P2)==0)?0:((P2)==-1&&(P1)==INT32_MIN)?INT32_MIN:(P1)/(P2)",
    "((P2)==0)?0:((P1)==INT32_MIN&&(P2)==-1)?INT32_MIN:(P1)/(P2)",
}
CANONICAL_MOD_I_PATTERNS = {
    "((P2)==0||(P2)==-1)?0:(P1)%(P2)",
    "((P2)==-1||(P2)==0)?0:(P1)%(P2)",
}


class UpstreamError(RuntimeError):
    """Base error for fail-closed upstream verification failures."""


class UpstreamApiError(UpstreamError):
    """Network/API failure while querying PyPI or GitHub."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class UpstreamDataError(UpstreamError):
    """Upstream returned incomplete, ambiguous or inconsistent data."""


class SdistError(UpstreamError):
    """Safe sdist extraction/validation failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class VerificationResult:
    verified: bool
    reason: str
    div_i_verified: bool = False
    mod_i_verified: bool = False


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


def _validate_sha256(value: Any, context: str) -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise UpstreamDataError(f"{context}: missing or invalid SHA256")
    return value.lower()


def _strip_c_comments(source: str) -> str:
    out: list[str] = []
    i = 0
    length = len(source)
    state = "normal"
    quote = ""
    while i < length:
        char = source[i]
        nxt = source[i + 1] if i + 1 < length else ""
        if state == "normal":
            if char == "/" and nxt == "*":
                state = "block"
                out.append(" ")
                i += 2
            elif char == "/" and nxt == "/":
                state = "line"
                out.append(" ")
                i += 2
            elif char in {'"', "'"}:
                state = "string"
                quote = char
                out.append(char)
                i += 1
            else:
                out.append(char)
                i += 1
        elif state == "block":
            if char == "*" and nxt == "/":
                state = "normal"
                i += 2
            else:
                if char == "\n":
                    out.append("\n")
                i += 1
        elif state == "line":
            if char == "\n":
                state = "normal"
                out.append("\n")
            i += 1
        else:
            out.append(char)
            i += 1
            if char == "\\" and i < length:
                out.append(source[i])
                i += 1
            elif char == quote:
                state = "normal"
    return "".join(out)


def _strip_enclosing_parens(expr: str) -> str:
    while expr.startswith("(") and expr.endswith(")"):
        depth = 0
        enclosed = True
        for index, char in enumerate(expr):
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0 and index != len(expr) - 1:
                    enclosed = False
                    break
                if depth < 0:
                    enclosed = False
                    break
        if not enclosed or depth != 0:
            break
        expr = expr[1:-1]
    return expr


def _extract_macro_definition(text: str, macro_name: str) -> tuple[list[str], str] | None:
    pattern = re.compile(
        rf"^[ \t]*#[ \t]*define[ \t]+{re.escape(macro_name)}[ \t]*\(([^)]*)\)[ \t]*(.+)$",
        re.MULTILINE,
    )
    matches = list(pattern.finditer(text))
    if len(matches) != 1:
        return None
    params = [part.strip() for part in matches[0].group(1).split(",")]
    body = matches[0].group(2).strip()
    if not body:
        return None
    return params, body


def _normalize_macro_body(params: list[str], body: str) -> str | None:
    if len(params) != 3 or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", p) for p in params):
        return None
    compact = re.sub(r"\s+", "", body)
    placeholders = ("P0", "P1", "P2")
    for param, placeholder in sorted(zip(params, placeholders, strict=True), key=lambda p: -len(p[0])):
        compact = re.sub(
            rf"(?<![A-Za-z0-9_]){re.escape(param)}(?![A-Za-z0-9_])",
            placeholder,
            compact,
        )
    return _strip_enclosing_parens(compact)


def verify_release_source_fix(source: str) -> VerificationResult:
    """Verify DIV_I/MOD_I guards in actual production C source, not comments/tests."""
    if not isinstance(source, str) or not source.strip() or "\x00" in source:
        return VerificationResult(False, "source content is empty or malformed")
    if len(source.encode("utf-8", "replace")) > MAX_SOURCE_BYTES:
        return VerificationResult(False, "source content exceeds size limit")
    try:
        text = _strip_c_comments(source)
        text = re.sub(r"\\\r?\n", "", text)
    except (TypeError, ValueError, RecursionError) as exc:
        return VerificationResult(False, f"unable to parse source structure: {exc}")

    div_def = _extract_macro_definition(text, "DIV_I")
    mod_def = _extract_macro_definition(text, "MOD_I")
    if div_def is None:
        return VerificationResult(False, "DIV_I macro definition not found exactly once")
    if mod_def is None:
        return VerificationResult(False, "MOD_I macro definition not found exactly once")

    div_body = _normalize_macro_body(div_def[0], div_def[1])
    mod_body = _normalize_macro_body(mod_def[0], mod_def[1])
    div_ok = div_body in CANONICAL_DIV_I_PATTERNS
    mod_ok = mod_body in CANONICAL_MOD_I_PATTERNS
    if not div_ok:
        return VerificationResult(
            False, "DIV_I INT32_MIN/-1 boundary guard missing or does not match upstream fix", False, mod_ok
        )
    if not mod_ok:
        return VerificationResult(
            False, "MOD_I INT32_MIN%-1 boundary guard missing or does not match upstream fix", True, False
        )

    compact_source = re.sub(r"\s+", "", text)
    div_registered = "BINOP(div_I,DIV_I,INT32)" in compact_source
    mod_registered = "BINOP(mod_I,MOD_I,INT32)" in compact_source
    if not (div_registered and mod_registered):
        return VerificationResult(
            False,
            "DIV_I/MOD_I macro is not registered for INT32 BINOP in production source",
            True,
            True,
        )
    return VerificationResult(
        True,
        "DIV_I and MOD_I upstream INT32_MIN boundary guards verified in production source",
        True,
        True,
    )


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
    tag_obj = _get_mapping(
        http_get(f"{GITHUB_API}/repos/{PILLOW_REPO}/git/tags/{sha}"), "GitHub tag object"
    )
    target = _get_mapping(tag_obj.get("object"), "GitHub tag object target")
    if _get_str(target, "type", "GitHub tag object target") != "commit":
        raise UpstreamDataError("GitHub annotated tag does not resolve to a commit")
    return _validate_sha(target.get("sha"), "GitHub tag object target")


def _compare_contains_base(payload: Any, base_sha: str, context: str) -> bool:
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


def _fetch_release_source(
    http_get: Callable[[str], Any],
    release_commit: str,
) -> tuple[str, str, str]:
    commit_url = f"{GITHUB_API}/repos/{PILLOW_REPO}/commits/{release_commit}"
    commit_payload = _get_mapping(http_get(commit_url), "GitHub release commit response")
    actual_commit = _validate_sha(commit_payload.get("sha"), "GitHub release commit response")
    if actual_commit != release_commit:
        raise UpstreamDataError(
            f"release source commit SHA mismatch: expected {release_commit}, got {actual_commit}"
        )
    contents_url = (
        f"{GITHUB_API}/repos/{PILLOW_REPO}/contents/{RELEASE_SOURCE_PATH}?ref={release_commit}"
    )
    contents = _get_mapping(http_get(contents_url), "GitHub release source response")
    if contents.get("path") != RELEASE_SOURCE_PATH:
        raise UpstreamDataError("GitHub release source path mismatch")
    if contents.get("type") != "file":
        raise UpstreamDataError("GitHub release source entry is not a file")
    encoding = _get_str(contents, "encoding", "GitHub release source response")
    if encoding != "base64":
        raise UpstreamDataError(f"GitHub release source unexpected encoding: {encoding}")
    content = _get_str(contents, "content", "GitHub release source response")
    blob_sha = _validate_sha(contents.get("sha"), "GitHub release source blob SHA")
    try:
        raw = base64.b64decode("".join(content.split()), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise UpstreamDataError(f"GitHub release source base64 decode failed: {exc}") from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise UpstreamDataError(f"GitHub release source UTF-8 decode failed: {exc}") from exc
    return text, hashlib.sha256(raw).hexdigest(), blob_sha


def _extract_sha256_from_file(file_info: dict[str, Any]) -> str:
    digests = file_info.get("digests")
    value = None
    if isinstance(digests, dict):
        value = digests.get("sha256")
    if value is None:
        value = file_info.get("sha256")
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise UpstreamDataError("missing or invalid SHA256 digest")
    return value.lower()


def _normalize_pypi_file(file_info: Any, context: str) -> dict[str, Any]:
    if not isinstance(file_info, dict):
        raise UpstreamDataError(f"{context}: expected object")
    filename = file_info.get("filename")
    if not isinstance(filename, str) or not filename.strip():
        raise UpstreamDataError(f"{context}: missing filename")
    if "/" in filename or "\\" in filename or filename in {".", ".."}:
        raise UpstreamDataError(f"{context}: invalid filename")
    url = file_info.get("url")
    if not isinstance(url, str) or not url.startswith("https://"):
        raise UpstreamDataError(f"{context}: missing or non-HTTPS URL")
    sha256 = _extract_sha256_from_file(file_info)
    upload_time = file_info.get("upload_time_iso_8601") or file_info.get("upload_time")
    if not isinstance(upload_time, str) or not upload_time.strip():
        raise UpstreamDataError(f"{context}: missing upload_time")
    yanked = file_info.get("yanked")
    if not isinstance(yanked, bool):
        raise UpstreamDataError(f"{context}: missing or invalid yanked flag")
    return {
        "filename": filename,
        "sha256": sha256,
        "url": url,
        "upload_time": upload_time,
        "yanked": yanked,
    }


def _parse_pypi_release_files(
    files: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], bool]:
    if not isinstance(files, list) or not files:
        raise UpstreamDataError("PyPI release file list is missing or empty")
    wheels: list[dict[str, Any]] = []
    sdists: list[dict[str, Any]] = []
    errors: list[str] = []
    any_usable = False
    for index, file_info in enumerate(files):
        if not isinstance(file_info, dict):
            errors.append(f"file[{index}]: expected object")
            continue
        packagetype = file_info.get("packagetype")
        if packagetype not in {"sdist", "bdist_wheel"}:
            continue
        try:
            normalized = _normalize_pypi_file(file_info, f"{packagetype}[{index}]")
        except UpstreamDataError as exc:
            errors.append(str(exc))
            continue
        if not normalized["yanked"]:
            any_usable = True
        if packagetype == "sdist":
            sdists.append(normalized)
        else:
            wheels.append(normalized)
    return wheels, sdists, errors, any_usable


def _validate_tar_member_name(name: str) -> tuple[str, ...]:
    if not name or "\x00" in name:
        raise SdistError("SDIST_PATH_UNSAFE", "sdist contains empty or NUL member path")
    if name.startswith(("/", "\\")) or "\\" in name:
        raise SdistError("SDIST_PATH_UNSAFE", f"sdist contains unsafe absolute/backslash path: {name}")
    if re.match(r"^[A-Za-z]:", name):
        raise SdistError("SDIST_PATH_UNSAFE", f"sdist contains drive-letter path: {name}")
    cleaned = name.rstrip("/") if len(name) > 1 else name
    parts = cleaned.split("/")
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise SdistError("SDIST_PATH_UNSAFE", f"sdist contains path traversal: {name}")
    pure_parts = PurePosixPath(name).parts
    if not pure_parts or any(part in {"..", "/"} for part in pure_parts):
        raise SdistError("SDIST_PATH_UNSAFE", f"sdist contains path traversal: {name}")
    return parts


def extract_sdist_source(data: bytes, expected_version: str) -> str:
    """Safely inspect a PyPI sdist tar.gz and return src/_imagingmath.c text."""
    if not isinstance(data, bytes) or not data:
        raise SdistError("SDIST_ARCHIVE_INVALID", "sdist bytes are empty or invalid")
    if len(data) > MAX_SDIST_DOWNLOAD_BYTES:
        raise SdistError("SDIST_TOO_LARGE", "sdist compressed size exceeds limit")
    expected_root = f"pillow-{expected_version}".lower()
    total_size = 0
    targets: list[tarfile.TarInfo] = []
    raw: bytes | None = None
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            members = archive.getmembers()
            if len(members) > MAX_SDIST_MEMBERS:
                raise SdistError(
                    "SDIST_TOO_MANY_FILES",
                    f"sdist member count {len(members)} exceeds limit {MAX_SDIST_MEMBERS}",
                )
            for member in members:
                parts = _validate_tar_member_name(member.name)
                if member.issym() or member.islnk():
                    raise SdistError(
                        "SDIST_LINK_UNSAFE", f"sdist contains link member: {member.name}"
                    )
                if not (member.isfile() or member.isdir()):
                    raise SdistError(
                        "SDIST_UNSAFE_MEMBER",
                        f"sdist contains unsupported member: {member.name}",
                    )
                if parts[0].lower() != expected_root:
                    raise SdistError(
                        "SDIST_ROOT_MISMATCH",
                        f"sdist root {parts[0]!r} does not match pillow-{expected_version}",
                    )
                if member.size < 0:
                    raise SdistError(
                        "SDIST_ARCHIVE_INVALID",
                        f"sdist member has negative size: {member.name}",
                    )
                if member.size > MAX_SDIST_MEMBER_BYTES:
                    raise SdistError(
                        "SDIST_TOO_LARGE",
                        f"sdist member {member.name} size exceeds single-file limit",
                    )
                total_size += member.size
                if total_size > MAX_SDIST_TOTAL_BYTES:
                    raise SdistError(
                        "SDIST_TOO_LARGE",
                        f"sdist total uncompressed size exceeds limit {MAX_SDIST_TOTAL_BYTES}",
                    )
                if (
                    member.isfile()
                    and len(parts) == 3
                    and parts[1] == "src"
                    and parts[2] == "_imagingmath.c"
                ):
                    targets.append(member)
            if not targets:
                raise SdistError("SDIST_SOURCE_MISSING", f"sdist missing {RELEASE_SOURCE_PATH}")
            if len(targets) > 1:
                raise SdistError(
                    "SDIST_SOURCE_AMBIGUOUS",
                    f"sdist has multiple {RELEASE_SOURCE_PATH} files",
                )
            extracted = archive.extractfile(targets[0])
            if extracted is None:
                raise SdistError("SDIST_SOURCE_MISSING", "unable to read sdist production source")
            raw = extracted.read(MAX_SDIST_MEMBER_BYTES + 1)
            if len(raw) > MAX_SDIST_MEMBER_BYTES:
                raise SdistError(
                    "SDIST_TOO_LARGE", "sdist production source exceeds single-file limit"
                )
            if len(raw) != targets[0].size:
                raise SdistError(
                    "SDIST_ARCHIVE_INVALID", "sdist production source size mismatch"
                )
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise SdistError("SDIST_ARCHIVE_INVALID", f"sdist archive error: {exc}") from exc
    if raw is None:
        raise SdistError("SDIST_SOURCE_MISSING", "unable to read sdist production source")
    if b"\x00" in raw:
        raise SdistError("SDIST_SOURCE_INVALID", "sdist production source contains NUL bytes")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SdistError(
            "SDIST_SOURCE_INVALID", f"sdist production source decode failed: {exc}"
        ) from exc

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
        "release_source_sha256": None,
        "release_source_fix_verified": None,
        "release_source_verification_reason": None,
        "pypi_sdist_filename": None,
        "pypi_sdist_sha256_expected": None,
        "pypi_sdist_sha256_actual": None,
        "pypi_sdist_source_fix_verified": None,
        "pypi_sdist_verification_reason": None,
        "pypi_wheel_files": [],
        "distribution_verification_status": None,
        "manual_review_required": False,
        "recommended_action": RECOMMENDED_ACTIONS[STATUS_UNKNOWN],
    }


def _set_unknown(result: dict[str, Any], reason: str) -> None:
    result["verification_status"] = STATUS_UNKNOWN
    result["failure_reason"] = reason
    result["manual_review_required"] = True
    result["recommended_action"] = RECOMMENDED_ACTIONS[STATUS_UNKNOWN]


def _append_url(result: dict[str, Any], url: str) -> None:
    if url not in result["evidence_urls"]:
        result["evidence_urls"].append(url)


def _verify_sdist_distribution(
    result: dict[str, Any],
    http_get_bytes: Callable[[str], bytes] | None,
    release_version: str,
    sdists: list[dict[str, Any]],
    metadata_errors: list[str],
) -> bool:
    """Populate pypi_sdist_* fields; return True only for fully verified sdist."""
    result["pypi_sdist_source_fix_verified"] = False
    if metadata_errors:
        result["distribution_verification_status"] = "METADATA_INVALID"
        result["pypi_sdist_verification_reason"] = "; ".join(metadata_errors[:3])
        return False
    if not sdists:
        result["distribution_verification_status"] = "SDIST_MISSING"
        result["pypi_sdist_verification_reason"] = "PyPI release has no sdist"
        return False
    if len(sdists) != 1:
        result["distribution_verification_status"] = "METADATA_INVALID"
        result["pypi_sdist_verification_reason"] = (
            f"expected exactly one sdist, found {len(sdists)}"
        )
        return False
    sdist = sdists[0]
    result["pypi_sdist_filename"] = sdist["filename"]
    result["pypi_sdist_sha256_expected"] = sdist["sha256"]
    _append_url(result, sdist["url"])
    if sdist["yanked"]:
        result["distribution_verification_status"] = "SDIST_YANKED"
        result["pypi_sdist_verification_reason"] = "PyPI sdist is marked yanked"
        return False
    if not sdist["filename"].endswith(".tar.gz"):
        result["distribution_verification_status"] = "UNSUPPORTED_SDIST_FORMAT"
        result["pypi_sdist_verification_reason"] = "sdist is not a .tar.gz archive"
        return False
    if http_get_bytes is None:
        result["distribution_verification_status"] = "SDIST_DOWNLOAD_FAILED"
        result["pypi_sdist_verification_reason"] = "byte downloader is not configured"
        return False
    try:
        data = http_get_bytes(sdist["url"])
    except UpstreamError as exc:
        result["distribution_verification_status"] = "SDIST_DOWNLOAD_FAILED"
        result["pypi_sdist_verification_reason"] = str(exc)
        return False
    actual_sha256 = hashlib.sha256(data).hexdigest()
    result["pypi_sdist_sha256_actual"] = actual_sha256
    if actual_sha256 != sdist["sha256"]:
        result["distribution_verification_status"] = "SDIST_HASH_MISMATCH"
        result["pypi_sdist_verification_reason"] = (
            f"sdist SHA256 mismatch: expected {sdist['sha256']}, got {actual_sha256}"
        )
        return False
    try:
        source = extract_sdist_source(data, release_version)
    except SdistError as exc:
        result["distribution_verification_status"] = exc.code
        result["pypi_sdist_verification_reason"] = str(exc)
        return False
    verification = verify_release_source_fix(source)
    result["pypi_sdist_source_fix_verified"] = verification.verified
    result["pypi_sdist_verification_reason"] = verification.reason
    if verification.verified:
        result["distribution_verification_status"] = "VERIFIED"
        return True
    result["distribution_verification_status"] = "SDIST_SOURCE_FIX_NOT_VERIFIED"
    return False


def _populate_result(
    result: dict[str, Any],
    http_get: Callable[[str], Any],
    http_get_bytes: Callable[[str], bytes] | None,
) -> None:
    pypi = _get_mapping(http_get(PYPI_URL), "PyPI response")
    info = _get_mapping(pypi.get("info"), "PyPI info")
    latest_pypi = _get_str(info, "version", "PyPI info")
    result["latest_pypi_version"] = latest_pypi
    releases = _get_mapping(pypi.get("releases"), "PyPI releases")
    files = releases.get(latest_pypi)
    if not isinstance(files, list) or not files:
        result["pypi_release_available"] = False
        raise UpstreamDataError(f"PyPI releases missing version {latest_pypi}")
    wheels, sdists, metadata_errors, any_usable = _parse_pypi_release_files(files)
    result["pypi_release_available"] = any_usable
    result["pypi_wheel_files"] = wheels
    _append_url(result, f"{PYPI_PROJECT_URL}{latest_pypi}/")
    if metadata_errors:
        result["pypi_sdist_verification_reason"] = "; ".join(metadata_errors[:3])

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
        "?per_page=1"
    )
    release_compare = http_get(release_compare_url)
    fix_in_release = _compare_contains_base(
        release_compare, UPSTREAM_FIX_COMMIT, "GitHub compare (fix → release)"
    )
    result["fix_commit_in_release_history"] = fix_in_release

    main_compare_url = (
        f"{GITHUB_API}/repos/{PILLOW_REPO}/compare/{UPSTREAM_FIX_COMMIT}...main?per_page=1"
    )
    main_compare = http_get(main_compare_url)
    fix_in_main = _compare_contains_base(
        main_compare, UPSTREAM_FIX_COMMIT, "GitHub compare (fix → main)"
    )
    result["fix_commit_in_main"] = fix_in_main

    release_source, release_source_sha256, _blob_sha = _fetch_release_source(
        http_get, release_commit
    )
    result["release_source_sha256"] = release_source_sha256
    release_source_result = verify_release_source_fix(release_source)
    result["release_source_fix_verified"] = release_source_result.verified
    result["release_source_verification_reason"] = release_source_result.reason
    _append_url(result, f"{RELEASE_SOURCE_BLOB_URL}/{release_commit}/{RELEASE_SOURCE_PATH}")

    sdist_verified = _verify_sdist_distribution(
        result,
        http_get_bytes,
        release_version,
        sdists,
        metadata_errors,
    )

    if fix_in_release:
        if release_source_result.verified and sdist_verified:
            status = STATUS_RELEASE_FIX_VERIFIED
        elif release_source_result.verified:
            status = STATUS_RELEASE_SOURCE_VERIFIED
        elif sdist_verified:
            status = STATUS_PYPI_SDIST_VERIFIED
        else:
            status = STATUS_UNKNOWN
            result["failure_reason"] = (
                "fix commit ancestry is true, but release source and PyPI sdist "
                "verification both failed"
            )
    elif _version_key(release_version) > _version_key(AFFECTED_MAX_RELEASE):
        status = STATUS_RELEASE_CANDIDATE
    elif fix_in_main:
        status = STATUS_MERGED_NOT_RELEASED
    else:
        status = STATUS_NOT_MERGED
    result["verification_status"] = status
    result["manual_review_required"] = status in MANUAL_REVIEW_STATUSES
    result["recommended_action"] = RECOMMENDED_ACTIONS[status]


def verify_pillow_upstream_fix(
    http_get: Callable[[str], Any],
    current_project_version: str | None,
    *,
    checked_at: str | None = None,
    http_get_bytes: Callable[[str], bytes] | None = None,
) -> dict[str, Any]:
    """Return a fail-closed upstream fix verification record."""
    result = _base_result(current_project_version, checked_at or utc_now())
    try:
        if not current_project_version:
            raise UpstreamDataError("unable to determine current project Pillow version")
        _populate_result(result, http_get, http_get_bytes)
    except UpstreamError as exc:
        _set_unknown(result, str(exc))
    except (KeyError, TypeError, ValueError) as exc:
        _set_unknown(result, f"invalid upstream data: {exc}")
    return result


def _build_headers(url: str, token: str | None) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json" if "api.github.com" in url else "application/json",
        "User-Agent": "bidcraft-pillow-upstream-monitor",
    }
    if token and "api.github.com" in url:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def http_get_json(url: str, *, token: str | None = None, timeout: float = 30.0) -> Any:
    request = urllib.request.Request(url, headers=_build_headers(url, token))
    raw = b""
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
            last_error = None
            break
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
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            last_error = exc
            if attempt == 0:
                continue
    if last_error is not None:
        raise UpstreamApiError(f"request failed for {url}: {last_error}") from last_error
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpstreamApiError(f"invalid JSON response from {url}: {exc}") from exc


def http_get_bytes(
    url: str,
    *,
    token: str | None = None,
    timeout: float = 30.0,
    max_bytes: int = MAX_SDIST_DOWNLOAD_BYTES,
) -> bytes:
    if not isinstance(url, str) or not url.startswith("https://"):
        raise UpstreamDataError(f"download URL must use HTTPS: {url!r}")
    request = urllib.request.Request(url, headers=_build_headers(url, token))
    data = b""
    last_error: Exception | None = None
    for attempt in range(2):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                data = response.read(max_bytes + 1)
            last_error = None
            break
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
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            last_error = exc
            if attempt == 0:
                continue
    if last_error is not None:
        raise UpstreamApiError(f"download failed for {url}: {last_error}") from last_error
    if len(data) > max_bytes:
        raise UpstreamApiError(f"download exceeds size limit of {max_bytes} bytes for {url}")
    return data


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
    parser.add_argument("--timeout", type=float, default=30.0, help="HTTP timeout in seconds")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    project_root = Path(args.project_root).resolve()
    checked_at = utc_now()
    current_version: str | None = None
    token = os.environ.get("GITHUB_TOKEN")
    try:
        current_version = read_locked_pillow_version(project_root)
        record = verify_pillow_upstream_fix(
            lambda url: http_get_json(url, token=token, timeout=args.timeout),
            current_version,
            checked_at=checked_at,
            http_get_bytes=lambda url: http_get_bytes(url, timeout=args.timeout),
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
        f"release_source_fixed={record['release_source_fix_verified']} "
        f"sdist_fixed={record['pypi_sdist_source_fix_verified']} "
        f"distribution={record['distribution_verification_status']} "
        f"failure_reason={record['failure_reason'] or '-'}"
    )
    return 0 if record["verification_status"] != STATUS_UNKNOWN else 2


if __name__ == "__main__":
    sys.exit(main())
