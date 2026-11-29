# v0.34.4 Phase 0 — 基线与范围审计报告

生成时间：2026-11-30
执行方式：OpenCode 自主审计（未修改业务代码前完成）

## 1. 实际代码基线

| 项目 | 实测值 |
|---|---|
| Branch | `main` |
| Working tree | 干净（`git status --short` 无输出） |
| Task book base commit | `77188ad8302182dd7216e0a9ff4d67b613869a34` |
| Tag `v0.34.3` | `77188ad8302182dd7216e0a9ff4d67b613869a34` |
| Actual HEAD | `4bc2fd37076048a4ad026f5a3aa5e42cd02e4c4e` |
| `git describe` | `v0.34.3-1-g4bc2fd3` |
| Version sources | `bidcraft/__init__.py` = `0.34.3`；`pyproject.toml` = `0.34.3`；`web/package.json` = `0.34.3` |

### 基线偏差处理（按任务书 2.1）

实际 HEAD 比任务书基线多 1 个提交：

```text
4bc2fd3 docs(v0.34.3): backfill cloud CI 14/14 PASS evidence and finalize RC acceptance
```

该提交**仅修改 4 个文档**：

- `docs/development/rc/v0.34.3/00_RC_MASTER_ACCEPTANCE_REPORT.md`
- `docs/development/rc/v0.34.3/06_POSTGRES_16_17_COMPATIBILITY_REPORT.md`
- `docs/development/rc/v0.34.3/12_REMAINING_RISKS.md`
- `docs/development/rc/v0.34.3/13_RELEASE_DECISION.md`

结论：无业务代码偏差，不存在"已被提前实现的代码整改"。**本轮实际实施基线更新为 `4bc2fd3`**；
`v0.34.3` tag 保持在 `77188ad`，不移动、不删除。该文档回填提交正是 P1-2 要治理的
"人工回填导致状态不一致"问题的真实样本，作为回归语料保留（不删除、不回退）。

## 2. 环境实测

```text
Python           3.13.5 (.venv)
pytest           9.2.0
ruff             0.17.5
alembic          1.20.1
git identity     yaoyongli1974-dotcom <...@users.noreply.github.com>
BIDCRAFT_TEST_PG_URL  未设置 → tests/postgres 全部 skip（不计 PASS）
```

测试收集：`pytest --collect-only -q` 正常，285 个测试文件被收集（基线，含 19 个 postgres 文件）。

## 3. 真实文件位置与当前实现

### 3.1 对账调度与扫描（P0-1 / P0-2）

| 关注点 | 实测位置 |
|---|---|
| `OrderReconciliation` / `reconcile_all` / `reconcile_one` | `bidcraft/services/payment_reconciliation.py`（类 L106；`reconcile_one` L348；`reconcile_all` L771） |
| `_SCHEDULE_STATE` | 同文件 L74–L102：`OrderedDict[order_id] = (time.monotonic, failure_count)`，`_MAX_SCHEDULE_ENTRIES=10_000`，仅进程内 |
| 退避计算 | 同文件 L667–L674：`min(300.0, 30.0 * 2**(failures-1))`，无 jitter，基于 `time.monotonic()` |
| 错误分类 | 同文件 L268–L310 `classify_reconciliation_exception()`（按异常类型 + 证据查询，非纯字符串猜测） |
| Keyset Cursor 模型 | 同文件 L62–L69 `ReconciliationCursor`，PK=`scope`，字段 `last_created_at/last_order_id/cycle/updated_at` |
| 扫描页 | `_scan_page()` L581；`_advance_cursor()` L616；`_candidate_orders()` L634 |
| PG SKIP LOCKED | `_cursor_row()` L571–L578：`stmt.with_for_update(skip_locked=True)`（**已存在，禁止替换**） |
| 自管理事务重试 | `reconcile_all()` L782–L828：5 次有界重试，仅对 `locked/busy` 重试 |
| 迁移 | `bidcraft/migrations/versions/0020_reconciliation_scan_cursor.py`（head，revision `0020_reconciliation_scan_cursor`，down `0019_alert_lifecycle`） |

### 3.2 告警与通知（P0-3 / P1-1）

