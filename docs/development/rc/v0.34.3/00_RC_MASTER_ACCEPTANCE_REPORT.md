# BidCraft v0.34.3 RC 主验收报告

- 版本：0.34.3
- 实际基线 Commit：`7f3242622e7a66f442a0b9e3538827e4f8519c0a`（v0.34.2 文档提交；代码基线 `3094baa8d040faa5100926fe0b921461e4707d64`）
- 最终代码 Commit：`77188ad8302182dd7216e0a9ff4d67b613869a34`（云端 CI 14/14 全绿）
-  Annotated tag：`v0.34.3` → `77188ad`（已推送）
- 生成时间：2026-11-30
- 判定：**PASS（本地与云端 CI 全绿；PG16/17 四组合矩阵有真实云端证据）**

## 一、本轮目标与完成情况

| 方向 | 状态 | 证据 |
|---|---|---|
| 支付对账统计真实性 | 完成，`reconciled` 严格等于本次真实入账并校验资金流水 | `02_RECONCILIATION_TRUTH_REPORT.md` |
| 数据库异常精确分类 | 完成，只有证据确凿的跨订单交易号占用才判定冲突 | `03_DATABASE_ERROR_CLASSIFICATION_REPORT.md` |
| 公平扫描无饥饿 | 完成，持久化 keyset 游标 + 有界退避，10000 条全量覆盖 | `04_FAIR_SCAN_AND_STARVATION_REPORT.md` |
| 告警分布式状态 | 完成，数据库状态 + 租约抢占 + 事件历史 + 管理 API | `05_DISTRIBUTED_ALERT_REPORT.md` |
| PostgreSQL 16/17 矩阵 | 完成；云端 4 组合全部真实执行通过 | `06_POSTGRES_16_17_COMPATIBILITY_REPORT.md` |
| 数据库迁移 | 新增 0019（告警）、0020（扫描游标），动态 head | `07_DATABASE_MIGRATION_REPORT.md` |
| API/前端兼容 | 旧 API 不变，新增 4 个管理员告警路由 | `08_API_AND_FRONTEND_COMPATIBILITY_REPORT.md` |
| 安全/日志脱敏 | ruff、ZIP 回归、RBAC、凭证脱敏通过 | `09_SECURITY_TEST_REPORT.md` |
| 性能与可靠性 | 10000 订单覆盖、5 轮并发、提交后流水核验 | `10_PERFORMANCE_AND_RELIABILITY_REPORT.md` |
| 全量测试矩阵 | 本地全绿，含三次环境故障真实记录 | `11_CI_AND_TEST_MATRIX_REPORT.md` |
| 剩余风险 | 7 项明确限制（云端矩阵已完成，R-04 关闭） | `12_REMAINING_RISKS.md` |
| 放行建议 | PASS | `13_RELEASE_DECISION.md` |

## 二、真实测试数字

- 全量后端：`3866 collected / 3856 passed / 10 skipped / 0 failed`
  - 执行命令：`PYTEST_DEBUG_TEMPROOT=/home/yao/.cache/pytest-tmp BIDCRAFT_TEST_PG_URL=... BIDCRAFT_TEST_PG17_URL=... .venv/bin/pytest -q`
  - 10 skipped 为既有可选/环境相关用例（含 PG16 专用组合 opt-in）；未将未执行项记为通过。
- 前端：`npm run typecheck && npm run lint && npm run test -- --run && npm run build` → 68 files / 499 tests passed，build 成功。
- 静态检查：`ruff check bidcraft tests scripts` → All checks passed。
- 真实 PostgreSQL：本地 PG 17.12 全程在线，PG17→PG17 备份恢复演练通过；云端 CI 四组合（16→16、17→17、17→16、16→17）均真实执行并通过。
- 云端 GitHub Actions main run `46290147168`（commit `77188ad`）：**14/14 jobs success**，包括 postgres 真实集成、python pytest + regression、docker 生产镜像 + compose hardening、web、docx、4 项安全扫描、`postgres-compat-matrix` 四腿、以及 fail-closed 报告 job。
- CI_REPORT（artifact `15321943597`，commit `77188ad8302182dd7216e0a9ff4d67b613869a34`）：`Overall Status: **PASS**`，10 个 required jobs 全 success；JUnit 汇总 backend 3866（0 失败）、PostgreSQL 1071（0 失败）、四组合各 1（0 失败）、docx 28。

## 三、关键资金安全结论

1. `reconciled_now` 仅在非 dry-run、`billing.mark_paid()` 确认本次完成且事务提交成功后为真；提交失败时全部降级为 `DATABASE_ERROR/COMMIT_FAILED`。
2. 提交后核验 `CreditTransaction(ref_type='order')` 实际条数，不一致则降级为 `LEDGER_VERIFICATION_FAILED`。
3. dry-run 报告 `reconciled == 0`、`would_reconcile == 1`，不修改订单、余额、流水或交易号。
4. 并发同一交易号最多一次入账（SQLite 5 轮实测），余额与流水严格一致。
5. 只有查询证明交易号属于其他订单才返回 `TRANSACTION_ID_CONFLICT`；其他 IntegrityError 归为 `DATABASE_ERROR`。

## 四、剩余限制（非阻断）

- 本地无 PG16 服务端/客户端：三个 PG16 组合本地标记为 SKIP，不记为通过；云端已用 postgres:16/17 服务 + PGDG 客户端真实执行并通过。
- Webhook 为 at-least-once 语义，接收端需幂等键；详见 `12_REMAINING_RISKS.md`。
- SQLite 并发扫描依赖有界重试（数据库锁竞争），无 PostgreSQL `SKIP LOCKED` 行级语义；详见 R-02。
- 告警事件与状态有界裁剪；多 Worker 兼容通知强度为 at-least-once（R-01/R-05）。

## 五、阶段提交与发布记录

代码提交均已推送 main：

1. `315047b` fix(payment)：真实入账统计、精确异常分类、持久化 keyset 游标（含 0020 迁移）
2. `bd1f1f5` feat(observability)：告警状态/事件持久化、租约抢占、管理 API（含 0019 迁移）
3. `b7e3cb5` test(postgres)：PG16/17 兼容矩阵、兼容规则引擎、CI 四腿 job
4. `110c88b` test(release)：路由计数 283、全量验收
5. `3f943b4` release：版本 0.34.3 全源同步、release notes、14 份 RC 报告
6. `77188ad` fix(v0.34.3)：适配云端 pg_dump 18 向 PG16 恢复的 GUC 过滤（tag 现指向此提交）

Annotated tag `v0.34.3` 已推送并指向 `77188ad`。云端 main run `46290147168` 14/14 全绿；先前 run `46288499747` 因 pg_dump 18 GUC 与测试环境依赖问题失败，已按真实日志修复并重跑通过。云端全绿，正式判定 PASS。
