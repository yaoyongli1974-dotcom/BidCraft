# BidCraft v0.34.1 阶段 0：代码基线与架构审查报告

> 本轮任务书：v0.34.0 第二轮生产商业化最终质量门禁专项技术改造。
> 本报告严格遵循「先审查、后整改、逐项验证」原则，**仅完成 Phase 0，未做任何代码修改**。

## 1. 基线信息

| 项 | 实际值 |
|---|---|
| 仓库 | `yaoyongli1974-dotcom/BidCraft` |
| 工作目录 | `/home/yao/project` |
| 基线分支 | `main` |
| 基线 Commit | `6f8c803ab6528b2f41a74d700afbf76364a99781` |
| 基线提交说明 | `docs(rc): v0.34.0 最终 CI 9/9 证据回填；无业务代码变更` |
| 当前版本 | `0.34.0`（`bidcraft/__init__.py`、`pyproject.toml`、`web/package.json`） |
| 目标版本 | `v0.34.1`（待 Phase 1+ 统一 bump，须同步 6 处版本文件） |
| Alembic Head | `0018_file_checksums`（18 个迁移版本文件，单 head） |
| Python | 3.13.5 |
| SQLAlchemy | 2.1.8 |
| psycopg | 3.3.9 |
| Node / npm | v26.13.1 / 11.20.0（web 包版本 0.34.0） |
| CI | 基线 SHA 最新 push CI Run `46125836585`，**9/9 jobs success** |

## 2. 工作区与分支保护

- 执行前 `git status --short` 为空；未覆盖任何用户未提交修改。
- 未 checkout 切换分支（HEAD 已等于基线 commit）；未修改历史迁移 `0001`–`0018`。
- 未推送 main、未创建 tag、未创建 Release、未部署生产。
- **本阶段未修改任何业务代码**（仅新增本报告文档）。

## 3. 当前代码规模

| 范围 | 实际数量 |
|---|---:|
| `bidcraft/**/*.py` | 191 |
| `tests/test_*.py` | 249 |
| `web/src/**/*.test.*` | 68 |
| Alembic migration 文件 | 18 |

## 4. 基线测试（本轮实跑）

执行环境注意：`/tmp` 为 3.9G tmpfs，第一轮因残留 pytest 临时目录占满导致磁盘错误；清理后通过 `TMPDIR`/`--basetemp` 重定向至 `/home`（27G）重跑，以下为**干净权威结果**。

### 4.1 后端全量

```bash
TMPDIR=/home/yao/tmp-v0341 .venv/bin/python -m pytest -o addopts= -q \
  --basetemp=/home/yao/pytest-tmp-v0341
```

结果：

- **`2583 passed, 1050 skipped, 2 warnings in 1808.65s (0:30:08)`**
- 0 failures / 0 errors；EXIT=0
- 2 warnings 均为 Starlette/httpx TestClient 弃用提示与 zipfile 重复名提示
- 输出：`/home/yao/v0341_baseline_full.out`

### 4.2 真实 PostgreSQL 套件

```bash
./scripts/local_test_env.sh pg-test   # BIDCRAFT_TEST_PG_URL 指向隔离 pgserver
```

结果：

- **`1063 passed, 1 skipped, 1 warning in 594.66s (0:09:54)`**，EXIT=0
- PG 隔离实例：`postgresql://postgres:@/bidcraft_local_test?host=/home/yao/.local/share/bidcraft-local-test/pgdata`
- 输出：`/home/yao/v0341_baseline_pg.out`

### 4.3 前端

```bash
cd web && npm run typecheck && npm run lint && npm test -- --run && npm run build
```

结果：

- typecheck 通过、lint 通过、**68 files / 499 tests passed**、Vite build 通过
- `ErrorBoundary.test.tsx` 输出 "渲染炸了" 为预期错误边界测试日志
- 输出：`/home/yao/v0341_web.out`

### 4.4 跳过统计口径