| 关注点 | 实测位置 |
|---|---|
| 告警状态/事件模型 | `bidcraft/models.py` L1430 `AlertStateRow`、L1466 `AlertEventRow`（**已持久化，禁止重建**） |
| 告警检查入口 | `bidcraft/observability.py` L723 `check_alerts()` → `_check_alerts_db()` L516 |
| Webhook 发送 | `bidcraft/observability.py` L360 `emit_alert()`：`httpx.post`，**无 Event ID、无 HMAC、无重试、无持久化** |
| 通知 Lease | `observability.py` L439 `_lease_is_free()`、L567–L576 条件 UPDATE（**已存在，禁止替换**）；owner 守卫写回 L677–L719 |
| 裁剪 | `observability.py` L471 `_prune_alerts()`：每指纹 50 / 全局 2000 / 状态 1000（**是 P1-1 风险来源**） |
| 迁移 | `bidcraft/migrations/versions/0019_alert_lifecycle.py`（revision `0019_alert_lifecycle`，down `0018_file_checksums`） |
| 管理 API | `bidcraft/api/routes/admin.py` L1785–L1913：`/admin/alerts`、`/{fp}`、`/{fp}/events`、`/{fp}/acknowledge`（super admin RBAC） |
| AuditLog | `bidcraft/audit.py` L18 `record_audit()`；模型 `models.py` L1012；目前仅 acknowledge 写审计 |

**重要事实纠正**：v0.34.3 文档 `05_DISTRIBUTED_ALERT_REPORT.md:60` 声称"事件 ID 已随请求传递"，
但代码 `emit_alert()` 的 payload 中**没有**事件 ID。本轮必须落地该承诺。

`check_alerts()` 在生产代码中无调用方（仅测试与文档引用）——新 Outbox drain 需显式接入。

### 3.3 发布证据与 CI（P1-2）

| 关注点 | 实测位置 |
|---|---|
| CI 生成器 | `scripts/generate_ci_report.py`（fail-closed，exit 0/1/2，10 required jobs + 7 required suites） |
| CI workflow | `.github/workflows/ci.yml`（11 job keys，含 4-leg `postgres-compat-matrix`，合计 14 个执行作业） |
| 版本一致性门禁 | `ci.yml` L157–L199（版本/tag/changelog 一致性，inline Python） |
| 现有 RC 文档 | `docs/development/rc/v0.34.3/`（14 个文件，**无 CI_REPORT.md**） |
| 证据载体 | 仅文档散文中的 `run 46290147168` / `artifact 15321943597`，无机器可读 manifest，无 `ci_run_id` |

仍然存在的真实不一致（subagent 逐行核对）：

- `v0.34.3/11_CI_AND_TEST_MATRIX_REPORT.md:5` 仍写"工作树 HEAD：本阶段代码提交（见 Git 记录）"；
- 同文件 `:46` 仍写"必须由云端 CI 的 postgres-compat-matrix Job 提供真实证据"；
- `v0.34.3/09_SECURITY_TEST_REPORT.md:23–25` 仍写"云 CI 安全扫描结果待…回填"，与 `13_RELEASE_DECISION.md:8,32` 的"全部成功"矛盾；
- `13_RELEASE_DECISION.md:35` 称 7 个 required suite 纳入判定，但 `ci.yml:1068–1071` 的验证步骤只检查 4 个 PG compat suite。

历史语料（HEAD 前一版）：`CONDITIONAL PASS`、`11 个必需 Job`、`11/11`、`云端未全绿前不得宣布正式 PASS`
等措辞曾真实出现，验证器必须能拒绝其复现，同时不能把历史失败 run 的记录误判为当前判定冲突。

### 3.4 迁移与测试基建

- Alembic 单一 head：`0020_reconciliation_scan_cursor`；链 `0001 → … → 0019 → 0020`，共 20 个 revision。
- SQLite：`PRAGMA journal_mode=WAL`、`busy_timeout=30000`（`bidcraft/db.py:27–36`），文件型临时库（`tests/conftest.py` 的 `db` fixture），无 `StaticPool`/`:memory:`。
- PostgreSQL：`BIDCRAFT_TEST_PG_URL` 未设置 → `tests/postgres/` 整体 skip，**本轮不得记为 PASS**。
- pytest：`testpaths=["tests"]`、`addopts="-q"`，**无自定义 markers**，不能用 skip 绕过新增门禁。

