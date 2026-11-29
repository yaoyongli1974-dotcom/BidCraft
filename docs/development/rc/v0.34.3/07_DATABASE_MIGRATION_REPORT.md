# v0.34.3 数据库迁移报告

## 迁移清单

| Revision | 内容 | 来源 |
|---|---|---|
| `0019_alert_lifecycle` | `alert_states`、`alert_events` 表 + 8 索引 | Phase 4 |
| `0020_reconciliation_scan_cursor` | `reconciliation_scan_cursors` 表 + 索引 | Phase 1-3 |

- `0019` down_revision = `0018_file_checksums`（历史迁移未修改）。
- `0020` down_revision = `0019_alert_lifecycle`，最终 head 为 `0020_reconciliation_scan_cursor`。
- 两个迁移均为幂等 upgrade/downgrade（基于 `inspect()` 检查），支持 SQLite 与 PostgreSQL。
- 无数据删除、无既有列修改、无历史迁移改写。

## 必要性分析

- 告警去重原为进程内 `_ALERT_STATES`，多 Worker/重启后无法闭环，现有表无合适复用对象，
  因此新增轻量状态表与事件表。
- 扫描游标需要一个跨会话持久化的复合键位点，现有 `RechargeOrder` 字段不足以记录
  `last_created_at/last_order_id/cycle`，故新增单表，而非内存游标。

## 验证

- `ruff check bidcraft tests scripts`：All checks passed。
- 迁移 head 一致性：`tests/test_alembic.py`、`tests/test_v0341_migration_matrix.py`、
  `tests/postgres/test_v0341_migration_matrix.py` 已改为动态
  `ScriptDirectory.get_heads()`，不再硬编码 0018。
- `tests/test_v0341_restore_drill.py` 已改为导入 `EXPECTED_HEAD` 动态值。
- SQLite / PostgreSQL 迁移矩阵见 `11_CI_AND_TEST_MATRIX_REPORT.md` 的全量结果回填。

## 回滚策略

- downgrade 仅删除 v0.34.3 新增表/索引，不影响业务表与历史数据。
- 若需保留告警历史，可在 downgrade 前导出 `alert_events`；代码未自动删除业务数据。