后端 1050 skipped 主要来自：真实 PostgreSQL 集成用例（无 `BIDCRAFT_TEST_PG_URL` 时整模块 skip）、真实招标件/qrels/专家评分 DATA BLOCKED 用例、真实恢复演练（默认 skip）等。PG 套件 1 skipped 为显式条件跳过。**跳过率需在后续阶段逐项核对是否存在「不合理跳过」（任务书 FAIL 条件之一）。**

## 5. 已确认的真实模块结构

严格按当前仓库真实代码，不存在任务书假设的 `backend/` 目录；后端代码位于 `bidcraft/`。

### 5.1 支付与账务

| 模块 | 文件 |
|---|---|
| 支付回调 Handler | `bidcraft/api/routes/billing.py::wechat_notify` |
| 微信签名/解密 | `bidcraft/wechatpay.py::_verify_signature`, `parse_notification` |
| 订单/账务 Service | `bidcraft/billing.py::create_order`, `create_vip_order`, `mark_paid`, `add_credits`, `charge_chapters`, `refund_chapters` |
| 数据模型 | `bidcraft/models.py::RechargeOrder`, `CreditTransaction`, `User`, `RedeemCode` |
| 前端账务 | `web/src/pages/BillingPage.tsx`, `web/src/api/billing.ts` |

### 5.2 AI 任务与账务

| 模块 | 文件 |
|---|---|
| 任务队列 | `bidcraft/jobqueue.py`（2060 行） |
| Worker | `bidcraft/workers/*.py` |
| 失败/退款辅助 | `bidcraft/services/job_support.py` |
| 章节生成 | `bidcraft/generation/writer.py`, `bidcraft/workers/generation.py` |
| 任务路由 | `bidcraft/api/routes/projects.py` |

### 5.3 数据库、文件、权限、运维

| 模块 | 文件 |
|---|---|
| 数据库初始化/迁移 | `bidcraft/db.py`, `bidcraft/migrations/versions/` |
| 上传/文件/哈希 | `bidcraft/pipeline.py`, `bidcraft/images.py`, `bidcraft/api/routes/projects.py` |
| 权限 | `bidcraft/authorization.py`, `bidcraft/api/shared.py` |
| 审计 | `bidcraft/audit.py::record_audit`, 各业务路由 |
| 备份 | `bidcraft/cli.py`, `bidcraft/compliance.py`, `docs/operations/BIDCRAFT_DATABASE_BACKUP_RESTORE.md` |
| 健康检查 | `bidcraft/api/routes/health.py`, `bidcraft/health.py::global_metrics` |
| 请求 ID / 结构化日志 | `bidcraft/config.py::request_id_var`, `bidcraft/api/app.py` middleware |

## 6. 当前 CI 状态

基线 SHA `6f8c803` 最新 push CI Run `46125836585`（9/9 success）：

- python (lint + static checks)：success
- python (pytest + regression)：success
- web (lint + test + build)：success
- postgres (real integration)：success（真实 `postgres:16-alpine`，门槛 tests>=900 / skipped==0 / failures==0，显式收集 `tests/postgres/test_v0340_db_concurrency.py`）
- docker (production image + compose hardening)：success
- docx (CJK render + fidelity)：success
- security (bandit SAST)：success
- security (dependency audit)：success
- security (secret scanning)：success

**CI 已知假绿色风险**：恢复演练为 opt-in，未配置 `BIDCRAFT_RESTORE_DRILL` 与凭据时打印 `NOT VERIFIED` 并以 0 退出（详见 §8 GAP-02）；CI 未生成 `CI_REPORT.md`（GAP-08）。

## 7. 已确认的既有整改（禁止重复实现）

以下 v0.34.0 已完成，逐项复核后确认存在，**后续阶段不得重写**：

