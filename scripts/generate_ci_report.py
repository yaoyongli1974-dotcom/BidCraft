#!/usr/bin/env python3
"""Generate docs/development/rc/v0.34.1/CI_REPORT.md from JUnit artifacts.

Usage (CI final job downloads *-junit artifacts into ./artifacts first)::

    python scripts/generate_ci_report.py \
      --suite "backend pytest=artifacts/pytest-junit/pytest-results.xml" \
      --suite "PostgreSQL=artifacts/postgres-junit/pg-results.xml" \
      --job "python-lint=success" --job "security-sast=success" \
      --output docs/development/rc/v0.34.1/CI_REPORT.md
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path


def _git(*args: str) -> str:
    try:
        return subprocess.check_output(
            ["git", *args], stderr=subprocess.DEVNULL, text=True
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def _suite_stats(path: Path) -> dict[str, int | str]:
    if not path.is_file():
        return {"tests": 0, "passed": 0, "skipped": 0, "failures": 0, "label": "missing"}
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError:
        return {"tests": 0, "passed": 0, "skipped": 0, "failures": 0, "label": "invalid"}
    suites = list(root.findall("testsuite")) if root.tag == "testsuites" else [root]
    tests = skipped = failures = 0
    for suite in suites:
        tests += int(suite.get("tests") or 0)
        skipped += int(suite.get("skipped") or 0)
        failures += int(suite.get("failures") or 0) + int(suite.get("errors") or 0)
    return {
        "tests": tests,
        "passed": max(0, tests - skipped - failures),
        "skipped": skipped,
        "failures": failures,
        "label": "ok",
    }


def build_report(suites: list[tuple[str, Path]], jobs: list[tuple[str, str]]) -> str:
    commit = os.getenv("GITHUB_SHA") or _git("rev-parse", "HEAD") or "unknown"
    branch = os.getenv("GITHUB_REF_NAME") or _git("rev-parse", "--abbrev-ref", "HEAD") or "unknown"
    lines = [
        "# BidCraft CI 运行报告（自动生成）",
        "",
        f"- 生成时间：{datetime.now(UTC).isoformat(timespec='seconds')}",
        f"- Commit：`{commit}`",
        f"- 分支：`{branch}`",
        "",
        "## 测试结果",
        "",
        "| 套件 | 用例 | 通过 | 跳过 | 失败/错误 |",
        "|---|---:|---:|---:|---:|",
    ]
    for label, path in suites:
        stats = _suite_stats(path)
        lines.append(
            f"| {label} | {stats['tests']} | {stats['passed']} | "
            f"{stats['skipped']} | {stats['failures']} |"
        )
    if not suites:
        lines.append("| （未收集到 JUnit 产物） | 0 | 0 | 0 | 0 |")

    lines += ["", "## CI 作业状态", "", "| 作业 | 结果 |", "|---|---|"]
    for name, result in jobs:
        lines.append(f"| {name} | {result} |")
    if not jobs:
        lines.append("| （未传入作业状态） | - |")

    total_failures = sum(int(_suite_stats(path)["failures"]) for _, path in suites)
    lines += [
        "",
        "## 门禁结论",
        "",
        ("**FAIL**：存在失败用例，详见上表。" if total_failures else "**PASS**：收集的 JUnit 报告中无失败用例。"),
        "",
        "说明：迁移兼容性、恢复演练、安全扫描与 Docker 镜像的细项以对应 CI 作业日志与",
        "`docs/development/rc/v0.34.1/` 各阶段报告为准；本报告汇总可自动采集的 JUnit 数据。",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", action="append", default=[], help="LABEL=PATH")
    parser.add_argument("--job", action="append", default=[], help="NAME=RESULT")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)

    suites: list[tuple[str, Path]] = []
    for item in args.suite:
        label, _, raw = item.partition("=")
        suites.append((label or raw, Path(raw)))
    jobs: list[tuple[str, str]] = []
    for item in args.job:
        name, _, result = item.partition("=")
        jobs.append((name or "job", result or "unknown"))

    report = build_report(suites, jobs)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(report, encoding="utf-8")
    print(f"CI report written: {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
