# v0.35.3 数据库迁移报告（DATABASE_MIGRATION_REPORT）

日期：2026-12-18
分支：`feat/v0.35.0-competitive-upgrade`（基线 `d75298d`）

## 1. Alembic 版本链

```
... → 0030_quality_remediation
    → 0031_anonymization_fk_integrity  (修订，revision id 不变；down 0030)
    → 0032_final_deliveries            (新增；down 0031_anonymization_fk_integrity)  ← 单 head
```
- 单 head 验证：`Head schema 0032_final_deliveries`（`tests/test_alembic.py`、`tests/test_v0344_migration_compat.py` 的动态 head 断言均通过）。
- 未修改任何已发布迁移（0025—0030 未变）；未删除任何业务数据。

## 2. 0031 修订（commit 2d44c38）

| 项 | 内容 |
|---|---|
| 语义 | SQLite 与 PostgreSQL 同一策略：逐外键 `_orphan_count` → 无孤儿建约束（`created`）、有孤儿跳过（`skipped_orphans`）+ `logger.warning`；不删历史数据 |
| 新表 | `anon_fk_migration_results`（id, migration, direction, dialect, table_name, parent_table, local_column, ref_column, orphan_count, result, detail JSON, created_at）——记录每条外键处理结果与 `foreign_key_check_ok/violations`；downgrade 保留 |
| SQLite 重建 | `_rebuild_table_authoritative(..., keep_fks=)` 仅保留合法外键子集；行数计数 fail-closed；异常清理临时表；`try/finally` 恢复 `PRAGMA foreign_keys` |
| PG | 逐外键 `ADD CONSTRAINT`（无孤儿）+ 跳过（有孤儿）；结果入库 |
| 幂等 | 重复 upgrade：外键已存在 → `already_present`，不重建；downgrade 移除满足 `EXPECTED_FKS` 的外键，再 upgrade 恢复 |

测试（SQLite `tests/test_alembic.py` 30 项、真实 PostgreSQL `tests/postgres/test_v0350_fk_integrity.py` 4 项）覆盖：
- A 无孤儿 → 约束建立、`PRAGMA foreign_key_check` 无违规
- B 有孤儿（全表/部分）→ 数据保留、仅坏外键跳过、结果表记录孤儿数与结果
- C SQLite 重建中途异常 → 临时表清理、原表完好、`PRAGMA foreign_keys` 恢复为进入前值
- D PG 无孤儿 → 约束建立
- E PG 有孤儿 → 约束跳过、数据保留、结果入库
- F 重复迁移 / downgrade → upgrade 保留数据

## 3. 0032 新增（commit 527fe0b，修正 681394f）

`final_deliveries` 表：
```
id String(36) PK
project_id FK projects.id ON DELETE CASCADE (indexed)
status String(16)          generating|candidate|validating|approved|published|rejected|failed|recovery_required
file_format String(12)     docx|pdf
version Integer            UNIQUE(project_id, version)  uq_final_delivery_version
active_key String(32) NULL UNIQUE(project_id, active_key)  uq_final_delivery_active
filename, sha256, size
candidate_path, published_path, published_sha256
artifact_id FK delivery_artifacts.id ON DELETE SET NULL
quality_report_id FK quality_reports.id ON DELETE SET NULL
qa_check_id FK delivery_qa_checks.id ON DELETE SET NULL
anonymization_sha256 NULL
forced Boolean NOT NULL DEFAULT false   (sa.false() — SQLite 0 / PG false)
force_reason, rejection_reason
actor String(80)
created_at, approved_at, published_at, updated_at
Index ix_final_deliveries_project_status (project_id, status)
```
- ORM 定义 `bidcraft/models.py::FinalDelivery`（与迁移逐列一致）。
- `forced` 默认值：初版 `server_default=sa.text("0")` 在 PostgreSQL 报
  `DatatypeMismatch: column "forced" is of type boolean but default expression is of type integer`，改为 `sa.false()` 后 PG 全部通过（commit 681394f）。
- 迁移幂等：`inspect(bind).get_table_names()` 判表存在则跳过建表；downgrade 删索引 + 表。

## 4. 迁移测试命令与结果

```
# SQLite
.venv/bin/python -m pytest -q tests/test_alembic.py                 → 30 passed
.venv/bin/python -m pytest -q tests/test_v0344_migration_compat.py  → passed

# PostgreSQL 17 (docker, 127.0.0.1:55432, db bidcraft_test)
BIDCRAFT_TEST_PG_URL=postgresql+psycopg://postgres:postgres@127.0.0.1:55432/bidcraft_test \
  .venv/bin/python -m pytest -q tests/postgres                      → 全部通过（含 6 个迁移回滚测试）
```
- PG 全链回滚测试（`test_v0313_migration_permissions.py::test_full_chain_downgrade_to_baseline_and_reupgrade_on_pg` 等）全部通过（修复 `sa.false()` 后 rc=0）。
- 空库安装：`init_db()`（create_all + `_migrate_columns` + stamp 0001 → upgrade head）在 `tests/test_alembic.py::test_fresh_db_*` 通过。
- v0.34.9 历史库升级：`tests/test_alembic.py` 旧库夹具与 `test_v0344_migration_compat.py` 通过。
- 历史数据保留：数据计数前后核对在 0031 测试中显式断言。

## 5. 风险

- `anon_fk_migration_results` 为迁移审计表，非模型表（无 ORM），`create_all` 不会建它，仅在迁移执行时创建；downgrade 保留。
- 0031 在 SQLite 上若两表都有孤儿，`_rebuild_table_authoritative` 会重建为无外键形态（保留全部现有合法外键子集：空集）；记录表留下每个外键的孤儿数和跳过原因，可追溯。
