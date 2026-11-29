# BidCraft v0.34.1 阶段 2：退款安全验证报告

> 对应门禁「退款安全」：无重复退款、退款金额正确、退款失败可重试、claim/lock 顺序正确。
> 本阶段以**审查+验证**为主：v0.34.0 已完成退款核心实现，Phase 1 已补故障注入用例 T-REFUND-003/004，逐项复核后确认无需重复改造，未改生产代码。

## 1. 范围与结论

复核对象：

- `bidcraft/billing.py::refund_chapters`（带 `[job:...]`/`[marker:...]` 来源标记的额度退还）
- `bidcraft/jobqueue.py::refund_charged_job`、`_settle_marker_refund`、`reconcile_pending_charges`、`clear_job_marker`、`_refund_for`
- `bidcraft/services/job_support.py::_fail_job`（savepoint 包裹退款）
- `bidcraft/api/routes/projects.py` 生成失败/取消时的退款结算路径

**结论**：退款安全门禁全部满足，**本阶段无新增生产改动**（禁止重复已完成整改）。

## 2. 逐项门禁证据

| 门禁项 | 证据（既有测试/实现） |
|---|---|
| 无重复退款 | `test_job_refund_is_idempotent`、`test_settle_twice_refunds_once`、`test_settle_and_reconcile_concurrently_refund_once`、`test_concurrent_refund_charged_job_refunds_once`、`test_v0340_db_concurrency.py::test_job_refund_vs_marker_settle_pays_exactly_once` / `test_job_refund_vs_reconcile_pays_exactly_once`。统一 claim/lock 顺序 job→marker→user + 条件 UPDATE rowcount 仲裁。 |
| 退款金额正确 | `test_refund_formula_rounds_up_charge_not_down`（ceil 算术）、`test_settle_refunds_whole_remainder_of_discounted_charge`、`test_sections_at_charge_baseline_refunds_only_new_chapters`、`test_job_refund_ignores_stale_written_when_ledger_present`。 |
| 退款失败可重试 | Phase 1 `T-REFUND-003`（`refund_charged_job` 注入失败 → claim 释放、无部分退款、重试成功）、`T-REFUND-004`（`settle_pending_charge` 注入失败 → marker 重置 pending、重试成功）、既有 `test_refund_failure_emits_event_and_leaves_claim_retryable`、`test_failed_refund_is_retried_once_by_reconcile`。 |
| claim/lock 顺序一致 | `refund_charged_job` 与 `_settle_marker_refund` 均 job→marker→user；异常路径释放 claim/marker 并 flush 后抛出，由 `session_scope()`/`begin_nested()` 决定提交边界。 |
| 子账号/删除账户退款归属 | `test_deleted_subaccount_refunds_to_billing_account`、`test_reconcile_refunds_parent_after_sub_account_deleted`。 |
| 取消/失败竞态单一归属 | `test_cancel_refunds_once_even_if_fail_job_repeated`、`test_fail_job_vs_worker_finalize` 系列、`test_mark_job_refund_settled_is_single_owner`。 |
| 已结算 marker 不被二次处理 | `clear_job_marker` 将 marker 置 `cleared` 且 refunded_credits=0；`reconcile_pending_charges` 仅扫描 `status='pending'` 且心跳过期的 marker。 |

## 3. 改动

无。`git diff` 中退款相关代码保持基线状态。

## 4. 验证结果

复用 Phase 1 全量回归结果（本阶段未改代码，无需重跑）：

- Phase 1 `tests/test_v0341_financial_fault_injection.py`：6 passed（含 T-REFUND-003/004）
- 关联退款既有回归：75 passed
- 后端全量：2589 passed / 1050 skipped，0 failures
- 真实 PostgreSQL：1063 passed / 1 skipped，0 failures

## 5. 阶段结论

**Phase 2 完成。** 退款安全门禁逐项通过，既有实现与测试充分，无需重复改造。剩余 P0（GAP-01 主动对账、GAP-02 恢复演练、GAP-03 账务对账）进入 Phase 3+。
