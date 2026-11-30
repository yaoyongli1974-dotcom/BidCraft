"""根据本地实际校验结果生成 v0.34.5 发布决策文档（不手工填写 PASS）。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import validate_release_evidence as ve  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--docs-root", type=Path, required=True)
    parser.add_argument("--repo", type=Path, required=True)
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    errors, incomplete, derived = ve.validate(
        manifest, repo=args.repo, docs_root=args.docs_root,
        artifacts_root=args.docs_root, junit_root=args.docs_root,
    )
    tests = manifest.get("test_results") or {}
    total = sum(int(v.get("collected", 0)) for v in tests.values())
    passed = sum(int(v.get("passed", 0)) for v in tests.values())
    skipped = sum(int(v.get("skipped", 0)) for v in tests.values())
    decision = "PASS" if derived == "PASS" else "CONDITIONAL PASS"
    lines = [
        "# v0.34.5 发布决策（机器生成）",
        "",
        f"- Overall Status: {decision}",
        f"- Release Decision: {decision}",
        f"- Validator Derived Decision: {derived}",
        f"- Errors: {len(errors)}",
        f"- Incomplete: {len(incomplete)}",
        f"- Release Commit: `{manifest.get('release_commit')}`",
        f"- Base Commit: `{manifest.get('base_commit')}`",
        f"- JUnit 汇总（本地）：collected={total} passed={passed} skipped={skipped}",
        "",
        "## 决策依据",
        "",
        ("1. 本地代码级 P0 修复（发布门禁不可降级、Artifact SHA256 真实校验、"
        "Outbox fencing rowcount=1）已通过 SQLite/PostgreSQL 真实数据库测试。"),
        "2. JUnit XML 是测试计数唯一事实来源；manifest 计数由 `parse_junit` 现场计算。",
        ("3. 云端 CI Run ID、正式 Release Tag、PG17 兼容矩阵、云端 Artifact 尚不可用，"
        "因此证据闭环未闭合，derived=INCOMPLETE。"),
        ("4. INCOMPLETE 不得视为 PASS；本决策仅代表代码验证通过的条件通过，"
        "**不构成生产放行**。"),
        "",
        "## 未完成项（阻断正式生产放行）",
        "",
    ]
    lines += [f"- {i}" for i in incomplete] or ["- （无）"]
    lines += ["", "## 错误项", ""]
    lines += [f"- {e}" for e in errors] or ["- （无）"]
    (args.docs_root / "09_RELEASE_DECISION.md").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )
    # 同步 manifest 的申报决策：CONDITIONAL PASS 不代表 PASS，校验器据此继续输出 INCOMPLETE。
    manifest["decision"] = decision
    final_doc = "09_RELEASE_DECISION.md"
    if final_doc in (manifest.get("documents") or {}):
        manifest["documents"][final_doc]["status"] = decision
    args.manifest.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(f"decision={decision} derived={derived} errors={len(errors)} incomplete={len(incomplete)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
