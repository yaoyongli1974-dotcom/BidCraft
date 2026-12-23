"""Offline tests for the Pillow upstream fix monitor (no live network)."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "security" / "check_pillow_upstream_fix.py"


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("check_pillow_upstream_fix", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


mod = _load_module()

FIX = mod.UPSTREAM_FIX_COMMIT
RELEASE_SHA = "a" * 40
OTHER_SHA = "b" * 40
MISSING_SHA = "c" * 40
BLOB_SHA = "d" * 40
CHECKED_AT = "2026-12-23T16:00:00Z"

REQUIRED_FIELDS = {
    "checked_at",
    "current_project_version",
    "latest_pypi_version",
    "candidate_release_version",
    "release_tag",
    "release_commit",
    "upstream_fix_commit",
    "fix_commit_in_release_history",
    "pypi_release_available",
    "verification_status",
    "evidence_urls",
    "failure_reason",
    "release_source_sha256",
    "release_source_fix_verified",
    "release_source_verification_reason",
    "pypi_sdist_filename",
    "pypi_sdist_sha256_expected",
    "pypi_sdist_sha256_actual",
    "pypi_sdist_source_fix_verified",
    "pypi_sdist_verification_reason",
    "pypi_wheel_files",
    "distribution_verification_status",
    "manual_review_required",
}

FIXED_SOURCE = (
    "#define DIV_I(type, v1, v2) \\\n"
    "    ((v2) == 0) ? 0 : ((v2) == -1 && (v1) == INT32_MIN) ? INT32_MIN : (v1) / (v2)\n"
    "#define MOD_I(type, v1, v2) ((v2) == 0 || (v2) == -1) ? 0 : (v1) % (v2)\n"
    "BINOP(div_I, DIV_I, INT32)\n"
    "BINOP(mod_I, MOD_I, INT32)\n"
)
UNPATCHED_SOURCE = (
    "#define DIV_I(type, v1, v2) ((v2) != 0) ? (v1) / (v2) : 0\n"
    "#define MOD_I(type, v1, v2) ((v2) != 0) ? (v1) % (v2) : 0\n"
    "BINOP(div_I, DIV_I, INT32)\n"
    "BINOP(mod_I, MOD_I, INT32)\n"
)
COMMENT_ONLY_SOURCE = (
    "/*\n"
    "#define DIV_I(type, v1, v2) \\\n"
    "    ((v2) == 0) ? 0 : ((v2) == -1 && (v1) == INT32_MIN) ? INT32_MIN : (v1) / (v2)\n"
    "#define MOD_I(type, v1, v2) ((v2) == 0 || (v2) == -1) ? 0 : (v1) % (v2)\n"
    "*/\n"
    "#define DIV_I(type, v1, v2) ((v2) != 0) ? (v1) / (v2) : 0\n"
    "#define MOD_I(type, v1, v2) ((v2) != 0) ? (v1) % (v2) : 0\n"
    "BINOP(div_I, DIV_I, INT32)\n"
    "BINOP(mod_I, MOD_I, INT32)\n"
)
DIV_FIXED_SOURCE = (
    "#define DIV_I(type, v1, v2) \\\n"
    "    ((v2) == 0) ? 0 : ((v2) == -1 && (v1) == INT32_MIN) ? INT32_MIN : (v1) / (v2)\n"
    "#define MOD_I(type, v1, v2) ((v2) != 0) ? (v1) % (v2) : 0\n"
    "BINOP(div_I, DIV_I, INT32)\n"
    "BINOP(mod_I, MOD_I, INT32)\n"
)
MOD_FIXED_SOURCE = (
    "#define DIV_I(type, v1, v2) ((v2) != 0) ? (v1) / (v2) : 0\n"
    "#define MOD_I(type, v1, v2) ((v2) == 0 || (v2) == -1) ? 0 : (v1) % (v2)\n"
    "BINOP(div_I, DIV_I, INT32)\n"
    "BINOP(mod_I, MOD_I, INT32)\n"
)


class FakeHttp:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    def __call__(self, url: str) -> Any:
        self.calls.append(url)
        if url not in self.responses:
            raise AssertionError(f"unexpected URL requested: {url}")
        response = self.responses[url]
        if isinstance(response, Exception):
            raise response
        return response


class FakeBytes:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    def __call__(self, url: str) -> Any:
        self.calls.append(url)
        if url not in self.responses:
            raise AssertionError(f"unexpected download URL requested: {url}")
        response = self.responses[url]
        if isinstance(response, Exception):
            raise response
        return response


def _urls(tag: str, release_sha: str = RELEASE_SHA) -> dict[str, str]:
    return {
        "pypi": mod.PYPI_URL,
        "release": f"{mod.GITHUB_API}/repos/{mod.PILLOW_REPO}/releases/latest",
        "tag_ref": f"{mod.GITHUB_API}/repos/{mod.PILLOW_REPO}/git/ref/tags/{tag}",
        "tag_object": f"{mod.GITHUB_API}/repos/{mod.PILLOW_REPO}/git/tags/{MISSING_SHA}",
        "release_compare": (
            f"{mod.GITHUB_API}/repos/{mod.PILLOW_REPO}/compare/{FIX}...{release_sha}?per_page=1"
        ),
        "main_compare": (
            f"{mod.GITHUB_API}/repos/{mod.PILLOW_REPO}/compare/{FIX}...main?per_page=1"
        ),
        "release_commit": f"{mod.GITHUB_API}/repos/{mod.PILLOW_REPO}/commits/{release_sha}",
        "contents_file": (
            f"{mod.GITHUB_API}/repos/{mod.PILLOW_REPO}/contents/"
            f"src/_imagingmath.c?ref={release_sha}"
        ),
    }


def _compare(status: str, merge_base: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"status": status}
    if merge_base is not None:
        payload["merge_base_commit"] = {"sha": merge_base}
    return payload


def _make_tar_gz(entries: list[tuple[Any, bytes | None]]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name_or_info, data in entries:
            if isinstance(name_or_info, tarfile.TarInfo):
                info = name_or_info
            else:
                info = tarfile.TarInfo(name_or_info)
            if data is not None:
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
            else:
                archive.addfile(info)
    return buffer.getvalue()


def _make_sdist(
    version: str,
    source: str | None = UNPATCHED_SOURCE,
    *,
    extra_files: dict[str, str] | None = None,
    include_target: bool = True,
) -> bytes:
    entries: list[tuple[Any, bytes | None]] = []
    if include_target and source is not None:
        entries.append((f"pillow-{version}/src/_imagingmath.c", source.encode("utf-8")))
    for relative_path, content in (extra_files or {}).items():
        entries.append((f"pillow-{version}/{relative_path}", content.encode("utf-8")))
    if not entries:
        entries.append((f"pillow-{version}/README.txt", b"placeholder\n"))
    return _make_tar_gz(entries)


def _sdist_file_entry(
    version: str,
    data: bytes,
    *,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "filename": f"pillow-{version}.tar.gz",
        "packagetype": "sdist",
        "digests": {"sha256": hashlib.sha256(data).hexdigest()},
        "url": f"https://files.pythonhosted.org/packages/pillow-{version}.tar.gz",
        "upload_time_iso_8601": "2026-12-23T00:00:00Z",
        "yanked": False,
    }
    if overrides:
        entry.update(overrides)
    return entry


def _responses(
    *,
    pypi_version: str = "13.0.0",
    release_tag: str | None = None,
    release_sha: str = RELEASE_SHA,
    tag_object_type: str = "commit",
    release_compare: dict[str, Any] | None = None,
    main_compare: dict[str, Any] | None = None,
    release_source: str = UNPATCHED_SOURCE,
    sdist_source: str = UNPATCHED_SOURCE,
    sdist_bytes: bytes | None = None,
    include_sdist: bool = True,
    sdist_overrides: dict[str, Any] | None = None,
    sdist_extra_files: dict[str, str] | None = None,
    include_target: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    tag = release_tag if release_tag is not None else pypi_version
    urls = _urls(tag, release_sha)
    tag_object: dict[str, Any] = {
        "type": "commit" if tag_object_type == "commit" else "tag",
        "sha": release_sha if tag_object_type == "commit" else MISSING_SHA,
    }
    files: list[dict[str, Any]] = [
        {
            "filename": f"pillow-{pypi_version}-cp313-cp313-manylinux_2_28_x86_64.whl",
            "packagetype": "bdist_wheel",
            "digests": {"sha256": "e" * 64},
            "url": f"https://files.pythonhosted.org/packages/wheels/pillow-{pypi_version}.whl",
            "upload_time_iso_8601": "2026-12-23T00:00:00Z",
            "yanked": False,
        }
    ]
    byte_responses: dict[str, Any] = {}
    if include_sdist:
        data = (
            sdist_bytes
            if sdist_bytes is not None
            else _make_sdist(
                pypi_version,
                sdist_source,
                extra_files=sdist_extra_files,
                include_target=include_target,
            )
        )
        sdist_entry = _sdist_file_entry(pypi_version, data, overrides=sdist_overrides)
        files.append(sdist_entry)
        byte_responses[sdist_entry["url"]] = data

    responses: dict[str, Any] = {
        urls["pypi"]: {"info": {"version": pypi_version}, "releases": {pypi_version: files}},
        urls["release"]: {
            "tag_name": tag,
            "draft": False,
            "prerelease": False,
            "html_url": f"{mod.RELEASES_URL}/tag/{tag}",
        },
        urls["tag_ref"]: {"ref": f"refs/tags/{tag}", "object": tag_object},
        urls["release_compare"]: release_compare
        if release_compare is not None
        else _compare("behind", OTHER_SHA),
        urls["main_compare"]: main_compare
        if main_compare is not None
        else _compare("ahead", FIX),
        urls["release_commit"]: {"sha": release_sha},
        urls["contents_file"]: {
            "path": "src/_imagingmath.c",
            "type": "file",
            "encoding": "base64",
            "content": base64.b64encode(release_source.encode("utf-8")).decode("ascii"),
            "sha": BLOB_SHA,
        },
    }
    if tag_object_type == "tag":
        responses[urls["tag_object"]] = {"object": {"type": "commit", "sha": release_sha}}
    return responses, byte_responses


def _verified_responses(**overrides: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    params: dict[str, Any] = {
        "pypi_version": "13.0.1",
        "release_compare": _compare("ahead", FIX),
        "main_compare": _compare("ahead", FIX),
        "release_source": FIXED_SOURCE,
        "sdist_source": FIXED_SOURCE,
    }
    params.update(overrides)
    return _responses(**params)


def _check(
    responses: dict[str, Any],
    byte_responses: dict[str, Any],
    *,
    current_version: str = "13.0.0",
) -> dict[str, Any]:
    record = mod.verify_pillow_upstream_fix(
        FakeHttp(responses),
        current_version,
        checked_at=CHECKED_AT,
        http_get_bytes=FakeBytes(byte_responses),
    )
    assert REQUIRED_FIELDS.issubset(record)
    assert record["verification_status"] in mod.ALL_STATUSES
    return record


# --- Existing / core status scenarios -------------------------------------------------


def test_upstream_fix_not_merged() -> None:
    responses, byte_responses = _responses(
        release_compare=_compare("behind", OTHER_SHA),
        main_compare=_compare("behind", OTHER_SHA),
    )
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_NOT_MERGED
    assert record["fix_commit_in_release_history"] is False
    assert record["fix_commit_in_main"] is False
    assert record["release_source_fix_verified"] is False
    assert record["failure_reason"] is None


def test_upstream_fix_merged_but_not_released() -> None:
    responses, byte_responses = _responses(
        release_compare=_compare("behind", OTHER_SHA),
        main_compare=_compare("ahead", FIX),
    )
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_MERGED_NOT_RELEASED
    assert record["latest_pypi_version"] == "13.0.0"
    assert record["release_tag"] == "13.0.0"
    assert record["release_commit"] == RELEASE_SHA
    assert record["fix_commit_in_release_history"] is False
    assert record["fix_commit_in_main"] is True
    assert record["pypi_release_available"] is True
    assert record["release_source_sha256"] == hashlib.sha256(
        UNPATCHED_SOURCE.encode("utf-8")
    ).hexdigest()


def test_official_release_published_without_fix_in_history() -> None:
    responses, byte_responses = _responses(
        pypi_version="13.0.1",
        release_compare=_compare("diverged", OTHER_SHA),
        main_compare=_compare("ahead", FIX),
        release_source=UNPATCHED_SOURCE,
        sdist_source=UNPATCHED_SOURCE,
    )
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_RELEASE_CANDIDATE
    assert record["fix_commit_in_release_history"] is False
    assert record["verification_status"] != mod.STATUS_RELEASE_FIX_VERIFIED
    assert record["manual_review_required"] is True


def test_official_release_fix_verified_with_annotated_tag() -> None:
    responses, byte_responses = _verified_responses(tag_object_type="tag")
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_RELEASE_FIX_VERIFIED
    assert record["release_tag"] == "13.0.1"
    assert record["release_commit"] == RELEASE_SHA
    assert record["fix_commit_in_release_history"] is True
    assert record["release_source_fix_verified"] is True
    assert record["pypi_sdist_source_fix_verified"] is True
    assert record["distribution_verification_status"] == "VERIFIED"
    assert record["pypi_sdist_sha256_expected"] == record["pypi_sdist_sha256_actual"]
    assert record["manual_review_required"] is False
    assert record["failure_reason"] is None
    assert "依赖升级" in record["recommended_action"]


def test_pypi_version_exists_but_github_tag_missing() -> None:
    responses, byte_responses = _responses(pypi_version="13.0.1")
    urls = _urls("13.0.1")
    responses[urls["tag_ref"]] = mod.UpstreamApiError("HTTP 404 for tag ref", status=404)
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_UNKNOWN
    assert "404" in record["failure_reason"]


def test_github_api_timeout_is_unknown() -> None:
    responses, byte_responses = _responses()
    urls = _urls("13.0.0")
    responses[urls["release"]] = mod.UpstreamApiError("request failed: timed out")
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_UNKNOWN
    assert "timed out" in record["failure_reason"]


def test_pypi_api_timeout_is_unknown() -> None:
    responses, byte_responses = _responses()
    responses[mod.PYPI_URL] = mod.UpstreamApiError("request failed: timed out")
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_UNKNOWN
    assert "timed out" in record["failure_reason"]


def test_github_api_rate_limit_is_unknown() -> None:
    responses, byte_responses = _responses()
    urls = _urls("13.0.0")
    responses[urls["release"]] = mod.UpstreamApiError(
        "HTTP 403: API rate limit exceeded", status=403
    )
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_UNKNOWN
    assert "403" in record["failure_reason"]
    assert "rate limit" in record["failure_reason"]


def test_release_tag_cannot_resolve_or_parse() -> None:
    responses, byte_responses = _responses(tag_object_type="tag")
    urls = _urls("13.0.0")
    responses[urls["tag_ref"]] = {
        "ref": "refs/tags/13.0.0",
        "object": {"type": "tag", "sha": "not-a-valid-sha"},
    }
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_UNKNOWN
    assert "commit SHA" in record["failure_reason"]


def test_missing_or_malformed_upstream_payload_is_unknown() -> None:
    responses, byte_responses = _responses()
    responses[mod.PYPI_URL] = {"info": {}, "releases": {}}
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_UNKNOWN
    assert "version" in record["failure_reason"]


def test_higher_version_without_confirmed_fix_commit_is_unknown() -> None:
    responses, byte_responses = _responses(
        pypi_version="13.0.2",
        release_compare=_compare("ahead"),  # missing merge_base_commit: cannot prove ancestry
    )
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_UNKNOWN
    assert record["verification_status"] != mod.STATUS_RELEASE_FIX_VERIFIED
    assert record["fix_commit_in_release_history"] is None
    assert "merge_base_commit" in record["failure_reason"]


def test_ancestry_merge_base_must_match_fix_commit() -> None:
    responses, byte_responses = _responses(
        pypi_version="13.0.2",
        release_compare=_compare("ahead", OTHER_SHA),
    )
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_UNKNOWN
    assert "ancestry proof" in record["failure_reason"]


def test_release_and_pypi_information_mismatch_is_unknown() -> None:
    responses, byte_responses = _responses(pypi_version="13.0.1", release_tag="13.0.2")
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_UNKNOWN
    assert "does not match PyPI" in record["failure_reason"]


def test_cli_writes_report_and_returns_nonzero_for_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    responses, byte_responses = _responses(
        release_compare=_compare("behind", OTHER_SHA),
        main_compare=_compare("ahead", FIX),
    )

    def fake_http_get_json(url: str, *, token: str | None = None, timeout: float = 20.0) -> Any:
        return FakeHttp(responses)(url)

    def fake_http_get_bytes(url: str, *, timeout: float = 20.0) -> Any:
        return FakeBytes(byte_responses)(url)

    monkeypatch.setattr(mod, "http_get_json", fake_http_get_json)
    monkeypatch.setattr(mod, "http_get_bytes", fake_http_get_bytes)
    output = tmp_path / "status.json"
    exit_code = mod.main(
        ["--project-root", str(PROJECT_ROOT), "--output", str(output), "--timeout", "1"]
    )
    assert exit_code == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["verification_status"] == mod.STATUS_MERGED_NOT_RELEASED
    assert payload["current_project_version"] == "13.0.0"
    assert payload["checked_at"].endswith("Z")
    assert payload["pypi_sdist_source_fix_verified"] is False

    responses[mod.PYPI_URL] = mod.UpstreamApiError("HTTP 503 unavailable", status=503)
    output2 = tmp_path / "status-unknown.json"
    exit_code2 = mod.main(
        ["--project-root", str(PROJECT_ROOT), "--output", str(output2), "--timeout", "1"]
    )
    assert exit_code2 == 2
    payload2 = json.loads(output2.read_text(encoding="utf-8"))
    assert payload2["verification_status"] == mod.STATUS_UNKNOWN
    assert payload2["failure_reason"]


# --- Release production source verification -------------------------------------------


def test_verify_release_source_fix_accepts_fixed_guard() -> None:
    result = mod.verify_release_source_fix(FIXED_SOURCE)
    assert result.verified is True
    assert result.div_i_verified is True
    assert result.mod_i_verified is True


def test_ancestry_verified_but_release_source_reverted_is_rejected() -> None:
    responses, byte_responses = _verified_responses(
        release_source=UNPATCHED_SOURCE,
        sdist_source=UNPATCHED_SOURCE,
    )
    record = _check(responses, byte_responses)
    assert record["fix_commit_in_release_history"] is True
    assert record["release_source_fix_verified"] is False
    assert record["pypi_sdist_source_fix_verified"] is False
    assert record["verification_status"] == mod.STATUS_UNKNOWN
    assert record["verification_status"] != mod.STATUS_RELEASE_FIX_VERIFIED
    assert record["manual_review_required"] is True


def test_comment_only_fix_is_rejected() -> None:
    result = mod.verify_release_source_fix(COMMENT_ONLY_SOURCE)
    assert result.verified is False
    assert "DIV_I" in result.reason or "boundary" in result.reason


def test_test_file_only_fix_is_rejected_in_sdist() -> None:
    responses, byte_responses = _verified_responses(
        sdist_source=UNPATCHED_SOURCE,
        sdist_extra_files={"Tests/test_imagemath_lambda_eval.py": FIXED_SOURCE},
    )
    record = _check(responses, byte_responses)
    assert record["release_source_fix_verified"] is True
    assert record["pypi_sdist_source_fix_verified"] is False
    assert record["distribution_verification_status"] == "SDIST_SOURCE_FIX_NOT_VERIFIED"
    assert record["verification_status"] == mod.STATUS_RELEASE_SOURCE_VERIFIED
    assert record["verification_status"] != mod.STATUS_RELEASE_FIX_VERIFIED
    assert record["manual_review_required"] is True


def test_div_fixed_but_mod_unfixed_is_rejected() -> None:
    result = mod.verify_release_source_fix(DIV_FIXED_SOURCE)
    assert result.verified is False
    assert result.div_i_verified is True
    assert result.mod_i_verified is False
    assert "MOD_I" in result.reason


def test_mod_fixed_but_div_unfixed_is_rejected() -> None:
    result = mod.verify_release_source_fix(MOD_FIXED_SOURCE)
    assert result.verified is False
    assert result.div_i_verified is False
    assert result.mod_i_verified is True
    assert "DIV_I" in result.reason


def test_release_source_api_404_is_unknown() -> None:
    responses, byte_responses = _verified_responses()
    urls = _urls("13.0.1")
    responses[urls["contents_file"]] = mod.UpstreamApiError(
        "HTTP 404 for release source", status=404
    )
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_UNKNOWN
    assert "404" in record["failure_reason"]


def test_release_source_commit_sha_mismatch_is_unknown() -> None:
    responses, byte_responses = _verified_responses()
    urls = _urls("13.0.1")
    responses[urls["release_commit"]] = {"sha": OTHER_SHA}
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_UNKNOWN
    assert "SHA mismatch" in record["failure_reason"]


def test_release_source_content_format_invalid_is_unknown() -> None:
    responses, byte_responses = _verified_responses()
    urls = _urls("13.0.1")
    responses[urls["contents_file"]] = {
        "path": "src/_imagingmath.c",
        "type": "file",
        "encoding": "base64",
        "content": "not-valid-base64!!!",
        "sha": BLOB_SHA,
    }
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_UNKNOWN
    assert "base64" in record["failure_reason"]


# --- PyPI sdist verification and safe extraction --------------------------------------


def test_sdist_hash_match_and_source_fixed_verified() -> None:
    responses, byte_responses = _verified_responses()
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_RELEASE_FIX_VERIFIED
    assert record["distribution_verification_status"] == "VERIFIED"
    assert record["pypi_sdist_source_fix_verified"] is True
    assert record["pypi_sdist_sha256_expected"] == record["pypi_sdist_sha256_actual"]
    assert record["pypi_sdist_filename"] == "pillow-13.0.1.tar.gz"
    assert len(record["pypi_wheel_files"]) >= 1


def test_sdist_hash_mismatch_blocks_official_verified() -> None:
    responses, byte_responses = _verified_responses(
        sdist_overrides={"digests": {"sha256": "f" * 64}}
    )
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_RELEASE_SOURCE_VERIFIED
    assert record["distribution_verification_status"] == "SDIST_HASH_MISMATCH"
    assert record["pypi_sdist_sha256_expected"] == "f" * 64
    assert record["pypi_sdist_sha256_actual"] != "f" * 64
    assert record["pypi_sdist_source_fix_verified"] is False
    assert record["manual_review_required"] is True


def test_sdist_source_without_fix_blocks_official_verified() -> None:
    responses, byte_responses = _verified_responses(sdist_source=UNPATCHED_SOURCE)
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_RELEASE_SOURCE_VERIFIED
    assert record["distribution_verification_status"] == "SDIST_SOURCE_FIX_NOT_VERIFIED"
    assert record["pypi_sdist_source_fix_verified"] is False
    assert record["manual_review_required"] is True


def test_sdist_missing_target_source_blocks_official_verified() -> None:
    responses, byte_responses = _verified_responses(include_target=False)
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_RELEASE_SOURCE_VERIFIED
    assert record["distribution_verification_status"] == "SDIST_SOURCE_MISSING"
    assert record["manual_review_required"] is True


def test_sdist_missing_blocks_official_verified() -> None:
    responses, byte_responses = _verified_responses(include_sdist=False)
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_RELEASE_SOURCE_VERIFIED
    assert record["distribution_verification_status"] == "SDIST_MISSING"
    assert record["pypi_sdist_filename"] is None
    assert record["manual_review_required"] is True


def test_sdist_yanked_blocks_official_verified() -> None:
    responses, byte_responses = _verified_responses(sdist_overrides={"yanked": True})
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_RELEASE_SOURCE_VERIFIED
    assert record["distribution_verification_status"] == "SDIST_YANKED"
    assert record["manual_review_required"] is True


def test_sdist_path_traversal_is_rejected() -> None:
    traversal = _make_tar_gz(
        [
            ("pillow-13.0.1/src/_imagingmath.c", FIXED_SOURCE.encode("utf-8")),
            ("../evil.txt", b"evil"),
        ]
    )
    responses, byte_responses = _verified_responses(sdist_bytes=traversal)
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_RELEASE_SOURCE_VERIFIED
    assert record["distribution_verification_status"] == "SDIST_PATH_UNSAFE"
    assert "path traversal" in record["pypi_sdist_verification_reason"]
    assert record["manual_review_required"] is True


def test_sdist_symlink_escape_is_rejected() -> None:
    link = tarfile.TarInfo("pillow-13.0.1/escape")
    link.type = tarfile.SYMTYPE
    link.linkname = "/etc/passwd"
    archive = _make_tar_gz(
        [
            ("pillow-13.0.1/src/_imagingmath.c", FIXED_SOURCE.encode("utf-8")),
            (link, None),
        ]
    )
    responses, byte_responses = _verified_responses(sdist_bytes=archive)
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_RELEASE_SOURCE_VERIFIED
    assert record["distribution_verification_status"] == "SDIST_LINK_UNSAFE"
    assert record["manual_review_required"] is True


def test_sdist_member_count_limit_is_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mod, "MAX_SDIST_MEMBERS", 2)
    archive = _make_tar_gz(
        [
            ("pillow-13.0.1/src/_imagingmath.c", FIXED_SOURCE.encode("utf-8")),
            ("pillow-13.0.1/README.md", b"a"),
            ("pillow-13.0.1/LICENSE", b"b"),
        ]
    )
    responses, byte_responses = _verified_responses(sdist_bytes=archive)
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_RELEASE_SOURCE_VERIFIED
    assert record["distribution_verification_status"] == "SDIST_TOO_MANY_FILES"
    assert record["manual_review_required"] is True


def test_sdist_total_size_limit_is_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mod, "MAX_SDIST_TOTAL_BYTES", 50)
    responses, byte_responses = _verified_responses()
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_RELEASE_SOURCE_VERIFIED
    assert record["distribution_verification_status"] == "SDIST_TOO_LARGE"
    assert record["manual_review_required"] is True


def test_sdist_download_timeout_blocks_verified() -> None:
    responses, byte_responses = _verified_responses()
    sdist_url = "https://files.pythonhosted.org/packages/pillow-13.0.1.tar.gz"
    byte_responses[sdist_url] = mod.UpstreamApiError("download failed: timed out")
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_RELEASE_SOURCE_VERIFIED
    assert record["distribution_verification_status"] == "SDIST_DOWNLOAD_FAILED"
    assert "timed out" in record["pypi_sdist_verification_reason"]
    assert record["manual_review_required"] is True


def test_pypi_file_metadata_missing_blocks_verified() -> None:
    responses, byte_responses = _verified_responses(sdist_overrides={"digests": {}})
    record = _check(responses, byte_responses)
    assert record["verification_status"] == mod.STATUS_RELEASE_SOURCE_VERIFIED
    assert record["distribution_verification_status"] == "METADATA_INVALID"
    assert record["manual_review_required"] is True
