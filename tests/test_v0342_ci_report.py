"""v0.34.2 Phase 1 (GAP-01/GAP-02): strict, fail-closed CI quality gate."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "scripts" / "generate_ci_report.py"


@pytest.fixture(autouse=True)
def _isolate_ci_env(monkeypatch):
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    monkeypatch.delenv("GITHUB_REF_NAME", raising=False)


def _junit(path: Path, *, tests=2, skipped=0, failures=0, errors=0, body=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    cases = []
    for index in range(tests):
        cls = "skip" if index < skipped else (
            "fail" if index < skipped + failures else (
                "error" if index < skipped + failures + errors else "ok"
            )
        )
        inner = ""
        if cls == "skip":
            inner = "<skipped/>"
        elif cls == "fail":
            inner = "<failure message='x'/>"
        elif cls == "error":
            inner = "<error message='x'/>"
        cases.append(
            f'<testcase classname="suite" name="t{index}" time="0.01">{inner}</testcase>'
        )
    if body is not None:
        path.write_text(body, encoding="utf-8")
    else:
        path.write_text(
            "<testsuites><testsuite "
            f'tests="{tests}" skipped="{skipped}" failures="{failures}" '
            f'errors="{errors}">'
            + "".join(cases)
            + "</testsuite></testsuites>",
            encoding="utf-8",
        )
    return path


def _run(tmp_path, *, jobs=(), suites=(), optional_jobs=(), optional_suites=()):
    output = tmp_path / "CI_REPORT.md"
    args = [sys.executable, str(SCRIPT), "--output", str(output)]
    for label, path in suites:
        args += ["--suite", f"{label}={path}"]
    for label, path in optional_suites:
        args += ["--optional-suite", f"{label}={path}"]
    for name, result in jobs:
        args += ["--job", f"{name}={result}"]
    for name, result in optional_jobs:
        args += ["--optional-job", f"{name}={result}"]
    proc = subprocess.run(args, capture_output=True, text=True, check=False)
    text = output.read_text(encoding="utf-8") if output.is_file() else ""
    return proc, text


def test_job_status_normalization():
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import generate_ci_report as gate
    finally:
        sys.path.pop(0)
    assert gate._job_status("success") == "success"
    assert gate._job_status("FAILURE") == "failure"
    assert gate._job_status("cancelled") == "cancelled"
    assert gate._job_status("timed_out") == "timed_out"
    assert gate._job_status("skipped") == "skipped"
    assert gate._job_status("") == "missing"
    assert gate._job_status(None) == "missing"
    assert gate._job_status("totally-new-status") == "unknown"
    assert gate._job_status("success ") == "success"


def test_all_required_jobs_success_and_valid_suite_pass(tmp_path):
    suite = _junit(tmp_path / "pytest.xml", tests=3)
    proc, text = _run(
        tmp_path,
        suites=[("backend", suite)],
        jobs=[("python-lint", "success"), ("postgres", "success")],
    )
    assert proc.returncode == 0, proc.stderr
    assert "**PASS**" in text
    assert "Overall Status" in text
    assert "Generated At" in text
    assert "- Failed Jobs：0" in text
    assert "- Missing Reports：0" in text
    assert "- Incomplete Items：0" in text
    assert "| python-lint | yes | success |" in text


@pytest.mark.parametrize(
    "status,expected_verdict,expected_code",
    [
        ("failure", "FAIL", 1),
        ("cancelled", "FAIL", 1),
        ("timed_out", "FAIL", 1),
        ("skipped", "FAIL", 1),
    ],
)
def test_required_job_non_success_states_fail(tmp_path, status, expected_verdict, expected_code):
    suite = _junit(tmp_path / "pytest.xml", tests=2)
    proc, text = _run(
        tmp_path,
        suites=[("backend", suite)],
        jobs=[("python-lint", "success"), ("postgres", status)],
    )
    assert proc.returncode == expected_code, proc.stderr
    assert f"**{expected_verdict}**" in text
    assert "required_job_" in text


@pytest.mark.parametrize("status", ["", "unknown", "missing", "brand-new"])
def test_required_job_missing_or_unknown_is_incomplete(tmp_path, status):
    suite = _junit(tmp_path / "pytest.xml", tests=2)
    proc, text = _run(tmp_path, suites=[("backend", suite)], jobs=[("postgres", status)])
    assert proc.returncode == 2, proc.stderr
    assert "**INCOMPLETE**" in text
    assert "- Incomplete Items：1" in text


def test_missing_junit_is_incomplete(tmp_path):
    proc, text = _run(
        tmp_path,
        suites=[("backend", tmp_path / "does-not-exist.xml")],
        jobs=[("python-lint", "success")],
    )
    assert proc.returncode == 2, proc.stderr
    assert "**INCOMPLETE**" in text
    assert "missing_junit_file" in text
    assert "- Missing Reports：1" in text


@pytest.mark.parametrize(
    "body,reason",
    [
        ("<testsuites><testsuite", "invalid_xml"),
        ("not xml at all", "invalid_xml"),
        ("", "empty_junit_file"),
        ('<root><testcase name="x"/></root>', "unexpected_root_tag"),
        (
            (
                '<testsuite tests="2" failures="0" skipped="0" errors="0">'
                '<testcase classname="s" name="a" time="0.1"/>'
                "</testsuite>"
            ),
            "tests_attribute_mismatch",
        ),
    ],
)
def test_invalid_junit_never_passes(tmp_path, body, reason):
    path = _junit(tmp_path / "bad.xml", body=body)
    proc, text = _run(tmp_path, suites=[("backend", path)], jobs=[("python-lint", "success")])
    assert proc.returncode != 0, proc.stderr
    assert "**PASS**" not in text
    assert reason in text


def test_truncated_xml_fails(tmp_path):
    good = _junit(tmp_path / "good.xml", tests=2).read_text(encoding="utf-8")
    path = _junit(tmp_path / "truncated.xml", body=good[: len(good) // 2])
    proc, text = _run(tmp_path, suites=[("backend", path)], jobs=[("python-lint", "success")])
    assert proc.returncode == 1, proc.stderr
    assert "invalid_xml" in text


def test_junit_failure_and_error_fail(tmp_path):
    path = _junit(tmp_path / "pytest.xml", tests=3, failures=1, errors=1)
    proc, text = _run(tmp_path, suites=[("backend", path)], jobs=[("python-lint", "success")])
    assert proc.returncode == 1, proc.stderr
    assert "**FAIL**" in text
    assert "- Failed Tests：2" in text
    assert "test_failure_or_error" in text


def test_zero_testcases_is_incomplete(tmp_path):
    path = _junit(tmp_path / "empty-suite.xml", tests=0)
    proc, text = _run(tmp_path, suites=[("backend", path)], jobs=[("python-lint", "success")])
    assert proc.returncode == 2, proc.stderr
    assert "zero_testcases" in text


def test_all_skipped_required_suite_fails(tmp_path):
    path = _junit(tmp_path / "skipped.xml", tests=3, skipped=3)
    proc, text = _run(tmp_path, suites=[("backend", path)], jobs=[("python-lint", "success")])
    assert proc.returncode == 1, proc.stderr
    assert "all_tests_skipped" in text


def test_duplicate_testcase_fails(tmp_path):
    body = (
        '<testsuite tests="2" failures="0" skipped="0" errors="0">'
        '<testcase classname="s" name="dup" time="0.1"/>'
        '<testcase classname="s" name="dup" time="0.1"/>'
        "</testsuite>"
    )
    path = _junit(tmp_path / "dup.xml", body=body)
    proc, text = _run(tmp_path, suites=[("backend", path)], jobs=[("python-lint", "success")])
    assert proc.returncode == 1, proc.stderr
    assert "duplicate_testcase" in text


def test_counts_inconsistency_fails(tmp_path):
    body = (
        '<testsuite tests="2" failures="0" skipped="0" errors="0">'
        '<testcase classname="s" name="a" time="0.1"/>'
        "</testsuite>"
    )
    path = _junit(tmp_path / "mismatch.xml", body=body)
    proc, text = _run(tmp_path, suites=[("backend", path)], jobs=[("python-lint", "success")])
    assert proc.returncode == 1, proc.stderr
    assert "tests_attribute_mismatch" in text


def test_optional_items_displayed_but_do_not_gate(tmp_path):
    suite = _junit(tmp_path / "pytest.xml", tests=2)
    bad = _junit(tmp_path / "bad.xml", tests=2, failures=1)
    proc, text = _run(
        tmp_path,
        suites=[("backend", suite)],
        jobs=[("python-lint", "success")],
        optional_jobs=[("flaky-optional", "failure")],
        optional_suites=[("informational", bad)],
    )
    assert proc.returncode == 0, proc.stderr
    assert "**PASS**" in text
    assert "no (non-gating: explicit optional)" in text
    assert "flaky-optional" in text
    assert "informational" in text


def test_job_and_junit_conflict_fails(tmp_path):
    bad = _junit(tmp_path / "pytest.xml", tests=2, failures=1)
    proc, text = _run(
        tmp_path, suites=[("backend", bad)], jobs=[("python-lint", "success")]
    )
    assert proc.returncode == 1, proc.stderr
    assert "**FAIL**" in text
    assert "- Failed Jobs：0" in text  # job 全绿但 suite 失败仍 FAIL


def test_report_generation_failure_returns_nonzero(tmp_path):
    output_dir = tmp_path / "output-dir"
    output_dir.mkdir()
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--suite",
            "backend=" + str(_junit(tmp_path / "pytest.xml")),
            "--output",
            str(output_dir),  # 目录不可写为文件
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
