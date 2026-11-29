# v0.34.3 基线审查与变更清单

- 审查日期：2026-11-29
- 仓库：yaoyongli1974-dotcom/BidCraft
- 分支：main（跟踪 origin/main）
- 工作区：干净（无未提交修改）
- 实际基线 HEAD：`7f3242622e7a66f442a0b9e3538827e4f8519c0a`（v0.34.2 文档提交）
- 代码基线 Tag：`v0.34.2` → `3094baa8d040faa5100926fe0b921461e4707d64`（云端 CI 10/10 全绿的提交）
- 基线版本：0.34.2（10 个版本源：bidcraft/__init__.py、pyproject.toml、web/package.json、web/package-lock.json、CHANGELOG.md、docs/release-notes/v0.34.2.md、uv.lock、deploy/docker-compose.yml、deploy/README.md、docs/release-notes/README.md）
- 基线测试收集：3785 项（v0.34.2 为 3783，增加 2 项 PG dump 兼容 shim 测试）

## 已具备能力（禁止重复开发）

v0.34.2 已完成：支付回调、billing.mark_paid 原子入账、退款幂等、A–F 对账状态机、单笔 SAVEPOINT 隔离、ZIP 安全解压与 SHA256、CI PASS/FAIL/INCOMPLETE 门禁、固定桶 Histogram 与标签基数限制、告警 fingerprint/基础去重/恢复通知、SQLite + PostgreSQL 基础测试、PostgreSQL 真实恢复演练。本轮仅修复其可靠性边界。

## 本轮 GAP 与当前代码证据

| GAP | 当前代码证据 | 本轮动作 |
|---|---|---|
| 对账统计失真 | `payment_reconciliation.py` 的 `reconcile_all()` 使用 `reconciled = result_counts["SUCCESS"]`，A 状态 dry-run 也计入真实入账；`reconcile_one()` 的 `reconciled=bool(marked)` 不受外层提交门控 | 新增 reconciled_now/already_reconciled/would_reconcile 语义并基于最终提交结果统计 |
| IntegrityError 误分类 | `_isolated_error_result()` 将所有 IntegrityError → TRANSACTION_ID_CONFLICT；仅 `_finish_db_error` 有 owner 证据 | 统一精确分类器，只有查询证明 txn 属于其他订单才判冲突 |
| 固定候选池饥饿 | `_candidate_orders()` pool=min(5000, limit*5)，进程内 `_SCHEDULE_STATE` 无法跨 Worker/重启 | 持久化游标 + keyset 分页 + 轮转 + 有界退避 |
| 告警进程内状态 | `observability.py` `_ALERT_STATES` 为内存 dict；无 AlertState/AlertEvent 表 | 新增轻量持久化表 + 通知租约 + 多 Worker 原子抢占 + API/RBAC |
| PG 恢复单版本 | `restore_drill.py` 仅 PG17 本地 + PG16 云端服务；`_compat_dump_for_server` 仅处理 transaction_timeout | PG16/17 四组矩阵 + 显式兼容规则与日志 |

## 数据库迁移必要性结论

- 告警状态/事件必须跨 Worker 与重启持久化，进程内 dict 无法满足 → 新增 1 个 Alembic 迁移（0019_alert_lifecycle），含 SQLite/PG 兼容、唯一约束、索引、upgrade/downgrade。
- 对账扫描游标同样需要跨 Worker 持久化且要保证 keyset 推进 → 同一迁移中新增轻量扫描游标表（无修改历史迁移）。
- 不修改任何已发布历史迁移；不删除业务数据；提供明确 downgrade 策略。

## 修改/新增文件预计清单

- 修改：`bidcraft/services/payment_reconciliation.py`、`bidcraft/observability.py`、`bidcraft/models.py`、`bidcraft/admin.py`、`bidcraft/services/restore_drill.py`、`.github/workflows/ci.yml`、10 个版本源。
- 新增：`bidcraft/migrations/versions/0019_alert_lifecycle.py`、`tests/test_v0343_*.py`、`tests/postgres/test_v0343_*.py`、`docs/development/rc/v0.34.3/`。
