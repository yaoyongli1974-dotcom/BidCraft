"""v0.34.1 Phase 8 (GAP-08): CI_REPORT.md generator."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "scripts" / "generate_ci_report.py"


def _junit(path: Path, *, tests=3, skipped=1, failures=0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    cases = []
    for index in range(tests):
        cls = "skip" if index < skipped else ("fail" if index < skipped + failures else "ok")
        body = ""
        if cls == "skip":
            body = "<skipped/>"
        elif cls == "fail":
            body = "<failure message='x'/>"
        cases.append(
            f'<testcase classname="suite" name="t{index}" time="0.01">{body}</testcase>'
        )
    path.write_text(
        "<testsuites><testsuite "
        f'tests="{tests}" skipped="{skipped}" failures="{failures}" errors="0">'
        + "".join(cases)
        + "</testsuite></testsuites>",
        encoding="utf-8",
    )


def test_generate_ci_report_aggregates_junit_and_job_status(tmp_path):
    backend = tmp_path / "pytest-results.xml"
    pg = tmp_path / "pg-results.xml"
    _junit(backend, tests=5, skipped=1, failures=0)
    _junit(pg, tests=4, skipped=0, failures=1)
    output = tmp_path / "CI_REPORT.md"

    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--suite",
            f"backend pytest={backend}",
            "--suite",
            f"PostgreSQL={pg}",
            "--job",
            "python-lint=success",
            "--job",
            "postgres=failure",
            "--output",
            str(output),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    # v0.34.2：FAIL 必须返回非零退出码（原断言允许假 PASS，已收紧）。
    assert result.returncode != 0, result.stderr
    text = output.read_text(encoding="utf-8")
    assert "| backend pytest | 5 | 4 | 1 | 0 |" in text
    assert "| PostgreSQL | 4 | 3 | 0 | 1 |" in text
    assert "| python-lint | success |" in text
    assert "| postgres | failure |" in text
    assert "**FAIL**" in text
    assert "Commit：" in text


def test_generate_ci_report_pass_when_no_failures(tmp_path):
    backend = tmp_path / "pytest-results.xml"
    _junit(backend, tests=2, skipped=0, failures=0)
    output = tmp_path / "CI_REPORT.md"
    subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--suite",
            f"backend={backend}",
            "--output",
            str(output),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "**PASS**" in output.read_text(encoding="utf-8")
