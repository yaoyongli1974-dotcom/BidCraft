# Outbox 回写原子性报告（机器生成）

## 状态机（以真实代码为准）

实际持久化：`PENDING / RETRY_WAIT → CLAIMED → DELIVERED / RETRY_WAIT / DEAD_LETTER`。
`SENDING`、`CANCELLED` 仅为历史枚举，**不会**被代码写入数据库。
`CLAIMED` 覆盖从抢占到回写的完整发送过程（HTTP 在事务外执行），崩溃/超时后由租约过期恢复。
不宣称 Webhook 网络投递 Exactly-once；Event ID 是接收端幂等键。

## fencing 实现

`mark_delivered()` / `mark_failed()` / `release_claim()` 共用 `_fencing_conditions()`：
`id + claim_token + claimed_by + status=CLAIMED + claim_expires_at > now`。
最终 UPDATE 必须 `rowcount == 1`；否则返回 False 并递增
`bidcraft_alert_outbox_stale_writeback_prevented_total`。成功/重试/Dead Letter 指标只在
状态真正落库后递增。`deliver_one()` 改为依据回写返回值报告状态，旧 Worker 不再报 DELIVERED。
PostgreSQL 与 SQLite 使用同一套 SQLAlchemy 条件，行为一致；API、Event ID 与 Outbox 结构兼容。

## 并发场景

A 旧 Worker 成功回写、B 旧 Worker 失败回写、C 旧 Worker 释放租约、D 多 Worker 真实竞争：
SQLite（`tests/test_v0345_outbox_atomic_fencing.py`）与 PostgreSQL
（`tests/postgres/test_v0345_outbox_fencing_pg.py`）均覆盖。
