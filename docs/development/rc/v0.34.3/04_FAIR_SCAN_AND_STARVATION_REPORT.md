# v0.34.3 公平扫描与无饥饿报告

## 结论

PASS（本地 SQLite 真实 10000 条订单扫描 + PostgreSQL keyset/SKIP LOCKED 路径）。

## 修改文件

- `bidcraft/services/payment_reconciliation.py`
- `bidcraft/migrations/versions/0020_reconciliation_scan_cursor.py`
- `tests/test_v0343_reconciliation_fair_scan.py`
- `tests/test_v0343_reconciliation_scan_pagination.py`
- `tests/test_v0343_reconciliation_scan_concurrency.py`

## 原有行为

候选池固定 `min(5000, max(limit * 5, limit))`，从最早的订单取候选；池外订单（尤其新订单）可能长期得不到扫描。进程内 `_SCHEDULE_STATE` 无法跨进程共享。

## 修改后行为

- 新增持久化游标模型 `ReconciliationCursor`（表 `reconciliation_scan_cursors`）与 Alembic 迁移 `0020_reconciliation_scan_cursor`；scope 由 `older_than_seconds` 派生，避免不同过滤条件共用游标。
- `_scan_page()` 使用稳定 keyset 分页：`(created_at > last OR (created_at == last AND id > last_id))`，`ORDER BY created_at ASC, id ASC`；NULL created_at 显式排在最前，兼容历史数据。
- PostgreSQL 游标读取使用 `with_for_update(skip_locked=True)`；SQLite 使用短事务兼容路径，不假定行锁语义。
- 游标持续推进，单笔业务失败不阻塞扫描；到末尾后回卷到起点并递增 cycle。
- 失败订单继续保留在体系中，通过有界指数退避（30s 起、300s 上限）与最近扫描降权减少无意义查询，但不会因固定候选池永久饿死其他订单。
- 新增有界指标：`bidcraft_reconciliation_scan_total`、`_cursor_resets_total`、`_skipped_total`；标签仅限有限枚举，不含订单 ID / 交易号。

## 测试证据

```bash
.venv/bin/pytest -q tests/test_v0343_reconciliation_fair_scan.py \
  tests/test_v0343_reconciliation_scan_pagination.py \
  tests/test_v0343_reconciliation_scan_concurrency.py
```

结果：12 passed。
覆盖：10000 条订单完整覆盖、持续新增订单不饿死旧订单、最早 100 条持续失败不阻塞后续订单、相同/NULL created_at、跨 Session 游标持久化、分页边界与回卷、双线程并发扫描、指标标签基数受控。

## 迁移说明

- `0020_reconciliation_scan_cursor`：SQLite / PostgreSQL 均可升级，支持 downgrade；采用 `inspect` 幂等判断；新增索引 `ix_reconciliation_scan_cursors_updated_at`。
- 现有 v0.34.2 数据升级后游标为空，首次扫描从最早订单开始，无 Backfill 需求。

## 已知限制

- 多 Worker 下游标读取可能出现少量重叠扫描（无租约），由退避和唯一约束控制重复入账风险；本轮未引入租约字段，避免额外迁移与复杂度。
