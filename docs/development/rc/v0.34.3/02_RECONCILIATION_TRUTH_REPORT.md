# v0.34.3 对账统计真实性报告

## 结论

PASS（本地真实数据库事务验证）。

## 修改文件

- `bidcraft/services/payment_reconciliation.py`
- `tests/test_v0343_reconciliation_truth.py`
- `tests/test_v0343_reconciliation_dry_run.py`
- `tests/test_v0343_reconciliation_concurrency.py`

## 原有行为

- `OrderReconciliation._derive_result()` 将 A 状态直接映射为 `SUCCESS`；dry-run 与非 dry-run 共用该语义。
- `reconciled = bool(mark_paid(...))`，未等待外层事务提交即报告入账成功。
- 批次报告 `reconciled = result_counts["SUCCESS"]`，把 dry-run 模拟入账统计为真实入账。

## 修改后行为

- `OrderReconciliation` 新增互斥字段 `reconciled_now` / `already_reconciled` / `would_reconcile` / `commit_verified`，由 `set_outcome()` 统一维护，旧字段 `reconciled` 保持兼容并跟随 `reconciled_now`。
- dry-run 命中支付成功时：`would_reconcile=True`、`reconciled_now=False`、无订单/余额/流水/交易号写入；已支付订单仍报告 `already_reconciled=True`。
- 非 dry-run 复用 `billing.mark_paid()`；仅在其返回 True 且事务提交完成后才保留 `reconciled_now=True`。
- `reconcile_all(db=None)` 自管理事务：提交失败时将所有企图入账项降级为 `DATABASE_ERROR/COMMIT_FAILED`；提交成功后用 `CreditTransaction(ref_type='order', ref_id=...)` 真实条数复核，不一致降级为 `LEDGER_VERIFICATION_FAILED`。
- 批次统计严格由三个布尔字段求和：`reconciled`、`already_reconciled`、`would_reconcile`；新增 `outcome_counts`、`batch_aborted`、`commit_verified`；`processed == len(results)` 以显式 `RuntimeError` 校验守恒。
- 调用方传入外部 Session 时 `commit_verified=False`，不擅自提交调用方事务。

## 事务与资金安全

- 不新增、不绕过 `billing.mark_paid()`。
- 不直接修改余额、不绕过 Ledger。
- 交易号唯一约束 `uq_recharge_orders_transaction_id_nonempty` 保持不变。
- 单笔仍使用 SAVEPOINT 隔离，异常不污染下一笔。

## 测试证据

```bash
.venv/bin/pytest -q tests/test_v0343_reconciliation_truth.py \
  tests/test_v0343_reconciliation_dry_run.py \
  tests/test_v0343_reconciliation_concurrency.py \
  tests/test_v0341_payment_reconciliation.py \
  tests/test_v0342_payment_reconciliation.py
```

结果：全部通过（含 5 轮 SQLite 双线程同交易号竞争：最多一笔 paid，余额与流水一致）。
覆盖：正常入账、dry-run 零副作用、已支付订单、mark_paid 返回 False、提交失败降级、并发补单、守恒断言。

## 已知限制

- `reconcile_all(db=None)` 的提交后复核依赖同一数据库引擎；若提交后验证查询本身失败，保守降级所有入账结果，不虚报成功。
- 多进程并发分配仍依赖数据库唯一约束兜底；进程内没有全局入账锁（符合资金安全要求）。

## Migration

无新增 Migration（本报告范围内）。
