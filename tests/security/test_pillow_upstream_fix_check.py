"""Offline tests for the Pillow upstream fix monitor (no live network)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "security" / "check_pillow_upstream_fix.py"


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("check_pillow_upstream_fix", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mod = _load_module()

FIX = mod.UPSTREAM_FIX_COMMIT
RELEASE_SHA = "a" * 40
OTHER_SHA = "b" * 40
MISSING_SHA = "c" * 40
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
}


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


def _urls(tag: str, release_sha: str = RELEASE_SHA) -> dict[str, str]:
    return {
        "pypi": mod.PYPI_URL,
        "release": f"{mod.GITHUB_API}/repos/{mod.PILLOW_REPO}/releases/latest",
        "tag_ref": f"{mod.GITHUB_API}/repos/{mod.PILLOW_REPO}/git/ref/tags/{tag}",
        "tag_object": f"{mod.GITHUB_API}/repos/{mod.PILLOW_REPO}/git/tags/{MISSING_SHA}",
        "release_compare": (
            f"{mod.GITHUB_API}/repos/{mod.PILLOW_REPO}/compare/{FIX}...{release_sha}"
        ),
        "main_compare": f"{mod.GITHUB_API}/repos/{mod.PILLOW_REPO}/compare/{FIX}...main",
    }


def _compare(status: str, merge_base: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"status": status}
    if merge_base is not None:
        payload["merge_base_commit"] = {"sha": merge_base}
    return payload


def _responses(
    *,
    pypi_version: str = "13.0.0",
    release_tag: str | None = None,
    release_sha: str = RELEASE_SHA,
    tag_object_type: str = "commit",
    release_compare: dict[str, Any] | None = None,
    main_compare: dict[str, Any] | None = None,
) -> dict[str, Any]:
    tag = release_tag if release_tag is not None else pypi_version
    urls = _urls(tag, release_sha)
    tag_object: dict[str, Any] = {
        "type": "commit" if tag_object_type == "commit" else "tag",
        "sha": release_sha if tag_object_type == "commit" else MISSING_SHA,
    }
    responses: dict[str, Any] = {
        urls["pypi"]: {
            "info": {"version": pypi_version},
            "releases": {
                pypi_version: [
                    {
                        "url": f"https://files.pythonhosted.org/packages/pillow-{pypi_version}.whl",
                        "yanked": False,
                    }
                ]
            },
        },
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
    }
    if tag_object_type == "tag":
        responses[urls["tag_object"]] = {"object": {"type": "commit", "sha": release_sha}}
    return responses


def _check(
    responses: dict[str, Any],
    *,
    current_version: str = "13.0.0",
) -> dict[str, Any]:
    record = mod.verify_pillow_upstream_fix(
        FakeHttp(responses), current_version, checked_at=CHECKED_AT
    )
    assert REQUIRED_FIELDS.issubset(record)
    assert record["verification_status"] in mod.ALL_STATUSES
    return record


def test_upstream_fix_not_merged() -> None:
    record = _check(
        _responses(
            release_compare=_compare("behind", OTHER_SHA),
            main_compare=_compare("behind", OTHER_SHA),
        )
    )
    assert record["verification_status"] == mod.STATUS_NOT_MERGED
    assert record["fix_commit_in_release_history"] is False
    assert record["fix_commit_in_main"] is False
    assert record["failure_reason"] is None


def test_upstream_fix_merged_but_not_released() -> None:
    record = _check(
        _responses(
            release_compare=_compare("behind", OTHER_SHA),
            main_compare=_compare("ahead", FIX),
        )
    )
    assert record["verification_status"] == mod.STATUS_MERGED_NOT_RELEASED
    assert record["latest_pypi_version"] == "13.0.0"
    assert record["release_tag"] == "13.0.0"
    assert record["release_commit"] == RELEASE_SHA
    assert record["fix_commit_in_release_history"] is False
    assert record["fix_commit_in_main"] is True
    assert record["pypi_release_available"] is True


def test_official_release_published_without_fix_in_history() -> None:
    record = _check(
        _responses(
            pypi_version="13.0.1",
            release_compare=_compare("diverged", OTHER_SHA),
            main_compare=_compare("ahead", FIX),
        )
    )
    assert record["verification_status"] == mod.STATUS_RELEASE_CANDIDATE
    assert record["fix_commit_in_release_history"] is False
    assert record["verification_status"] != mod.STATUS_RELEASE_FIX_VERIFIED


def test_official_release_fix_verified_with_annotated_tag() -> None:
    record = _check(
        _responses(
            pypi_version="13.0.1",
            tag_object_type="tag",
            release_compare=_compare("ahead", FIX),
            main_compare=_compare("ahead", FIX),
        )
    )
    assert record["verification_status"] == mod.STATUS_RELEASE_FIX_VERIFIED
    assert record["release_tag"] == "13.0.1"
    assert record["release_commit"] == RELEASE_SHA
    assert record["fix_commit_in_release_history"] is True
    assert record["failure_reason"] is None
    assert "依赖升级" in record["recommended_action"]


def test_pypi_version_exists_but_github_tag_missing() -> None:
    responses = _responses(pypi_version="13.0.1")
    urls = _urls("13.0.1")
    responses[urls["tag_ref"]] = mod.UpstreamApiError("HTTP 404 for tag ref", status=404)
    record = _check(responses)
    assert record["verification_status"] == mod.STATUS_UNKNOWN
    assert "404" in record["failure_reason"]


def test_github_api_timeout_is_unknown() -> None:
    responses = _responses()
    urls = _urls("13.0.0")
    responses[urls["release"]] = mod.UpstreamApiError("request failed: timed out")
    record = _check(responses)
    assert record["verification_status"] == mod.STATUS_UNKNOWN
    assert "timed out" in record["failure_reason"]


def test_pypi_api_timeout_is_unknown() -> None:
    responses = _responses()
    responses[mod.PYPI_URL] = mod.UpstreamApiError("request failed: timed out")
    record = _check(responses)
    assert record["verification_status"] == mod.STATUS_UNKNOWN
    assert "timed out" in record["failure_reason"]


def test_github_api_rate_limit_is_unknown() -> None:
    responses = _responses()
    urls = _urls("13.0.0")
    responses[urls["release"]] = mod.UpstreamApiError(
        "HTTP 403: API rate limit exceeded", status=403
    )
    record = _check(responses)
    assert record["verification_status"] == mod.STATUS_UNKNOWN
    assert "403" in record["failure_reason"]
    assert "rate limit" in record["failure_reason"]


def test_release_tag_cannot_resolve_or_parse() -> None:
    responses = _responses(tag_object_type="tag")
    urls = _urls("13.0.0")
    responses[urls["tag_ref"]] = {
        "ref": "refs/tags/13.0.0",
        "object": {"type": "tag", "sha": "not-a-valid-sha"},
    }
    record = _check(responses)
    assert record["verification_status"] == mod.STATUS_UNKNOWN
    assert "commit SHA" in record["failure_reason"]


def test_missing_or_malformed_upstream_payload_is_unknown() -> None:
    responses = _responses()
    responses[mod.PYPI_URL] = {"info": {}, "releases": {}}
    record = _check(responses)
    assert record["verification_status"] == mod.STATUS_UNKNOWN
    assert "version" in record["failure_reason"]


def test_higher_version_without_confirmed_fix_commit_is_unknown() -> None:
    responses = _responses(
        pypi_version="13.0.2",
        release_compare=_compare("ahead"),  # missing merge_base_commit: cannot prove ancestry
    )
    record = _check(responses)
    assert record["verification_status"] == mod.STATUS_UNKNOWN
    assert record["verification_status"] != mod.STATUS_RELEASE_FIX_VERIFIED
    assert record["fix_commit_in_release_history"] is None
    assert "merge_base_commit" in record["failure_reason"]


def test_ancestry_merge_base_must_match_fix_commit() -> None:
    responses = _responses(
        pypi_version="13.0.2",
        release_compare=_compare("ahead", OTHER_SHA),
    )
    record = _check(responses)
    assert record["verification_status"] == mod.STATUS_UNKNOWN
    assert "ancestry proof" in record["failure_reason"]


def test_release_and_pypi_information_mismatch_is_unknown() -> None:
    responses = _responses(pypi_version="13.0.1", release_tag="13.0.2")
    record = _check(responses)
    assert record["verification_status"] == mod.STATUS_UNKNOWN
    assert "does not match PyPI" in record["failure_reason"]


def test_cli_writes_report_and_returns_nonzero_for_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    responses = _responses(
        release_compare=_compare("behind", OTHER_SHA),
        main_compare=_compare("ahead", FIX),
    )

    def fake_http_get_json(url: str, *, token: str | None = None, timeout: float = 20.0) -> Any:
        return FakeHttp(responses)(url)

    monkeypatch.setattr(mod, "http_get_json", fake_http_get_json)
    output = tmp_path / "status.json"
    exit_code = mod.main(
        ["--project-root", str(PROJECT_ROOT), "--output", str(output), "--timeout", "1"]
    )
    assert exit_code == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["verification_status"] == mod.STATUS_MERGED_NOT_RELEASED
    assert payload["current_project_version"] == "13.0.0"
    assert payload["checked_at"].endswith("Z")

    responses[mod.PYPI_URL] = mod.UpstreamApiError("HTTP 503 unavailable", status=503)
    output2 = tmp_path / "status-unknown.json"
    exit_code2 = mod.main(
        ["--project-root", str(PROJECT_ROOT), "--output", str(output2), "--timeout", "1"]
    )
    assert exit_code2 == 2
    payload2 = json.loads(output2.read_text(encoding="utf-8"))
    assert payload2["verification_status"] == mod.STATUS_UNKNOWN
    assert payload2["failure_reason"]
