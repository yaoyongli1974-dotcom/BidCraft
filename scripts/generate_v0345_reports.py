"""从真实 JUnit / release-evidence.json 生成 v0.34.5 RC 报告（不手工填数字）。"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import validate_release_evidence as ve  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    try:
        return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True,  # noqa: S603
                              check=True, timeout=15).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _suite_table(manifest: dict) -> str:
    lines = [
        "| Suite | Collected | Passed | Failed | Skipped | JUnit | Skip reason |",
        "| --- | ---: | ---: | ---: | ---: | --- | --- |",
    ]
    for name, entry in (manifest.get("test_results") or {}).items():
        lines.append(
            f"| {name} | {entry.get('collected', 0)} | {entry.get('passed', 0)} "
            f"| {entry.get('failed', 0)} | {entry.get('skipped', 0)} "
            f"| `{entry.get('junit', '')}` | {entry.get('skip_reason') or '-'} |"
        )
    return "\n".join(lines)


def _artifact_table(manifest: dict) -> str:
    lines = [
        "| Name | Size | SHA256 | Source Commit |",
        "| --- | ---: | --- | --- |",
    ]
    for item in manifest.get("artifacts", []):
        lines.append(
            f"| {item['name']} | {item['size']} | `{item['checksum']}` "
            f"| `{item['source_commit']}` |"
        )
    return "\n".join(lines)


def _totals(manifest: dict) -> dict[str, int]:
    total = {"collected": 0, "passed": 0, "failed": 0, "skipped": 0}
    for entry in (manifest.get("test_results") or {}).values():
        for key in total:
            total[key] += int(entry.get(key, 0))
    return total


def build_docs(manifest: dict, *, docs_root: Path, repo: Path,
               derived: str, errors: list[str], incomplete: list[str]) -> dict[str, str]:
    total = _totals(manifest)
    commit = str(manifest.get("release_commit") or "")
    head = _git(repo, "rev-parse", "HEAD")
    status = derived
    summary = {
        "00_RC_MASTER_ACCEPTANCE_REPORT.md": f"""# v0.34.5 RC 主验收报告（机器生成）

- Overall Status: **{status}**
- Release Commit: `{commit}`（HEAD `{head}`）
- Git Tag: `{manifest.get('tag')}`（Tag SHA `{manifest['git'].get('tag_sha') or '未提供'}`）
- CI Run ID: `{manifest.get('ci_run_id') or '未提供'}`
- 校验结论：Errors {len(errors)} / Incomplete {len(incomplete)}
- JUnit 汇总：{total['collected']} collected / {total['passed']} passed /
  {total['failed']} failed / {total['skipped']} skipped

## 本轮完成项

1. 发布门禁不可降级：Required Jobs / Required Suites 由校验器代码强制，Manifest 只能追加。
2. Artifact 真实校验：流式 SHA256 + 文件大小 + 来源 Commit + 路径穿越/符号链接防护。
3. Outbox 回写原子性：成功/失败/释放统一 fencing 条件 + `rowcount == 1` + 指标后置。
4. 状态机与文档一致性：明确 `SENDING`/`CANCELLED` 未持久化，`CLAIMED` 覆盖完整发送过程。
5. 测试证据一致性：JUnit 为测试数字唯一来源，Manifest 由脚本生成。
6. 证据闭环：Git → Tag → CI Commit → Jobs → JUnit → Artifact → SHA256 → Decision。

## 决策说明

{('证据完整且校验通过。' if status == 'PASS' else
  '证据尚未形成完整云端闭环，不能据此宣称生产放行。')}
最终结论以 `09_RELEASE_DECISION.md` 为准。
""",
        "01_BASELINE_AND_CHANGELOG.md": f"""# v0.34.5 基线与变更（机器生成）

- 基线版本：v0.34.4
- 基线 Commit：`{manifest.get('base_commit')}`
- 目标版本：v0.34.5
- 工作分支：`{_git(repo, 'rev-parse', '--abbrev-ref', 'HEAD')}`

## 修改范围

