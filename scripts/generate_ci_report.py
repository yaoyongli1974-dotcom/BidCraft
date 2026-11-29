#!/usr/bin/env python3
"""Generate docs/development/rc/v0.34.2/CI_REPORT.md from JUnit artifacts.

v0.34.2 Phase 1 (GAP-01/GAP-02): 严格、fail-closed 的质量门禁汇总器。

Usage (CI final job downloads *-junit artifacts into ./artifacts first)::

    python scripts/generate_ci_report.py \
      --suite "backend pytest=artifacts/pytest-junit/pytest-results.xml" \
      --suite "PostgreSQL=artifacts/postgres-junit/pg-results.xml" \
      --suite "docx render=artifacts/docx-junit/docx-results.xml" \
      --job "python-lint=success" --job "postgres=success" \
      --output docs/development/rc/v0.34.2/CI_REPORT.md

退出码（FAIL 与 INCOMPLETE 均为非零）：

    0  PASS       所有 required job success，所有 required suite 合法且无失败
    1  FAIL       required job 失败 / suite 失败或数据无效
    2  INCOMPLETE required job 或 suite 数据缺失、未知、无法验证

``--suite`` / ``--job`` 默认均为 required；使用 ``--optional-suite`` /
``--optional-job`` 显式声明非门禁项（报告中标注原因）。
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PASS = "PASS"
FAIL = "FAIL"
INCOMPLETE = "INCOMPLETE"

# _job_status 归一化表：任何未列出的非空值均为 unknown（→ INCOMPLETE）。
_JOB_ALIASES: dict[str, str] = {
    "success": "success",
    "succeeded": "success",
    "successful": "success",
    "failure": "failure",
    "failed": "failure",
    "fail": "failure",
    "error": "failure",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "timed_out": "timed_out",
    "timeout": "timed_out",
    "timedout": "timed_out",
    "skipped": "skipped",
    "neutral": "skipped",
    "unknown": "unknown",
    "missing": "missing",
}

# 缺失/未知状态统一归入 INCOMPLETE；其余非 success 归入 FAIL。
_JOB_FAIL_STATES = {"failure", "cancelled", "timed_out", "skipped"}
_JOB_INCOMPLETE_STATES = {"unknown", "missing", ""}

def _git(*args: str) -> str:
    try:
        return subprocess.check_output(
            ["git", *args], stderr=subprocess.DEVNULL, text=True
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def _job_status(raw: str | None) -> str:
    """将 GitHub Actions ``needs.<id>.result`` 归一化。

    success / failure / cancelled / timed_out / skipped / unknown / missing。
    空字符串、None 与未识别值绝不默认为 success。
    """

    value = (raw or "").strip().lower()
    if not value:
        return "missing"
    return _JOB_ALIASES.get(value, "unknown")


def _int_attr(element: ET.Element, name: str) -> int:
    raw = element.get(name)
    if raw is None:
        return 0
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"invalid {name!r} attribute: {raw!r}") from None
    if value < 0:
        raise ValueError(f"negative {name!r} attribute: {raw!r}")
    return value


@dataclass
class SuiteStats:
    label: str
    path: Path
    required: bool
    status: str = INCOMPLETE
    tests: int = 0
    passed: int = 0
    skipped: int = 0
    failures: int = 0
    errors: int = 0
    missing: bool = False
    invalid: bool = False
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "tests": self.tests,
            "passed": self.passed,
            "skipped": self.skipped,
            "failures": self.failures,
            "errors": self.errors,
            "missing": self.missing,
            "invalid": self.invalid,
            "reason": self.reason,
        }


def _suite_stats(path: Path, *, required: bool = True) -> SuiteStats:
    """严格解析 JUnit XML；任何缺失/损坏/不一致都 fail-closed。

    绝不再把缺失文件或解析异常转换成 ``failures=0`` 并继续判定 PASS。
    """

    stats = SuiteStats(label="", path=path, required=required)
    if not path.is_file():
        stats.missing = True
        stats.reason = "missing_junit_file"
        stats.status = INCOMPLETE
        return stats
    try:
        raw = path.read_bytes()
    except OSError as exc:
        stats.missing = True
        stats.reason = f"unreadable_junit_file: {type(exc).__name__}"
        stats.status = INCOMPLETE
        return stats
    if not raw.strip():
        stats.invalid = True
        stats.reason = "empty_junit_file"
        stats.status = FAIL
        return stats
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        # 损坏/截断的 XML 属于无效数据 → FAIL（非零退出）。
        stats.invalid = True
        stats.reason = "invalid_xml"
        stats.status = FAIL
        return stats
    if root.tag == "testsuites":
        suites = list(root.findall("testsuite"))
        if not suites:
            stats.invalid = True
            stats.reason = "testsuites_without_testsuite"
            stats.status = FAIL
            return stats
    elif root.tag == "testsuite":
        suites = [root]
    else:
        stats.invalid = True
        stats.reason = f"unexpected_root_tag:{root.tag}"
        stats.status = FAIL
        return stats

    try:
        for suite in suites:
            cases = suite.findall("testcase")
            declared = _int_attr(suite, "tests")
            if declared != len(cases):
                stats.invalid = True
                stats.reason = (
                    f"tests_attribute_mismatch:declared={declared},actual={len(cases)}"
                )
                stats.status = FAIL
                return stats
            declared_failures = _int_attr(suite, "failures")
            declared_errors = _int_attr(suite, "errors")
            declared_skipped = _int_attr(suite, "skipped")
            actual_failures = sum(1 for case in cases if case.find("failure") is not None)
            actual_errors = sum(1 for case in cases if case.find("error") is not None)
            actual_skipped = sum(1 for case in cases if case.find("skipped") is not None)
            if (
                declared_failures != actual_failures
                or declared_errors != actual_errors
                or declared_skipped != actual_skipped
            ):
                stats.invalid = True
                stats.reason = "junit_counts_inconsistent"
                stats.status = FAIL
                return stats
            for case in cases:
                raw_time = case.get("time")
                if raw_time is not None:
                    try:
                        if float(raw_time) < 0:
                            raise ValueError
                    except (TypeError, ValueError):
                        stats.invalid = True
                        stats.reason = "invalid_testcase_time"
                        stats.status = FAIL
                        return stats
            seen: set[tuple[str, str]] = set()
            for case in cases:
                identity = (case.get("classname", ""), case.get("name", ""))
                if identity in seen:
                    stats.invalid = True
                    stats.reason = f"duplicate_testcase:{identity[0]}.{identity[1]}"
                    stats.status = FAIL
                    return stats
                seen.add(identity)
            stats.tests += len(cases)
            stats.failures += actual_failures
            stats.errors += actual_errors
            stats.skipped += actual_skipped
    except ValueError as exc:
        stats.invalid = True
        stats.reason = str(exc)
        stats.status = FAIL
        return stats

    stats.passed = max(0, stats.tests - stats.skipped - stats.failures - stats.errors)
    if stats.tests == 0:
        stats.status = INCOMPLETE
        stats.reason = stats.reason or "zero_testcases"
        return stats
    if stats.failures or stats.errors:
        stats.status = FAIL
        stats.reason = "test_failure_or_error"
        return stats
    if stats.skipped == stats.tests:
        # 全部跳过不能自动 PASS；required suite 明确判定为 FAIL。
        stats.status = FAIL if stats.required else PASS
        stats.reason = "all_tests_skipped"
        return stats
    stats.status = PASS
    stats.reason = None
    return stats


@dataclass
class JobStatus:
    name: str
    raw: str
    status: str
    required: bool
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "result": self.status,
            "raw": self.raw,
            "required": self.required,
            "reason": self.reason,
        }


def _job_status_detail(name: str, raw: str, *, required: bool) -> JobStatus:
    status = _job_status(raw)
    if status == "success":
        reason = None
    elif status in _JOB_FAIL_STATES:
        reason = f"required_job_{status}" if required else f"optional_job_{status}"
    else:
        reason = f"job_status_{status}"
    return JobStatus(name=name, raw=raw, status=status, required=required, reason=reason)


@dataclass
class ReportResult:
    text: str
    status: str
    suites: list[SuiteStats] = field(default_factory=list)
    jobs: list[JobStatus] = field(default_factory=list)


def _table_row(*values: Any) -> str:
    return "| " + " | ".join(str(value) for value in values) + " |"


def build_report(
    suites: list[tuple[str, Path]],
    jobs: list[tuple[str, str]],
    *,
    optional_suites: list[tuple[str, Path]] | None = None,
    optional_jobs: list[tuple[str, str]] | None = None,
) -> ReportResult:
    """汇总 JUnit 与 CI Job 状态，按 fail-closed 逻辑给出最终判定。"""

    commit = os.getenv("GITHUB_SHA") or _git("rev-parse", "HEAD") or "unknown"
    branch = (
        os.getenv("GITHUB_REF_NAME") or _git("rev-parse", "--abbrev-ref", "HEAD") or "unknown"
    )
    generated_at = datetime.now(UTC).isoformat(timespec="seconds")

    suite_stats = [_suite_stats(path, required=True) for _, path in suites]
    for stats, (label, _) in zip(suite_stats, suites):
        stats.label = label
    optional_suite_stats = [
        _suite_stats(path, required=False) for _, path in (optional_suites or [])
    ]
    for stats, (label, _) in zip(optional_suite_stats, optional_suites or []):
        stats.label = label
    all_suite_stats = suite_stats + optional_suite_stats

    job_statuses = [
        _job_status_detail(name, raw, required=True) for name, raw in jobs
    ]
    optional_job_statuses = [
        _job_status_detail(name, raw, required=False) for name, raw in (optional_jobs or [])
    ]
    all_jobs = job_statuses + optional_job_statuses

    required_job_failed = any(
        job.required and job.status in _JOB_FAIL_STATES for job in all_jobs
    )
    required_suite_failed = any(
        suite.required and suite.status == FAIL for suite in all_suite_stats
    )
    required_data_missing = any(
        (suite.required and (suite.missing or suite.status == INCOMPLETE))
        for suite in all_suite_stats
    ) or any(job.required and job.status in _JOB_INCOMPLETE_STATES for job in all_jobs)
    required_data_invalid = any(
        (suite.required and suite.invalid) for suite in all_suite_stats
    )

    if required_job_failed or required_suite_failed:
        verdict = FAIL
    elif required_data_missing:
        verdict = INCOMPLETE
    elif required_data_invalid:
        verdict = FAIL
    else:
        verdict = PASS

    failed_jobs = [job for job in all_jobs if job.status in _JOB_FAIL_STATES]
    incomplete_items: list[str] = []
    for suite in all_suite_stats:
        if suite.required and suite.status == INCOMPLETE:
            incomplete_items.append(f"suite:{suite.label}:{suite.reason}")
    for job in all_jobs:
        if job.required and job.status in _JOB_INCOMPLETE_STATES:
            incomplete_items.append(f"job:{job.name}:{job.status}")
    missing_reports = [
        suite.label for suite in all_suite_stats if suite.required and suite.missing
    ]
    invalid_reports = [
        suite.label for suite in all_suite_stats if suite.required and suite.invalid
    ]

    lines = [
        "# BidCraft CI Quality Report（自动生成）",
        "",
        f"- BidCraft CI Quality Report / Commit：`{commit}`",
        f"- Branch：`{branch}`",
        f"- Generated At：{generated_at}",
        f"- Overall Status：**{verdict}**",
        "",
        "## Required Jobs",
        "",
        _table_row("Job", "Required", "Status", "Raw", "Failure Reason"),
        _table_row("---", "---", "---", "---", "---"),
    ]
    if all_jobs:
        for job in all_jobs:
            lines.append(
                _table_row(
                    job.name,
                    "yes" if job.required else "no",
                    job.status,
                    job.raw or "(empty)",
                    job.reason or "-",
                )
            )
    else:
        lines.append(_table_row("(未传入作业状态)", "-", "-", "-", "-"))

    optional_jobs = [job for job in all_jobs if not job.required]
    lines += ["", "## Non-Required Jobs", "", _table_row("Job", "Status", "Reason"), _table_row("---", "---", "---")]
    if optional_jobs:
        for job in optional_jobs:
            lines.append(_table_row(job.name, job.status, job.reason or "explicit optional"))
    else:
        lines.append(_table_row("(none)", "-", "所有传入作业均为 required"))

    lines += ["", "## JUnit Suites", "", _table_row("Suite", "用例", "通过", "跳过", "失败/错误"), _table_row("---", "---:", "---:", "---:", "---:")]
    if all_suite_stats:
        for suite in all_suite_stats:
            lines.append(
                _table_row(
                    suite.label,
                    suite.tests,
                    suite.passed,
                    suite.skipped,
                    suite.failures + suite.errors,
                )
            )
    else:
        lines.append(_table_row("（未收集到 JUnit 产物）", 0, 0, 0, 0))

    # v0.34.1 兼容的原有简表（保持既有断言与人工阅读习惯）。
    lines += ["", "## 测试结果（兼容视图）", "", _table_row("套件", "用例", "通过", "跳过", "失败/错误"), _table_row("---", "---:", "---:", "---:", "---:")]
    if suite_stats:
        for suite in suite_stats:
            lines.append(
                _table_row(
                    suite.label,
                    suite.tests,
                    suite.passed,
                    suite.skipped,
                    suite.failures + suite.errors,
                )
            )
    else:
        lines.append(_table_row("（未收集到 JUnit 产物）", 0, 0, 0, 0))
    lines += ["", "## CI 作业状态（兼容视图）", "", _table_row("作业", "结果"), _table_row("---", "---")]
    if job_statuses:
        for job in job_statuses:
            lines.append(_table_row(job.name, job.status))
    else:
        lines.append(_table_row("（未传入作业状态）", "-"))

    lines += [
        "",
        "## 严格门禁明细",
        "",
        _table_row("Job/Suite", "Required", "Status", "Tests", "Passed", "Skipped", "Failures", "Errors", "Reason"),
        _table_row("---", "---", "---", "---:", "---:", "---:", "---:", "---:", "---"),
    ]
    for suite in all_suite_stats:
        lines.append(
            _table_row(
                suite.label,
                "yes" if suite.required else "no (non-gating: explicit optional)",
                suite.status,
                suite.tests,
                suite.passed,
                suite.skipped,
                suite.failures,
                suite.errors,
                suite.reason or "-",
            )
        )
    for job in all_jobs:
        lines.append(
            _table_row(
                job.name,
                "yes" if job.required else "no (non-gating: explicit optional)",
                job.status,
                "-",
                "-",
                "-",
                "-",
                "-",
                job.reason or "-",
            )
        )

    lines += [
        "",
        "## 门禁汇总",
        "",
        f"- Failed Jobs：{len(failed_jobs)}"
        + (f"（{', '.join(job.name for job in failed_jobs)}）" if failed_jobs else ""),
        f"- Missing Reports：{len(missing_reports)}"
        + (f"（{', '.join(missing_reports)}）" if missing_reports else ""),
        f"- Invalid Reports：{len(invalid_reports)}"
        + (f"（{', '.join(invalid_reports)}）" if invalid_reports else ""),
        f"- Failed Tests：{sum(suite.failures + suite.errors for suite in all_suite_stats)}",
        f"- Skipped Tests：{sum(suite.skipped for suite in all_suite_stats)}",
        f"- Incomplete Items：{len(incomplete_items)}"
        + (f"（{'; '.join(incomplete_items)}）" if incomplete_items else ""),
        "",
        "## 门禁结论",
        "",
        (
            "**FAIL**：required job 失败或 required suite 失败/数据无效；"
            "任何失败均不得放行。"
            if verdict == FAIL
            else (
                "**INCOMPLETE**：required 数据缺失/未知/无法验证；按 fail-closed 原则不放行。"
                if verdict == INCOMPLETE
                else "**PASS**：所有 required job 为 success，required JUnit 合法且无失败。"
            )
        ),
        "",
        (
            "说明：本报告 FAIL 与 INCOMPLETE 均返回非零退出码。迁移兼容性、恢复演练、"
            "安全扫描与 Docker 镜像的细项以对应 CI 作业日志与 "
            "`docs/development/rc/v0.34.2/` 各阶段报告为准。"
        ),
        "",
    ]
    return ReportResult(
        text="\n".join(lines), status=verdict, suites=all_suite_stats, jobs=all_jobs
    )


def _parse_pairs(items: list[str]) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for item in items:
        label, _, raw = item.partition("=")
        pairs.append((label or raw, raw))
    return pairs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", action="append", default=[], help="required LABEL=PATH")
    parser.add_argument(
        "--optional-suite", action="append", default=[], help="non-gating LABEL=PATH"
    )
    parser.add_argument("--job", action="append", default=[], help="required NAME=RESULT")
    parser.add_argument(
        "--optional-job", action="append", default=[], help="non-gating NAME=RESULT"
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)

    suites = _parse_pairs(args.suite)
    optional_suites = [
        (label, Path(raw)) for label, raw in _parse_pairs(args.optional_suite)
    ]
    jobs = _parse_pairs(args.job)
    optional_jobs = _parse_pairs(args.optional_job)

    result = build_report(
        [(label, Path(raw)) for label, raw in suites],
        jobs,
        optional_suites=optional_suites,
        optional_jobs=optional_jobs,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    # 先写报告再返回退出码，保证 FAIL/INCOMPLETE 时产物仍可上传审计。
    args.output.write_text(result.text, encoding="utf-8")
    print(f"CI report written: {args.output} (status={result.status})")
    if result.status == FAIL:
        return 1
    if result.status == INCOMPLETE:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
