# 迁移与 ORM 外键一致性报告（P1-03）

## 问题

- `models.AnonymizationJob.project_id` / `AnonymizationFinding.job_id` / `AnonymizationFinding.project_id` 声明外键，但 `0025_anonymization` 建表未声明外键 → ORM 与数据库不一致，删除项目/任务可能留下孤儿行。
- 直接改写已应用迁移不安全（旧库已执行 0025）。

## 修复

1. **0025 对齐 ORM**：新增表定义加入 `project_id → projects.id (CASCADE)`、`job_id → anonymization_jobs.id (CASCADE)`、`project_id → projects.id (CASCADE)`；`_reorder()` 改为保留外键的列克隆（避免 SQLAlchemy `Column.copy()` 废弃告警）。
2. **0031_anonymization_fk_integrity**：幂等补齐缺失外键
   - 先 `inspect()` 判存，已有正确外键直接跳过；缺列/缺表安全返回。
   - SQLite：按 ORM 模型建 `<table>__fk_rebuild` → 复制数据 → 删旧表 → 改名 → 重建模型索引；重建期间 `PRAGMA foreign_keys=OFF/ON`。
   - PostgreSQL：`ADD CONSTRAINT ... ON DELETE CASCADE` / downgrade `DROP CONSTRAINT`。
   - 存在孤儿行时**不删除业务数据**，跳过该约束并记录 warning（fail-open 为“数据优先”，由测试覆盖正常无孤儿路径）。
   - downgrade 只移除外键，保留数据。
3. **模型当晚修正**：`AnonymizationFinding.project_id` 由普通 `String(36)` 改为 `ForeignKey("projects.id", ondelete="CASCADE")`，与迁移一致。

## 验证

- `tests/test_alembic.py::test_0031_legacy_tables_without_fks_get_constraints_and_cascade`：模拟旧库（无外键）→ upgrade head → 两个外键存在、数据完整、幂等、downgrade→upgrade 往返、单 head。
- `tests/test_alembic.py::test_0031_create_all_matches_orm_foreign_keys`：新建库 `create_all` 的外键集合与 ORM 完全一致。
- `tests/test_alembic.py` 全量 17 passed；`tests/test_v0344_migration_compat.py` 通过。
- PostgreSQL：`tests/postgres/test_v0350_fk_integrity.py` 3 passed（真实 PG：head 外键集合与 ORM 一致、CASCADE 删除 job 清 findings、删除项目清任务、downgrade/upgrade 数据保留）；`tests/postgres` 全量 **1052 passed, 3 skipped**。

## 限制

- 孤儿行场景选择不删数据（仅跳过约束）。如生产库存在孤儿任务，需人工清理后再执行一次 upgrade 才能补齐该外键；报告会在迁移日志给出 warning。
