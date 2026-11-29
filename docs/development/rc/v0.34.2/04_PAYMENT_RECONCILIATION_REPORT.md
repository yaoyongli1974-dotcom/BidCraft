# BidCraft v0.34.2 支付对账异常隔离报告

## 改造

- 交易号归属预检：远端 SUCCESS 时检查 `transaction_id` 是否已绑定其他 `RechargeOrder`；命中则返回 `TRANSACTION_ID_CONFLICT`，绝不入账，数据库部分唯一索引 `uq_recharge_orders_transaction_id_nonempty` 未削弱。
- 空交易号 SUCCESS → `VALIDATION_ERROR/missing_transaction_id`，不入账。
- `IntegrityError`：批次内交由 SAVEPOINT 回滚；独立调用 `db.rollback()` 后用 `db.get()` 安全重读，区分幂等成功（ALREADY_RECONCILED）、交易号冲突、DATABASE_ERROR(retryable)。未知 DB 错误绝不视为支付成功。
- `_query()` 隔离全部 Provider 异常，非法响应 → VALIDATION_ERROR；未知状态不入账。
- 每笔订单独立 `db.begin_nested()` SAVEPOINT + try/except；Provider 查询在数据库事务外；单笔失败不影响已入账订单与后续订单。
- 资金入账始终复用 `billing.mark_paid()` 条件 UPDATE，未新增入账路径，未直接改余额/账本。
- 结果字段：`order_id/result/reason_code/reconciled/error_class/retryable`；批次统计新增 `total/processed/reconciled/already_reconciled/not_paid/pending/failed/conflict/retryable/started_at/finished_at/duration_ms/batch_id`。
- 结构化日志含 timestamp/event/component/operation/result/reason_code/request_id/order_id/batch_id/duration_ms。

## 证据

```
.venv/bin/pytest -q tests/test_v0342_payment_reconciliation.py tests/test_v0341_payment_reconciliation.py
32 passed
```

覆盖：正常入账、重复对账幂等、跨订单交易号冲突、唯一约束冲突回滚与安全重读、首笔异常第二笔继续入账、Provider 超时/错误、非法响应、未支付/已退款、SQLite 双线程同交易号竞争（最多一次入账、余额一致）。真实 PostgreSQL 交易号竞争由 PG 全量套件与恢复演练覆盖。
