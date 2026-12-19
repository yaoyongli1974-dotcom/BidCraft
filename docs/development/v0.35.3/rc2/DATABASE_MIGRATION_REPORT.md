# RC2 数据库迁移与兼容性报告（DATABASE_MIGRATION_REPORT）

日期：2026-12-19

## 1. 本轮是否新增迁移

**否。** `bidcraft/models.py` 与 `bidcraft/migrations/versions/` 在本轮无变化（`git diff 1a44ec7..HEAD -- bidcraft/models.py bidcraft/migrations` 为空）。
Alembic 单 head 保持 `0032_final_deliveries`（down_revision `0031_anonymization_fk_integrity`）。

## 2. 现有迁移矩阵复验

| 验证 | 命令 | 结果 |
|---|---|---|
| SQLite 空库升级 / 单 head / 0031+0032 FK 与孤儿保护 | `.venv/bin/python -m pytest tests/test_alembic.py` | 全通过（含 0031 孤儿保留、幂等、downgrade→upgrade；0032 表/索引/唯一约束） |
| SQLite 历史库兼容（0024 旧库升级） | `tests/test_v0344_migration_compat.py` | 通过（动态读取 head） |
| PostgreSQL 迁移全套（含 0031/0032/降级升级/孤儿跳过） | `BIDCRAFT_TEST_PG_URL=postgresql+psycopg://postgres:<pw>@127.0.0.1:55440/bidcraft_rc2_test .venv/bin/python -m pytest -q -o addopts="" tests/postgres` | **1053 passed, 3 skipped** |

PostgreSQL 环境：docker 容器 `xm-pg-v091`（postgres:17）127.0.0.1:55440，独立测试库 `bidcraft_rc2_test`（测试前 DROP/CREATE，不触碰任何生产库）。

## 3. 新状态/字段使用

`final_deliveries` 表（0032）已有的列被复用：`status`（新增取值流转：`approved`/`recovery_required` 由 `recover_final_delivery` 驱动）、`published_path`/`published_sha256`、`active_key`（条件 UPDATE 抢占）、`rejection_reason`、`updated_at`。未新增列。
唯一约束 `uq_final_delivery_active(project_id, active_key)`、`uq_final_delivery_version(project_id, version)` 用于并发发布/恢复保护。

## 4. 已知说明

* `recover_final_delivery` 的 `mark_recovery_required` 分支在抛错前显式 `db.commit()`（路由的 `session_scope` 在异常路径会回滚，必须提前落库状态与审计）；属单条记录的短事务，不影响其他数据。
* 无数据删除迁移；无清空业务表的操作。
