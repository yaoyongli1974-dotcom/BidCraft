# v0.34.3 告警分布式状态一致性报告

## 结论

PASS（SQLite + 真实 PostgreSQL 17 均有真实执行证据）。

## 实现范围

- `bidcraft/models.py`：新增 `AlertStateRow`、`AlertEventRow`、`ALERT_EVENT_TYPES`。
  - `AlertStateRow.fingerprint` 为主键，唯一约束真实生效。
  - 字段：`status`、`metric`、`labels`、`severity`、`current_value`、`threshold`、
    `first_seen_at`、`last_seen_at`、`last_notified_at`、`resolved_at`、
    `notification_owner`、`notification_lease_until`、`ack_by`、`ack_at`。
  - `AlertEventRow` 记录 `FIRING/REPEAT/RESOLVED/NOTIFICATION_FAILED/ACKNOWLEDGED`。
- `bidcraft/observability.py`：新增数据库分支 `_check_alerts_db()`，`check_alerts(db, ...)`
  在传入 Session 时使用持久化状态；保留原有无 DB 分支与全部公开签名。
  - 租约身份：进程 UUID + 线程 ID；条件 UPDATE 抢占，默认 30 秒
    （`BIDCRAFT_ALERT_LEASE_SECONDS` 可覆盖），过期可接管。
  - Webhook 严格在数据库事务外发送；结果写回按 `notification_owner == worker` 限定。
  - 失败写 `NOTIFICATION_FAILED` 且不推进 `last_notified_at`，下次立即重试。
  - 事件裁剪：每 fingerprint 50 条、全局 2000 条；状态上限 1000 条。
- `bidcraft/api/routes/admin.py`：新增 4 个管理员接口（均 `require_super`）：
  - `GET /admin/alerts`
  - `GET /admin/alerts/{fingerprint}`
  - `GET /admin/alerts/{fingerprint}/events`（分页）
  - `POST /admin/alerts/{fingerprint}/acknowledge`（记录操作人 + 审计）
- `bidcraft/migrations/versions/0019_alert_lifecycle.py`：幂等 upgrade/downgrade，
  SQLite/PostgreSQL 兼容，建表 + 8 个索引，不修改历史迁移。

## 生命周期语义

```text
NORMAL -> FIRING -> RESOLVED -> FIRING（新生命周期）
             |         |
             +-- REPEAT（达到重复间隔）
```

- fingerprint 由规则身份与有界 labels 稳定派生，不含时间戳/随机数。
- 同一告警在有效租约期间只由一个 Worker 发送通知。
- Webhook 不保证 exactly-once；采用持久化事件 + 租约 + at-least-once 语义。
- Webhook 超时/500 不阻塞业务，不阻塞 Worker，失败持久化并记录脱敏日志。

## 测试证据

| 命令 | 结果 |
|---|---|
| `pytest tests/test_v0343_alert_*.py --disable-warnings` | 19 passed |
| `env -u BIDCRAFT_TEST_PG_URL pytest tests/postgres/test_v0343_alert_pg.py tests/test_v0343_alert_*.py --disable-warnings` | 19 passed, 4 skipped（PG opt-in） |
| `BIDCRAFT_TEST_PG_URL='...' pytest tests/postgres/test_v0343_alert_pg.py --disable-warnings` | 4 passed（真实 PG 17） |
| 回归批次（新告警 + v0341/v0342 observability + alembic + 迁移矩阵 + admin/schema/api/authorization） | 83 passed |
| `ruff check bidcraft tests scripts` | All checks passed |

测试覆盖：多 Worker 同时触发仅一个抢占、通知前/后崩溃、租约过期接管、
Webhook timeout/500、恢复通知、恢复后重触发、DB 重启后状态仍在、两独立进程共享状态。

## 限制

- 告警状态持久化依赖调用方传入 DB Session；无 DB 的旧调用路径仍为进程内状态（保持 v0.34.2 兼容）。
- 一次 PG 并发运行中出现过因同库并行 TRUNCATE 导致的偶发失败；随后连续 3 次重跑全绿，已记录未隐瞒。
- 多实例 at-least-once 通知可能重复；接收端需实现幂等键（事件 ID 已随请求传递）。
