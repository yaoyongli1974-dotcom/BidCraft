# 专项八：数据库迁移

| Revision | Up | 内容 |
|---|---|---|
| 0021_v0344_schedule_lease | 0020_reconciliation_scan_cursor | 游标表 5 个租约列；新建调度状态表与索引 |
| 0022_v0344_alert_outbox | 0021_v0344_schedule_lease | alert_events.event_id + 唯一索引；新建 alert_outbox + 3 索引 |
| 0023_v0344_alert_archive | 0022_v0344_alert_outbox | 新建 alert_archive + 3 索引 |

- Alembic single head：`0023_v0344_alert_archive (head)`；未修改 0001–0020。
- 全部使用 inspect 守卫的幂等 upgrade；SQLite/PostgreSQL 兼容（方言 upsert 在应用层分流）。
- Downgrade：0023→0022、0022→0021、0021→0020 仅删除本轮新增对象；0022 降级会丢失 event_id 列（由设计确定，已在发版说明提示先备份）。不删除 alert_states / alert_events / cursors 核心数据。
- `tests/test_v0344_migration_compat.py` 9 项通过：Fresh、v0.34.2（0018）升级、v0.34.3 数据升级、旧游标数据保留、重复升级、停在 0022 后恢复、降级再升级、核心表保留、Outbox 列校验。历史 0002 迁移要求 create_all 基础表，测试用 `stamp 0020` 模拟历史库（既有项目限制，未改历史迁移）。
- PostgreSQL 升级/降级/中断恢复：**真实通过**。本地嵌入式 PG16.16 / PG17.12 执行 `tests/postgres`：1046 项/版（6 skip 有因）；新增 `test_postgres_v0344_downgrade_and_upgrade` 在两版各通过（0023→0020→0023）；JUnit 见 `artifacts/pg16-junit.xml`、`artifacts/pg17-junit.xml`、`artifacts/pg{16,17}-reliability-junit.xml`。