1. **支付回调安全**：签名/时间戳容差 300s/序列号/算法校验、AES-GCM 解密、商户号/AppID/金额/币种/交易状态/事件类型校验（bool 排除 int）、1 MiB body 上限、provider 与订单匹配。
2. **订单原子化**：`mark_paid` 条件 UPDATE（`WHERE id=? AND status='pending'`）+ rowcount 仲裁、provider 校验、VIP 到期按 base+days 延长并写 `kind='vip'` 流水；未 commit，由 `session_scope()` 统一边界。
3. **额度原子化**：`add_credits` 条件 UPDATE + CreditTransaction + flush；`redeem` 条件 UPDATE `status='unused'` + rowcount 仲裁；RechargeOrder 交易号部分唯一索引。
4. **退款/账务**：`refund_charged_job`、`_settle_marker_refund`、`reconcile_pending_charges` 已实现统一锁顺序 job→marker→user；`refund_chapters` 带 `[job:...]`/`[marker:...]` 来源标记；`_refund_for` ceil 算术。
5. **AI 任务可靠性**：GenerationLease、claim_token/refund_claimed、fencing（`fenced_job`/`commit_fenced_result`/`fenced_chapter_write`）、heartbeat、reaper、`recover_on_startup`。
6. **数据库/迁移**：0017 partial reversible idempotent、0018 reversible/idempotent 均有测试；单 head 0018。
7. **文件/安全**：UserDoc SHA256、Docker 非 root + HEALTHCHECK + compose 硬化、限流、request ID、结构化日志、health/readiness。
8. **既有测试**：`tests/test_v0340_billing_atomicity.py`、`test_v0340_payment_security.py`、`test_v0340_job_accounting.py`、`test_v0340_db_concurrency.py`、`tests/postgres/test_v0340_db_concurrency.py`、`test_alembic.py`、`test_fix3_backup_drill.py`（opt-in）。

## 8. 遗留问题（P0/P1/P2 问题清单）

> 编号为本轮 Phase 0 新编 `V0341-GAP-xx`，与 v0.34.0 风险报告 `V0340-Px-xx` 交叉引用。

### P0

| 编号 | 问题 | 证据 / 缺口 | 对应任务阶段 |
|---|---|---|---|
| V0341-GAP-01 | **主动支付对账缺失**（承接 V0340-P1-05） | `wechatpay.py` 仅 `create_native` + 回调解析，无微信订单查询 API（`/v3/pay/transactions/out-trade-no/...`）；无 `bidcraft/services/payment_reconciliation.py`；无 admin 对账 API/CLI | Phase 3：需实现 A–F 状态机、dry-run、claim/lock、审计、admin-only RBAC |
| V0341-GAP-02 | **恢复演练 CI 假绿色**（承接 V0340-P1-15） | `tests/test_fix3_backup_drill.py` 默认 skip；CI opt-in 未配置则 `NOT VERIFIED` 退出 0；`cli.py` 只有 `backup`/`backup-prune`/`backup-verify`，无 `restore`/`restore-check` 子命令 | Phase 7：需强制 SQLite+PG 真实恢复、业务数据/migration head/文件 SHA256/密钥/API smoke 校验 |
| V0341-GAP-03 | **账务对账工具缺失** | 无 `bidcraft/services/billing_reconciliation.py`；`cli.py::ledger-json` 非完整对账工具 | Phase 4：需只读 JSON+Markdown 报告，覆盖 User credits / CreditTransaction / RechargeOrder / Job 扣退 / PendingCharge，带严重级别 |

### P1

| 编号 | 问题 | 证据 / 缺口 | 对应任务阶段 |
|---|---|---|---|
| V0341-GAP-04 | **故障注入测试不足** | 现有原子化/并发测试未显式注入：下单成功后流水写入失败、`add_credits` 中途异常、VIP 到期更新失败、session commit 异常；重复 transaction_id 的 API 返回是否业务错误（非 HTTP 500）待核 | Phase 1/2：补 T-BILL-001/002/003、T-REFUND-003/004 故障注入与 T-BILL-005 |
| V0341-GAP-05 | **AI 成本追踪未持久化** | `generation/writer.py:693` 仅设 `report.usage` 内存态；无 AIUsage/ModelUsage 表或字段（provider/model/job/project/chapter id/tokens/duration/retries/cost estimate） | Phase 9：最小方案；usage 写入失败不得影响任务成功或重复扣费 |
| V0341-GAP-06 | **Metrics / 告警缺失** | `health.py::global_metrics` 仅 DB 快照，无 `bidcraft_*` Prometheus 计数/直方图，无告警规则/通知渠道 | Phase 8：最小可扩展事件/告警接口 |

