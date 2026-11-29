# 专项十一：运行时指标与运维诊断

- 指标（低基数）：`bidcraft_reconciliation_schedule_failure_total` / `_backoff_seconds` / `bidcraft_reconciliation_lease_acquire_total` / `_expire_total` / `bidcraft_reconciliation_stale_worker_rejected_total`；告警侧 `bidcraft_alert_outbox_claim_total` / `_delivered_total` / `_retry_total` / `_dead_letter_total` / `_duplicate_claim_prevented_total` / `bidcraft_alert_outbox_delivery_latency_seconds`；DB 事务/锁/连接失败计数由既有 observability 框架承载。
- 只读 API：`GET /admin/reconciliation/health`、`GET /admin/alerts/outbox`、`GET /admin/alerts/outbox/health`、`POST /admin/alerts/outbox/{event_id}/replay`、`GET /admin/reliability/summary`；全部 require_super、分页、限长，不修改业务数据（重放除外且审计）。
- 指标/API 测试：`tests/test_v0344_reliability_api.py` 7 项通过（含匿名 401/403、敏感字段不泄漏）。
