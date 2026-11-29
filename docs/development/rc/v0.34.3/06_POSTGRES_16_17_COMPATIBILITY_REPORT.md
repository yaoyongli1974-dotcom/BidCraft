# v0.34.3 PostgreSQL 16/17 备份恢复兼容矩阵报告

Commit：以本 RC 最终提交为准（代码提交见 `01_BASELINE_AND_CHANGELOG.md`）。
基线：v0.34.2 / `3094baa8d040faa5100926fe0b921461e4707d64`。

## 1. 目标与范围

将 v0.34.2 的“单一 PG 恢复成功案例”扩展为 **pg_dump 客户端 × PostgreSQL 服务端** 的四组矩阵：

| 组合 | pg_dump | 服务端 | 目标 |
|---|---|---|---|
| A | PG16 | PG16 | 同版本恢复 |
| B | PG17 | PG17 | 同版本恢复 |
| C | PG17 | PG16 | 新客户端 → 旧服务端 |
| D | PG16 | PG17 | 旧客户端 → 新服务端 |

每组均执行：独立一次性数据库 → migration → 真实业务数据 → 备份 ZIP → manifest 与 SHA256 校验 → 真实恢复 → migration head / 行数 / 关联 / 密钥 / API smoke → 清理。

## 2. 实际改动

### `bidcraft/services/restore_drill.py`

- 新增显式兼容规则引擎：`PgDumpCompatRule`、`PG_DUMP_COMPAT_RULES`、`KNOWN_PG_SET_PARAMETERS`。
- `_compat_dump_for_server()` 重写为带 `source_version` / `target_version` / `events` 的显式规则匹配；只过滤**已知安全且不改变业务语义**的语句（如 PG17 dump 中的 `SET transaction_timeout`），未知不兼容语句直接 `DrillError`，不再静默删除。
- `COPY ... FROM stdin` 数据段原样保留，不参与规则匹配。
- SHA256 在转换**之前**对原始 dump 校验；兼容副本写入临时恢复目录。
- `EXPECTED_HEAD` 由 `_alembic_head()` 从 Alembic 单一 head 动态推导，不再硬编码，兼容 0019/0020 新迁移。
- `run_postgres_restore_drill()` 报告新增六个字段：
  `pg_dump_version`、`postgres_server_version`、`source_database_version`、
  `target_database_version`、`migration_head`、`backup_created_at`；
  另含 `manifest_version_fields_missing`、`compatibility_rules_applied`。

### CI

- `.github/workflows/ci.yml` 新增 `postgres-compat-matrix` job，四个并行 leg：
  `pg-compat (16→16)`、`pg-compat (17→17)`、`pg-compat (17→16)`、`pg-compat (16→17)`。
- 每个 leg 独立数据库、独立 JUnit artifact、硬断言 `tests == 1 / skipped == 0 / failures == 0`。
- ci-report 的 `needs` 与 `--job postgres-compat-matrix=$J_PG_COMPAT` 均接入；四个 `--suite` 条目缺失任一组合即 **INCOMPLETE**。
- 原 postgres job 通过 opt-in 文件排除规则忽略矩阵用例，避免重复执行。
- 无 `continue-on-error`。

## 3. 测试与证据

| 项 | 命令 | 结果 |
|---|---|---|
| 兼容规则单元测试 | `pytest -o addopts="" tests/test_v0343_pg_dump_compatibility.py tests/test_v0343_pg_manifest_compatibility.py` | 19 passed |
| v0.34.2 兼容 shim 回归 | `pytest -o addopts="" tests/test_v0342_restore_zip_security.py -k compat` | 2 passed |
| PG17→PG17 真实恢复 | `pytest -rs tests/postgres/test_v0343_pg17_pg17_restore.py` | 1 passed（本地 PG 17.12 / pg_dump 17.12） |
| CI 门禁仿真 | 四组合齐全 / 去掉一个组合 | PASS exit 0 / INCOMPLETE exit 2 |

涉及 PG16 的三组在本地**被跳过**（本机无 PG16 服务端与客户端二进制）；已在云端 `postgres-compat-matrix` 四个 leg 真实执行并通过。

## 4. 安全约束

- 恢复目标必须为 PG，库名必须含 `test` 或 `restore`，且不得等于当前运行库；比较规范化后的 host/port/database/username。
- 密码只经 `PGPASSWORD` 受控环境变量传递，命令行与日志不出现密码。
- 临时数据库在 `finally` 中强制清理（`DROP DATABASE ... WITH (FORCE)`）。

## 5. 结论

全部四组 **PASS**：本地部分为规则引擎 + PG17→PG17 真实恢复 + CI 门禁仿真；云端 main run `46290147168`（commit `77188ad`）四个 leg（16→16、17→17、17→16、16→17）各 1 测试、0 跳过、0 失败，CI_REPORT（artifact `15321943597`）总体 PASS。此前 run `46288499747` 因云端 pg_dump 18 客户端生成的 `SET transaction_timeout` 对 PG16 目标不兼容而失败，已由兼容规则修复（该 GUC 由客户端生成，目标 ≤16 一律过滤；未知 SET 仍 fail-closed）并重跑通过。详见 `11_CI_AND_TEST_MATRIX_REPORT.md`。