- `scripts/validate_release_evidence.py`：不可降级门禁、真实 Artifact 校验、JUnit 复核。
- `scripts/generate_release_evidence.py` / `scripts/finalize_v0345_evidence.py`：证据自动生成。
- `bidcraft/services/alert_delivery.py`：fencing 原子回写、状态机注释。
- `tests/test_v0344_release_evidence.py`：新增绕过/路径安全/JUnit 篡改测试。
- `tests/test_v0345_outbox_atomic_fencing.py`：SQLite 真实并发与过期租约测试。
- `tests/postgres/test_v0345_outbox_fencing_pg.py`：真实 PostgreSQL 并发测试。
- `.github/workflows/ci.yml`：v0.34.5 证据门禁、PG 可靠性 JUnit、对齐必需套件。
- v0.34.4 报告：修正 SENDING 与 SQLite 租约计数不一致。

未重建调度持久化、SQLite 扫描租约、Alert Outbox、告警归档、HMAC/重试/Dead Letter/人工重放。
无新增数据库迁移，Alembic 保持单一 Head。
""",
        "02_RELEASE_GATE_HARDENING_REPORT.md": f"""# 发布门禁不可降级报告（机器生成）

## 代码级强制项

Required Jobs（{len(ve.DEFAULT_REQUIRED_JOBS)}）：{', '.join(ve.DEFAULT_REQUIRED_JOBS)}

Required Suites（{len(ve.DEFAULT_REQUIRED_SUITES)}）：{', '.join(ve.DEFAULT_REQUIRED_SUITES)}

校验器不再使用 `manifest.get(...) or DEFAULT_*`；空数组、缺失字段、重复项、非法状态均
不能删除或降低默认强制项。发布决策由校验器从证据推导，Manifest 的 `decision` 只参与
矛盾检查。CI 使用同一校验器与同一份代码级策略。

## 绕过测试

- 删除任意 Required Job / Suite → FAIL。
- 空数组、缺失字段、重复项、SKIPPED / 未知状态 → FAIL。
- 增加额外合法项 → PASS。
- Manifest 声明 PASS 但证据不完整 → FAIL。

JUnit 证据（`tests/test_v0344_release_evidence.py`）：见本报告 JUnit 汇总行。
""",
        "03_ARTIFACT_SHA256_VALIDATION_REPORT.md": f"""# Artifact SHA256 真实校验报告（机器生成）

每个 Artifact 必须包含 `name/path/checksum/size/source_commit`。校验器流式读取真实文件，
重算 SHA256 与字节数，并与 Manifest 比对；来源 Commit 必须与 Release Commit 一致。
路径先规范化再解析，拒绝绝对路径、`..` 穿越与指向仓库外的符号链接。

{_artifact_table(manifest)}

验证结果明细（含实际与期望 SHA256）见 `artifacts/evidence-validation.md`。
""",
        "04_OUTBOX_ATOMIC_FENCING_REPORT.md": """# Outbox 回写原子性报告（机器生成）

## 状态机（以真实代码为准）

实际持久化：`PENDING / RETRY_WAIT → CLAIMED → DELIVERED / RETRY_WAIT / DEAD_LETTER`。
`SENDING`、`CANCELLED` 仅为历史枚举，**不会**被代码写入数据库。
`CLAIMED` 覆盖从抢占到回写的完整发送过程（HTTP 在事务外执行），崩溃/超时后由租约过期恢复。
不宣称 Webhook 网络投递 Exactly-once；Event ID 是接收端幂等键。

## fencing 实现

`mark_delivered()` / `mark_failed()` / `release_claim()` 共用 `_fencing_conditions()`：
`id + claim_token + claimed_by + status=CLAIMED + claim_expires_at > now`。
最终 UPDATE 必须 `rowcount == 1`；否则返回 False 并递增
`bidcraft_alert_outbox_stale_writeback_prevented_total`。成功/重试/Dead Letter 指标只在
状态真正落库后递增。`deliver_one()` 改为依据回写返回值报告状态，旧 Worker 不再报 DELIVERED。
PostgreSQL 与 SQLite 使用同一套 SQLAlchemy 条件，行为一致；API、Event ID 与 Outbox 结构兼容。

## 并发场景

