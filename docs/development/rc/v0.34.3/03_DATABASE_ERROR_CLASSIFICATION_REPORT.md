# v0.34.3 数据库异常精确分类报告

## 结论

PASS（SQLite 真实约束 + PostgreSQL 环境验证）。

## 修改文件

- `bidcraft/services/payment_reconciliation.py`
- `tests/test_v0343_reconciliation_error_classification.py`
- `tests/test_v0343_reconciliation_session_recovery.py`

## 原有行为

`_isolated_error_result()` 将所有 `IntegrityError` 一律分类为 `TRANSACTION_ID_CONFLICT`，可能把外键、非空、CHECK、其他唯一约束冲突误报为交易号冲突，并掩盖真实数据库故障。

## 修改后行为

新增公开分类器 `classify_reconciliation_exception(db, order, exc, *, txn='', batch_id='')`：

| 异常条件 | 分类 | retryable |
|---|---|---|
| `_transaction_owner()` 证明交易号属于其他订单 | TRANSACTION_ID_CONFLICT | False |
| 其他 IntegrityError（含 FK / NOT NULL / CHECK / 其他唯一约束） | DATABASE_ERROR | True |
| PaymentError / TimeoutError | PROVIDER_ERROR | True |
| BillingError / SQLAlchemyError / PendingRollbackError | DATABASE_ERROR | True |
| ValueError / TypeError / KeyError | VALIDATION_ERROR | False |
| 其他 | UNKNOWN_ERROR | False |

- 只有证据查询确认"交易号已被其他订单占用"才返回冲突；无证据一律 `DATABASE_ERROR`。
- `_safe_error_summary()` 对数据库 URL、Bearer、password/token/secret/authorization 赋值脱敏，避免日志/API 泄漏。
- SAVEPOINT 回滚后若 Session 处于失败状态（`PendingRollbackError` / `not db.is_active`），批次将剩余订单标记为 `DATABASE_ERROR/batch_aborted`，不再继续执行无效 SQL。

## 测试证据

```bash
.venv/bin/pytest -q tests/test_v0343_reconciliation_error_classification.py \
  tests/test_v0343_reconciliation_session_recovery.py
```

结果：17 passed。
覆盖：真实交易号冲突、其他唯一约束、外键、NOT NULL、CHECK、Provider 超时/连接失败、金额非法、未知异常、凭据脱敏、commit_verified 外部 Session 语义、SQLite 会话恢复。
PostgreSQL 侧通过 `tests/postgres/` 现有并发支付对账与本次交易号冲突用例回归（见 11_CI_AND_TEST_MATRIX_REPORT.md）。

## Migration

无。