### P2

| 编号 | 问题 | 证据 / 缺口 | 对应任务阶段 |
|---|---|---|---|
| V0341-GAP-07 | **AuditLog 字段窄于任务 §8.5** | `models.py::AuditLog` 无 request_id / event_type / target_id / result / ip / metadata；任务书要求不重写审计系统 | Phase 6：仅加完整性校验，高风险才做最小修补 |
| V0341-GAP-08 | **CI_REPORT.md 未生成** | CI 无报告产物，任务 §13.4 要求含 commit/branch/测试数/跳过/失败/覆盖/PG/Migration/Restore/Security/Docker | Phase 8 |
| V0341-GAP-09 | **迁移兼容矩阵未显式化** | 0017/0018 可逆幂等有测试，但缺 v0.33.x→latest（SQLite+PG、空库、历史数据：recharge orders、transactions、redeem codes、空 checksum UserDoc、Jobs、PendingCharge、GenerationLease、企业/成员数据）矩阵；CI 迁移 job 不得跳过 | Phase 5 |

## 9. 风险清单

| 风险项 | 等级 | 说明 / 缓解 |
|---|---|---|
| 重复扣费 / 重复退款 | 高 | 现有条件 UPDATE + rowcount 仲裁已覆盖主路径；但故障注入边界（commit 异常）未验证 → GAP-04 |
| 主动对账缺位导致漏单 | 高 | 仅依赖回调，回调丢失时无补偿 → GAP-01（P0） |
| 恢复演练假绿色 | 高 | CI `NOT VERIFIED` 退出 0 被当作成功 → GAP-02（P0） |
| 账务流水不一致 | 中高 | 无独立对账工具，人工难发现漂移 → GAP-03 |
| PostgreSQL 并发/迁移数据丢失 | 中 | 本地隔离 PG 已通过；但生产 PgBouncer 等价性与历史数据迁移矩阵未验证 → GAP-09 |
| 不合理跳过掩盖真实失败 | 中 | 1050 skipped 需逐项审计，尤其恢复演练 → GAP-02 |
| AI 成本不可观测 | 中 | usage 未持久化，无法核算成本 → GAP-05 |
| 监控/告警盲区 | 中 | 无指标与通知渠道，异常只能被动发现 → GAP-06 |
| 审计字段不足影响取证 | 低中 | 无 request_id 等字段，IDOR/越权追溯受限 → GAP-07 |
| 本地环境磁盘 tmpfs 容量 | 低（运维） | `/tmp` 3.9G tmpfs 易被并行/中断的 pytest 临时目录占满，导致伪失败；已用 `TMPDIR`/`--basetemp` 重定向规避 |

## 10. 已知限制

- 本地无生产 PostgreSQL/PgBouncer、Docker 运行时、LibreOffice；生产等价验证依赖远程 CI 或用户提供环境（与 v0.34.0 NOT VERIFIED 项一致）。
- 本报告仅确认基线并列出问题，**不代表任何 P0/P1 已修复**；所有改造须有真实代码依据、测试证据与阶段报告（01–10）。
- 版本 bump 须在后续阶段统一同步：`bidcraft/__init__.py`、`pyproject.toml`、`CHANGELOG.md`、`docs/release-notes/v0.34.1.md`、`web/package.json`、`web/package-lock.json`（CI 强制一致）。

## 11. 阶段结论

**Phase 0 完成。** 基线干净（2583 passed / 1050 skipped / 0 failures，CI 9/9），已定位 9 项遗留问题（P0×3、P1×3、P2×3）。
**未做任何代码修改。** 等待确认后进入后续阶段（Phase 1+）。
