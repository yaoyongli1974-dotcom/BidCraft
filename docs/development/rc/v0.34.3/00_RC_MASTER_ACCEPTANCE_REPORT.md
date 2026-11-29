# BidCraft v0.34.3 RC 主验收报告

- 版本：0.34.3
- 实际基线 Commit：`7f3242622e7a66f442a0b9e3538827e4f8519c0a`（v0.34.2 文档提交；代码基线 `3094baa8d040faa5100926fe0b921461e4707d64`）
- 当前工作树：含本轮全部增量改造（尚未提交，提交计划见文末）
- 生成时间：2026-11-30
- 判定：**CONDITIONAL PASS（本地全绿；云端 CI 与 PG16/17 四组合矩阵待真实验证）**

## 一、本轮目标与完成情况

| 方向 | 状态 | 证据 |
|---|---|---|
| 支付对账统计真实性 | 完成，`reconciled` 严格等于本次真实入账并校验资金流水 | `02_RECONCILIATION_TRUTH_REPORT.md` |
| 数据库异常精确分类 | 完成，只有证据确凿的跨订单交易号占用才判定冲突 | `03_DATABASE_ERROR_CLASSIFICATION_REPORT.md` |
| 公平扫描无饥饿 | 完成，持久化 keyset 游标 + 有界退避，10000 条全量覆盖 | `04_FAIR_SCAN_AND_STARVATION_REPORT.md` |
| 告警分布式状态 | 完成，数据库状态 + 租约抢占 + 事件历史 + 管理 API | `05_DISTRIBUTED_ALERT_REPORT.md` |
| PostgreSQL 16/17 矩阵 | 代码/CI/测试完成；本地仅 PG17→PG17 可真实执行 | `06_POSTGRES_16_17_COMPATIBILITY_REPORT.md` |
| 数据库迁移 | 新增 0019（告警）、0020（扫描游标），动态 head | `07_DATABASE_MIGRATION_REPORT.md` |
| API/前端兼容 | 旧 API 不变，新增 4 个管理员告警路由 | `08_API_AND_FRONTEND_COMPATIBILITY_REPORT.md` |
| 安全/日志脱敏 | ruff、ZIP 回归、RBAC、凭证脱敏通过 | `09_SECURITY_TEST_REPORT.md` |
| 性能与可靠性 | 10000 订单覆盖、5 轮并发、提交后流水核验 | `10_PERFORMANCE_AND_RELIABILITY_REPORT.md` |
| 全量测试矩阵 | 本地全绿，含三次环境故障真实记录 | `11_CI_AND_TEST_MATRIX_REPORT.md` |
| 剩余风险 | 7 项明确限制 | `12_REMAINING_RISKS.md` |
| 放行建议 | 本地 PASS，云端待回填 | `13_RELEASE_DECISION.md` |

## 二、真实测试数字

- 全量后端：`3866 collected / 3856 passed / 10 skipped / 0 failed`
  - 执行命令：`PYTEST_DEBUG_TEMPROOT=/home/yao/.cache/pytest-tmp BIDCRAFT_TEST_PG_URL=... BIDCRAFT_TEST_PG17_URL=... .venv/bin/pytest -q`
  - 10 skipped 为既有可选/环境相关用例（含 PG16 专用组合 opt-in）；未将未执行项记为通过。
- 前端：`npm run typecheck && npm run lint && npm run test -- --run && npm run build` → 68 files / 499 tests passed，build 成功。
- 静态检查：`ruff check bidcraft tests scripts` → All checks passed。
- 真实 PostgreSQL：本地 PG 17.12 全程在线，PG17→PG17 备份恢复演练通过；PG16 组合由新增云端矩阵 job 覆盖。

## 三、关键资金安全结论

1. `reconciled_now` 仅在非 dry-run、`billing.mark_paid()` 确认本次完成且事务提交成功后为真；提交失败时全部降级为 `DATABASE_ERROR/COMMIT_FAILED`。
2. 提交后核验 `CreditTransaction(ref_type='order')` 实际条数，不一致则降级为 `LEDGER_VERIFICATION_FAILED`。
3. dry-run 报告 `reconciled == 0`、`would_reconcile == 1`，不修改订单、余额、流水或交易号。
4. 并发同一交易号最多一次入账（SQLite 5 轮实测），余额与流水严格一致。
5. 只有查询证明交易号属于其他订单才返回 `TRANSACTION_ID_CONFLICT`；其他 IntegrityError 归为 `DATABASE_ERROR`。

## 四、未完成/待验证事项

- 云端 GitHub Actions CI（含新增 `postgres-compat-matrix` 四个组合）尚未在本机触发验证。
- PG16→PG16、PG17→PG16、PG16→PG17 本地无 PG16 服务端/客户端，标记为 SKIP，不记为通过。
- Webhook 为 at-least-once 语义，接收端需幂等键；详见 `12_REMAINING_RISKS.md`。

## 五、提交与发布计划

按阶段提交：

1. `fix(payment): make reconciliation statistics reflect committed ledger changes`
2. `fix(payment): classify reconciliation integrity errors precisely`
3. `fix(reconciliation): prevent starvation in large order scans`
4. `feat(observability): persist alert lifecycle across workers`
5. `test(postgres): add pg16 pg17 backup restore compatibility matrix`
6. `test(release): complete v0.34.3 reliability acceptance`
7. `release: prepare BidCraft v0.34.3`

随后推送 main、打 annotated tag `v0.34.3`、观察云端 CI 全部必需 job（含四组合矩阵）真实结果并回填本报告与 `13_RELEASE_DECISION.md`。云端未全绿前不得宣布正式 PASS。
