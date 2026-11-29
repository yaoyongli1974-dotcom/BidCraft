# v0.34.3 RC 放行判定

## 最终结论：PASS

- 实际基线：`7f3242622e7a66f442a0b9e3538827e4f8519c0a`（v0.34.2 文档提交；代码基线 `3094baa8d040faa5100926fe0b921461e4707d64`）
- 最终代码 Commit：`77188ad8302182dd7216e0a9ff4d67b613869a34`
- 发布标签：`v0.34.3` → `77188ad`（annotated，已推送）
- 云端 CI：main run `46290147168`，**14/14 jobs success**，CI_REPORT Overall Status **PASS**
- 判定时间：2026-11-30

## 一、P0（资金安全）全部通过

- 真实入账与新增资金流水严格一致；提交失败时全部降级为 `DATABASE_ERROR/COMMIT_FAILED`，不虚报成功。
- dry-run 零副作用（`reconciled == 0`、`would_reconcile == 1`），不修改订单/余额/流水/交易号。
- 同一交易号并发对账最多一次入账（SQLite 5 轮真实事务测试），余额与流水一致。
- 只有证据确凿的跨订单交易号占用才返回 `TRANSACTION_ID_CONFLICT`，其他 IntegrityError 归为 `DATABASE_ERROR`。
- 支付回调与退款幂等旧测试全部无回归。

## 二、P1（可靠性）全部通过

- 10000 订单全量覆盖、无饥饿；相同/空 `created_at` 均可扫描；游标持久化并跨会话推进。
- 多 Worker 并发扫描不卡死；失败订单进入有界退避，不阻塞后续订单。
- 告警状态/事件持久化，租约抢占与恢复通知正常；Webhook 失败不影响核心业务。
- PostgreSQL 真实恢复：本地 PG 17.12（PG17→PG17）；云端四组合 16→16、17→17、17→16、16→17 全部真实执行通过。

## 三、P2（发布质量）全部通过

- 本地全量后端：3866 collected / 3856 passed / 10 skipped / 0 failed（EXIT=0）。
- 云端 JUnit：backend 3866（0 失败）、PostgreSQL 1071（0 失败）、四组合各 1（0 失败）、docx 28。
- 前端：499 tests passed，typecheck / lint / build 全通过。
- Docker 生产镜像 + compose hardening：云端 job 成功（非 root、pg_dump、CLI、healthcheck、readiness probe）。
- 安全扫描：dependency audit、bandit SAST、secret scanning 全部成功。
- `ruff check bidcraft tests scripts`：All checks passed。
- 新增迁移 0019/0020 在 SQLite 与 PostgreSQL 均通过；Alembic single-head 检查通过。
- CI 报告复用 v0.34.2 fail-closed 机制，10 个 required job 与 7 个 required suite 全部纳入判定。

## 四、云端失败与修复记录（真实）

- run `46288499747`（commit `3f943b4`）：postgres 集成测试因云端 pg_dump 18 对 PG16 源库输出 `SET transaction_timeout` 而 fail-closed；manifest 兼容性测试对系统 pg_dump 版本敏感。报告 job 正确输出 FAIL。
- 修复 `77188ad`：兼容规则不再按源库版本判断该客户端生成的 GUC（目标 ≤16 一律过滤，目标 ≥17 保留未知 SET 失败语义）；manifest 测试隔离宿主 pg_dump。
- run `46290147168`（commit `77188ad`）：14/14 jobs success，CI_REPORT PASS（artifact 15321943597）。标签已移动到该提交。

## 五、剩余限制（不阻断）

详见 `12_REMAINING_RISKS.md`：Webhook at-least-once、SQLite 无行锁、退避状态进程内、告警事件有界裁剪。本地无 Docker 运行时，云端 job 为准；本地无 PG16 服务端，云端矩阵为准。

## 六、建议

建议正式进入 v0.34.3 Release；发布标签已指向通过云端全量 CI 的提交，不再需要条件通过。