## 4. 已完成能力（ALREADY IMPLEMENTED — 禁止重复开发）

1. 真实对账统计（`_recompute_report_stats` / `_finalize_report_after_commit`）。
2. Dry-run 只读契约与交易号冲突精确分类（证据查询 + 唯一索引）。
3. 持久化 keyset cursor（0020）+ 有界重试 + 公平扫描。
4. PG `FOR UPDATE SKIP LOCKED`（`_cursor_row`）。
5. 告警状态/事件数据库持久化（0019）+ 通知 Lease 与恢复通知。
6. PG16/PG17 四组合 CI 矩阵（4 个 job leg）。
7. CI fail-closed 报告器 `generate_ci_report.py`（已覆盖 job/suite/JUnit 缺失与失败）。
8. ZIP 路径安全与备份恢复演练。

## 5. 本轮实际缺陷（待实施）

| 编号 | 缺陷 | 性质 |
|---|---|---|
| P0-1 | 调度失败计数/退避基于进程 `time.monotonic()`，重启丢失、多 Worker 不共享 | 新增 |
| P0-2 | SQLite 下 cursor 仅靠短事务推进，无原子租约、无 generation fencing | 新增 |
| P0-3 | Webhook 无稳定 Event ID / Outbox / 签名 / 有界重试；崩溃后重复投递 | 新增 |
| P1-1 | 事件裁剪前无归档，历史不可长期查询 | 新增 |
| P1-2 | 发布证据无机器可读 manifest，文档与 CI 状态可手工错位 | 新增 |
| P1-3/P2-1 | 无故障注入体系、无可靠性指标与只读诊断 API | 新增 |

## 6. 实施方案（依据真实代码调整）

1. **调度状态表 vs. 游标表**：任务书建议把 `failure_count/next_retry_at/...` 加到 `reconciliation_scan_cursors`，
   但该表主键是 `scope`（一个过滤条件一行），无法承载**逐订单**退避状态，否则会重新引入
   "一个异常订单阻塞整批"的问题。因此新增 `reconciliation_schedule_state(scope, order_id)` 表，
   包含任务书列举的全部 7 个调度字段；游标表只扩展 Lease 字段。此为**不同职责的表，非重复建表**，
   在本报告备案。
2. **租约**：在 `reconciliation_scan_cursors` 上增加 `lease_owner/lease_token/lease_expires_at/
   lease_generation/lease_acquired_at`；抢占/续约/推进/释放全部用条件 UPDATE + `rowcount` 校验；
   PG 保留 `SKIP LOCKED` 并叠加 fencing。
3. **告警**：复用 `alert_events` 作为生命周期事件源，新增独立 `alert_outbox`（投递状态机，
   与事件在同一业务事务写入）和 `alert_archive`（裁剪前归档）。不重建告警事件体系。
4. **事件 ID**：Outbox `event_id` 在写入时由 UUID4 生成并持久化，重试/重放均不变化；
   Webhook 头 `X-BidCraft-Event-ID` + HMAC-SHA256 签名（secret 仅来自环境变量，不入库、不进日志）。
5. **发布证据**：新增 `scripts/validate_release_evidence.py` + `release-evidence.json`，
   校验 commit/tag/CI commit/job/matrix/JUnit/artifact/文档状态一致性，fail-closed。
6. **迁移**：新增 0021（调度+租约）、0022（Outbox）、0023（Archive），保持 single-head，
   升级幂等、降级明确声明数据影响。

## 7. 不重复开发 / 不弱化门禁承诺

- 不改 `_finalize_report_after_commit` 的资金真实性语义；
- 不改 `classify_reconciliation_exception` 的冲突证据判定；
- 不删除/跳过任何既有测试，不放宽 `generate_ci_report.py` 与 `bandit_gate.py`；
- 不移动 tag，不连接生产数据库；
- `BIDCRAFT_TEST_PG_URL` 未设置时 PG 测试结果如实记为 `SKIPPED (environment)`，不计 PASS。
