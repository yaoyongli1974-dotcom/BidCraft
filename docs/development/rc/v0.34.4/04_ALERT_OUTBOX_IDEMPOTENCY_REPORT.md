# 专项四：告警通知幂等投递

## 实现

- `bidcraft/services/alert_delivery.py`：UUID4 `event_id` 在业务事务内随 `AlertEventRow` + `AlertOutbox` 一起提交；payload 上限 8192B、字段脱敏；`create_durable_event()` 原子写入。
- 实际持久化状态机：`PENDING / RETRY_WAIT → CLAIMED → DELIVERED / RETRY_WAIT / DEAD_LETTER`。`SENDING`、`CANCELLED` 仅存在于历史枚举 `OUTBOX_STATUSES`，代码不会写入数据库；不得据此声称已持久化 SENDING 或网络 Exactly-once。`CLAIMED` 覆盖“抢占成功到回写前”的完整发送过程（HTTP 在事务外执行），不是单独的发送中状态；崩溃/超时后由租约过期恢复。`claim_outbox()` 原子条件 UPDATE + rowcount，可恢复过期 CLAIMED；`verify_claim()` token+owner+status+expiry 校验；v0.34.5 起 `mark_delivered()` / `mark_failed()` / `release_claim()` 的回写 UPDATE 全部带 fencing 条件并检查 `rowcount == 1`，旧 Worker 不能写回或释放新 Worker 的租约。
- 有界退避（指数 + jitter + Retry-After 上限 60s，最多 6 次）；错误分类区分 408/429/5xx/网络/超时/TLS/401/403/永久 4xx；`replay_dead_letter()` 保留原 Event ID 并写 AuditLog `alert.outbox_replay`。
- Webhook 头：`X-BidCraft-Event-ID/-Event-Type/-Delivery-Attempt/-Signature`；HMAC-SHA256 over `event_id.event_type.canonical_json`，密钥仅来自环境变量 `BIDCRAFT_ALERT_WEBHOOK_SECRET`，不落库、不记录日志；URL 凭证脱敏，响应与错误摘要限长。
- `check_alerts(..., durable=True)` 将 AlertState 更新、AlertEvent 与 Outbox 写入放在同一事务，并由 `drain_outbox_once()` 短事务抢占后事务外投递；管理员端点 `POST /admin/alerts/outbox/dispatch` 为受 RBAC 保护的生产触发入口（默认 v0.34.3 行为保持不变）。
- 明确语义：**不宣称网络 Exactly-once**。Event ID 为接收端幂等键，接收端需在同一事务内持久化去重结果。

## 验证

`tests/test_v0344_alert_outbox.py` 24 项 + `tests/test_v0344_reliability_faults.py` 中投递故障矩阵通过；覆盖事务原子性、重试相同 ID、双 Worker 抢占、过期恢复、stale fencing、成功持久化、崩溃后恢复、429/5xx/超时/TLS/4xx、签名校验、密钥不泄漏、payload 限制、迁移。旧 v0.34.3 告警测试全部回归通过。
