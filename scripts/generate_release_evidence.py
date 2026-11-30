"""从真实 JUnit XML / CI Job 状态 / Artifact 文件生成 release-evidence.json。

设计原则：
- JUnit XML 是测试数量的唯一事实来源（collected/passed/failed/skipped 全部重新解析）；
- Artifact 的 checksum 与 size 必须现场计算，不允许人工填 PASS；
- Required Jobs / Required Suites 直接取自校验器代码级策略，Manifest 不能缩减；
- 初始 decision 默认为 PENDING，只有校验器根据完整证据推导出 PASS 才允许放行。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import validate_release_evidence as ve  # noqa: E402


def _pairs(values: list[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for value in values:
        if "=" not in value:
            raise ValueError(f"expected KEY=VALUE, got {value!r}")
        key, _, item = value.partition("=")
        result[key.strip()] = item.strip()
    return result


def _sha256_and_size(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _skip_reason(path: Path, skipped: int) -> str:
    if not skipped:
        return ""
    try:
        root = ET.parse(path).getroot()  # noqa: S314 - 本地受控 JUnit
        reasons = [
            (node.get("message") or node.get("type") or "").strip()
            for node in root.iter("skipped")
        ]
        reasons = [item for item in reasons if item]
        if reasons:
            return "; ".join(dict.fromkeys(reasons))[:256]
    except (OSError, ET.ParseError):
        pass
    return "JUnit 标记的跳过项（详见对应 XML）"


def _git(repo: Path, *args: str) -> str:
    try:
        return subprocess.run(  # noqa: S603 - 固定参数，无 shell
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True, timeout=15,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _doc_status(path: Path) -> tuple[str, str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    if re.search(r"Overall\s+Status\s*:?\s*\*{0,2}\s*PASS", text):
        status = "PASS"
    elif re.search(r"Release\s+Decision\s*:?\s*\*{0,2}\s*FAIL", text):
        status = "FAIL"
    else:
        status = "PENDING"
    match = re.search(r"(?:Commit|Commit SHA)\s*:?\s*\*{0,2}\s*([0-9a-fA-F]{7,40})", text)
    return status, match.group(1).lower() if match else ""


def build_evidence(*, docs_root: Path, repo: Path, junit: dict[str, str],
                   jobs: dict[str, str], artifacts: dict[str, str],
                   matrix: dict[str, str], release_commit: str, tag_sha: str,
                   ci_commit_sha: str, base_commit: str, ci_run_id: str,
                   ci_overall_status: str, decision: str,
                   extra_jobs: list[str], extra_suites: list[str]) -> dict[str, Any]:
    commit = release_commit or _git(repo, "rev-parse", "HEAD")
    test_results: dict[str, Any] = {}
    for label, rel in junit.items():
        path = ve._safe_path(docs_root, rel) or Path(rel)
        if not path.is_absolute():
            path = docs_root / path
        stats = ve.parse_junit(path)
        test_results[label] = {
            **stats,
            "junit": rel,
            "skip_reason": _skip_reason(path, stats["skipped"]),
        }
    ci_jobs = {name: {"status": status} for name, status in jobs.items()}
    postgres_matrix = {leg: {"status": status} for leg, status in matrix.items()}
    for leg in ve.DEFAULT_MATRIX_LEGS:
        postgres_matrix.setdefault(leg, {"status": "PENDING"})
    artifact_entries: list[dict[str, Any]] = []
    for name, rel in artifacts.items():
        path = ve._safe_path(docs_root, rel) or Path(rel)
        if not path.is_absolute():
            path = docs_root / path
        checksum, size = _sha256_and_size(path)
        artifact_entries.append({
            "name": name, "path": rel, "checksum": checksum, "size": size,
            "source_commit": commit,
        })
    documents: dict[str, Any] = {}
    for path in sorted(docs_root.glob("*.md")):
        status, doc_sha = _doc_status(path)
        entry: dict[str, Any] = {"status": status}
        if doc_sha:
            entry["commit_sha"] = doc_sha
        documents[path.name] = entry
    return {
        "version": ve.VERSION,
        "base_version": ve.BASE_VERSION,
        "base_commit": base_commit,
        "release_commit": commit,
        "tag": ve.TAG,
        "git": {
            "tag_sha": tag_sha, "release_commit_sha": commit, "ci_commit_sha": ci_commit_sha,
        },
        "ci_run_id": ci_run_id,
        "ci_overall_status": ci_overall_status,
        "ci_jobs": ci_jobs,
        "required_jobs": [*ve.DEFAULT_REQUIRED_JOBS,
                          *[j for j in extra_jobs if j not in ve.DEFAULT_REQUIRED_JOBS]],
        "required_suites": [*ve.DEFAULT_REQUIRED_SUITES,
                            *[s for s in extra_suites if s not in ve.DEFAULT_REQUIRED_SUITES]],
        "test_results": test_results,
        "postgres_matrix": postgres_matrix,
        "artifacts": artifact_entries,
        "documents": documents,
        "generated_at": datetime.now(UTC).isoformat(),
        "decision": decision,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--docs-root", type=Path, required=True)
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--junit", action="append", default=[], metavar="LABEL=PATH")
    parser.add_argument("--artifact", action="append", default=[], metavar="NAME=PATH")
    parser.add_argument("--job", action="append", default=[], metavar="NAME=RESULT")
    parser.add_argument("--matrix-leg", action="append", default=[], metavar="LEG=RESULT")
    parser.add_argument("--extra-job", action="append", default=[])
    parser.add_argument("--extra-suite", action="append", default=[])
    parser.add_argument("--release-commit", default="")
    parser.add_argument("--tag-sha", default="")
    parser.add_argument("--ci-commit-sha", default="")
    parser.add_argument("--base-commit", default="")
    parser.add_argument("--ci-run-id", default="")
    parser.add_argument("--ci-overall-status", default="PENDING")
    parser.add_argument("--decision", default="PENDING")
    args = parser.parse_args(argv)
    try:
        manifest = build_evidence(
            docs_root=args.docs_root.resolve(), repo=args.repo.resolve(),
            junit=_pairs(args.junit), jobs=_pairs(args.job),
            artifacts=_pairs(args.artifact), matrix=_pairs(args.matrix_leg),
            release_commit=args.release_commit, tag_sha=args.tag_sha,
            ci_commit_sha=args.ci_commit_sha, base_commit=args.base_commit,
            ci_run_id=args.ci_run_id, ci_overall_status=args.ci_overall_status,
            decision=args.decision, extra_jobs=args.extra_job,
            extra_suites=args.extra_suite,
        )
    except (ValueError, OSError, ET.ParseError) as exc:
        print(f"FAIL: cannot build evidence: {exc}", file=sys.stderr)
        return 1
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"generated {args.output}: {len(manifest['test_results'])} suites, "
          f"{len(manifest['artifacts'])} artifacts, {len(manifest['ci_jobs'])} jobs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
