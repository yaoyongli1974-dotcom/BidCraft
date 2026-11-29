# 专项二：对账调度失败状态持久化

## 实现

- 新表 `reconciliation_schedule_state(scope, order_id)` 复合主键：failure_count / next_retry_at / last_failure_at / last_failure_class / last_failure_reason(≤256) / last_success_at / schedule_updated_at；索引 `(scope, next_retry_at)`。游标表是 scope 级，无法承载逐订单退避状态，故为独立职责而非重复游标表。
- `bidcraft/services/reliability.py`：`BackoffPolicy`（base 30s，max 300s，cap 16，exponent cap 4，jitter 0.2，单向抖动保证不早于最小允许时间，时钟/随机函数可注入）；`classify_schedule_failure()` 基于异常类型与结果证据分类（NETWORK/DATABASE_TRANSIENT/RATE_LIMIT/TIMEOUT/PERMANENT_CONFIGURATION/INVALID_ORDER_STATE/UNKNOWN），未知采用保守退避。
- `record_schedule_failure()` 使用方言 upsert + `CASE` 原子递增计数（不超过上限）并在事务内写入 next_retry_at；`record_schedule_success()` 清空全部退避字段；DB 异常返回 False，不抛假成功。
- `payment_reconciliation.py`：候选订单加载 DB 状态，跳过 `next_retry_at > now`；成功/失败在每笔 SAVEPOINT 内写回；调度写失败标记 `schedule_write_failed=True` 且 `retryable=True`，不回滚已完成账务；`_finalize_report_after_commit()` 资金真实性语义保持。
- `_SCHEDULE_STATE` 仅短期进程内提示，DB 为权威；`reset_schedule_state()` 保留为 12 处旧测试兼容 shim。

## 验证

`tests/test_v0344_schedule_persistence.py` 12 项全部通过：持久化、重启恢复（注入时钟）、原子计数、成功重置、提前重试禁止、上限、抖动边界、临时/永久/未知错误分类、DB 写失败不虚报、旧游标数据迁移、多 Worker 一致性。
故障注入补充见 07 号报告。未进行真实数小时等待；时间通过 `now_fn` 注入。
