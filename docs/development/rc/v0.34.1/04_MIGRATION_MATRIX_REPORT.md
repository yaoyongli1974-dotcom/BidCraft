# BidCraft v0.34.1 阶段 4：数据库迁移兼容矩阵报告

> 对应基线报告遗留问题 **V0341-GAP-09（P2，迁移兼容矩阵未显式化）**。
> 本阶段新增迁移矩阵测试（SQLite + 真实 PostgreSQL），**未改动历史迁移 0001–0018**。

## 1. 范围

建立 v0.33.x → v0.34.1 迁移兼容矩阵，覆盖：

- 空库初始化（SQLite / PG）
- 历史数据（recharge orders paid/pending、credit transactions、redeem codes、空 checksum 的 user_docs、Jobs、PendingCharge、GenerationLease、企业/成员数据）
- 升级到 head 后再 downgrade 到 0016 再升级回 head 的往返幂等
- 0017 迁移对重复非空 transaction_id 的阻断
- CI 迁移 job 不得跳过（既有 CI postgres job 已 gate skipped==0，本阶段不改 CI）

## 2. 关键发现：空库契约

`0001_baseline.py` 是刻意留空的迁移（无 DDL），`0002_quote_basis.py` 直接 `inspect(bind).get_columns("boq_quote_versions")` 假设表已由 `create_all` 建立。因此：

- **纯 `alembic upgrade head` 在真正空库上不受支持**（会在 0002 抛 `NoSuchTableError`）。
- 系统真实空库契约是 `init_db()`（先 `Base.metadata.create_all` 再 stamp/upgrade）——这是既有生产部署路径，非本轮缺陷。
- 迁移矩阵测试据此调整为「`init_db()` 建空库 → 断言 head 结构」，并记录该契约，避免误判为回归。

## 3. 实际改动（仅测试）

### 3.1 `tests/test_v0341_migration_matrix.py`（SQLite，3 用例）

| 用例 | 覆盖 |
|---|---|
| `test_matrix_empty_db_upgrades_to_head` | 空库 `init_db()` → version=`0018_file_checksums`、10 张关键表齐全、`user_docs.checksum` 列存在、部分唯一索引 `uq_recharge_orders_transaction_id_nonempty` 存在 |
| `test_matrix_v033x_history_to_v0341_and_roundtrip` | downgrade 0016 → 写入历史数据 → upgrade head → 数据完好 → downgrade 0016 → 再 upgrade head → 数据仍完好 |
| `test_matrix_0017_rejects_duplicate_transaction_id` | 历史数据含两个相同非空 transaction_id → upgrade 0017 抛错且版本停在 0016 |

`_raw_insert` 辅助函数按 `Base.metadata` 自动补齐所有 NOT NULL 且无 server_default 的列（Integer→0、Boolean→False、DateTime→固定时间、JSON→`{}`、其它→空串），避免测试硬编码 40+ 列。`_assert_history_intact` 不检查 0016 阶段尚不存在的 `checksum` 列（该列仅在 head 状态断言）。

### 3.2 `tests/postgres/test_v0341_migration_matrix.py`（真实 PG，1 用例）

`test_pg_migration_matrix_v033x_history_roundtrip`：upgrade head → 断言 checksum/唯一索引存在 → downgrade 0016 → 断言不存在 → 写入历史数据 → upgrade head → 断言存在且数据完好 → downgrade 0016 → 再 upgrade head → 数据仍完好；`finally` 始终 upgrade head，避免污染同库其它用例。

> 调试记录：首轮 PG 用例因手写 INSERT 漏 NOT NULL 列（`display_name`）失败，改为复用 SQLite 版 `_raw_insert` 后通过；`_assert_intact` 中的 checksum 断言因 downgrade 后列不存在而移除。

## 4. 迁移兼容矩阵

| 场景 | SQLite | PostgreSQL | 结果 |
|---|---|---|---|
| 空库 → head（`init_db()`） | ✅ 新用例 | 由既有 `init_db()` 路径覆盖 | PASS |
| v0.33.x（0016）+ 历史数据 → head | ✅ 新用例 | ✅ 新用例 | PASS |
| head → 0016 → head 往返幂等，数据完好 | ✅ 新用例 | ✅ 新用例 | PASS |
| 0017 重复非空 transaction_id 阻断 | ✅ 新用例 | 由 0017 PG 既有测试覆盖 | PASS |
| 0017/0018 reversible + idempotent | 既有 `test_alembic.py` | 既有 `tests/postgres/test_v032_migrations.py` | PASS |
| CI 迁移 job 不跳过 | — | CI postgres job gate skipped==0 | PASS |

## 5. 验证结果

- 新增迁移矩阵用例：**4 passed**（SQLite 3 + PG 1）
- 关联回归（`test_alembic.py` / `test_clock.py` / `test_api_package.py` / PG `test_v032_migrations.py`）：**27 passed**
- 全量回归：后端 **2611 passed / 1051 skipped / 2 warnings**（基线 2583 + Phase1 6 + Phase3 19 + Phase4 SQLite 3；skip +1 为新增 PG 用例在无 PG URL 时跳过），EXIT=0
- 真实 PostgreSQL：**1064 passed / 1 skipped**（+1 为新增 PG 迁移用例），EXIT=0
- 前端：68 files / 499 tests passed，build 通过

输出：`/home/yao/v0341_phase4_{full,pg,web}.out`。

## 6. 风险与后续

- 历史数据写入使用「中性值补齐 NOT NULL 列」的合成数据，未覆盖生产真实历史数据的所有组合；但往返幂等与唯一约束阻断已验证。
- 纯 `alembic upgrade head` 空库不受支持是既有设计约束，已在报告中明示，避免后续误操作；未在 CI 中新增该不支持场景的 job。
- V0341-GAP-09 已关闭。

## 7. 阶段结论

**Phase 4 完成。** 迁移兼容矩阵以 SQLite + 真实 PG 测试显式化，未改动历史迁移；全量回归三绿。