A 旧 Worker 成功回写、B 旧 Worker 失败回写、C 旧 Worker 释放租约、D 多 Worker 真实竞争：
SQLite（`tests/test_v0345_outbox_atomic_fencing.py`）与 PostgreSQL
（`tests/postgres/test_v0345_outbox_fencing_pg.py`）均覆盖。
""",
        "05_TEST_EVIDENCE_CONSISTENCY_REPORT.md": f"""# 测试证据一致性报告（机器生成）

JUnit XML 是测试数量的唯一事实来源；`release-evidence.json` 由
`scripts/generate_release_evidence.py` 从 JUnit 解析生成，并在生成后再次校验。

{_suite_table(manifest)}

合计：{total['collected']} collected / {total['passed']} passed /
{total['failed']} failed / {total['skipped']} skipped。

v0.34.4 已修正：专项报告曾写 12 PASS / 1 SKIP，而 JUnit 实为 13 PASS / 1 SKIP；
v0.34.5 所有数字均由 XML 重新解析，不沿用人工数字。所有 skip 必须带明确原因，
不允许扩大 skip 范围获得通过。
""",
        "06_CI_AND_SECURITY_REPORT.md": f"""# CI 与安全门禁报告（机器生成）

- CI Run ID: `{manifest.get('ci_run_id') or '未提供（本地生成）'}`
- CI Overall Status: `{manifest.get('ci_overall_status')}`
- CI Verified Commit: `{manifest['git'].get('ci_commit_sha') or '未提供'}`

## CI Jobs

{chr(10).join(f"- {name}: {entry.get('status')}" for name, entry in (manifest.get('ci_jobs') or {}).items())}

## 安全门禁

依赖安全审计、Bandit SAST、Secret Scan 均为 Required Job，不允许 continue-on-error、
`|| true` 掩盖失败、删除测试或 Mock 替代真实数据库。发布证据校验纳入正式 CI。
本地安全扫描与云 CI 结果差异在 `08_REMAINING_RISKS.md` 说明。
""",
        "07_DATABASE_COMPATIBILITY_REPORT.md": f"""# 数据库兼容性报告（机器生成）

本轮无新增业务数据库迁移，Alembic 单一 Head 保持不变；v0.34.4 历史数据与 Outbox 结构兼容。

{chr(10).join(f"- {leg}: {entry.get('status')}" for leg, entry in (manifest.get('postgres_matrix') or {}).items())}

SQLite 与真实 PostgreSQL 均执行并发回写 fencing 测试；缺失的版本/环境在
`08_REMAINING_RISKS.md` 中如实标注为未完成，不伪造 PASS。
""",
        "08_REMAINING_RISKS.md": f"""# 未解决风险（机器生成）

当前决策：**{status}**。以下事项若未完成，不构成生产放行依据：

- 云端 CI 真实运行记录：`{manifest.get('ci_run_id') or '未提供'}`，本地 JUnit 不能替代云端 CI。
- Git Tag `{manifest.get('tag')}`：`{manifest['git'].get('tag_sha') or '未提供'}`，不得提前创建正式 Tag。
- PostgreSQL 17 兼容矩阵：`{', '.join(k for k, v in (manifest.get('postgres_matrix') or {}).items() if '17' in k and v.get('status') != 'PASS') or '全部 PASS'}`
  尚未在本地环境完成，需云端 CI 验证。
- Artifact 来源为本地 checkout 文件；云端 Artifact 需由 CI 重新下载并计算 SHA256。
- Webhook 网络投递不是 Exactly-once，接收端需按 Event ID 幂等去重。
- 生产环境未部署，未做真实流量灰度。

错误处理：{len(errors)} 项；证据未完成：{len(incomplete)} 项。详见
`artifacts/evidence-validation.md`。
""",
    }
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--docs-root", type=Path, required=True)
    parser.add_argument("--repo", type=Path, default=Path("."))
    args = parser.parse_args(argv)
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    docs_root = args.docs_root.resolve()
    errors, incomplete, derived = ve.validate(
        manifest, repo=args.repo, docs_root=docs_root,
        artifacts_root=docs_root, junit_root=docs_root,
    )
    docs = build_docs(manifest, docs_root=docs_root, repo=args.repo.resolve(),
                      derived=derived, errors=errors, incomplete=incomplete)
    for name, text in docs.items():
        (docs_root / name).write_text(text, encoding="utf-8")
        print(f"wrote {name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
