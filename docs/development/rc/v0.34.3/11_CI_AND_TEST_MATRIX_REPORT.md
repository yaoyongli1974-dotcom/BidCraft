# v0.34.3 CI 与完整测试矩阵报告

生成时间：2026-11-30
基线：v0.34.2（`3094baa8d040faa5100926fe0b921461e4707d64`）
工作树 HEAD：本阶段代码提交（见 Git 记录）

## 1. 执行命令与真实结果

### 1.1 全量后端回归（SQLite + 真实 PostgreSQL 17）

```bash
PYTEST_DEBUG_TEMPROOT=/home/yao/.cache/pytest-tmp \
BIDCRAFT_TEST_PG_URL='postgresql+psycopg://bidcraft_test@127.0.0.1:55432/bidcraft_test' \
BIDCRAFT_TEST_PG17_URL='postgresql+psycopg://bidcraft_test@127.0.0.1:55432/bidcraft_test' \
BIDCRAFT_PG_BIN_DIR='/tmp/opencode/pgsetup/root/usr/lib/postgresql/17/bin' \
BIDCRAFT_TEST_PG17_BIN_DIR='/tmp/opencode/pgsetup/root/usr/lib/postgresql/17/bin' \
LD_LIBRARY_PATH='/tmp/opencode/pgsetup/root/usr/lib/x86_64-linux-gnu' \
.venv/bin/pytest -q
```

结果：`EXIT=0`，`3866 tests collected`，`3856 passed`，`10 skipped`，`0 failed`，`0 error`。
日志：`/tmp/opencode/v0343_full.log`。

跳过项均为既有 opt-in/环境相关测试（如 `test_fix3_backup_drill`），不是本轮新增门禁。

### 1.2 前端

```bash
cd web && npm run typecheck && npm run lint && npm run test -- --run && npm run build
```

结果：`EXIT=0`；68 个测试文件、499 个测试全部通过；typecheck / eslint / vite build 全绿（1.22s）。

### 1.3 静态检查与安全

```bash
.venv/bin/ruff check bidcraft tests scripts
```

结果：`All checks passed!`。
ZIP 路径穿越 / 符号链接 / 资源限制 / Manifest 安全 43 例回归通过；RBAC 与密钥脱敏测试通过（详见 09 报告）。

### 1.4 PostgreSQL 16/17 兼容矩阵

本地可执行组合（PG17→PG17）：真实备份/恢复演练 1 通过；规则引擎 19 通过；v0.34.2 兼容 shim 2 通过。
PG16 相关三组因本地无 PG16 服务端/客户端而跳过，**必须由云端 CI 的 `postgres-compat-matrix` Job 提供真实证据**（详见 06 报告）。
CI 门禁模拟：四组合齐备 → PASS exit 0；缺失任一组合 → INCOMPLETE exit 2。

## 2. 分阶段定向测试

| 阶段 | 测试文件 | 结果 |
|---|---|---|
| 1 对账统计真实性 | `test_v0343_reconciliation_truth.py`、`test_v0343_reconciliation_dry_run.py` | 8 passed |
| 2 异常精确分类 | `test_v0343_reconciliation_error_classification.py`、`test_v0343_reconciliation_session_recovery.py` | 17 passed |
| 3 公平扫描 | `test_v0343_reconciliation_fair_scan.py`、`...scan_pagination.py`、`...scan_concurrency.py` | 12 passed |
| 3 并发资金 | `test_v0343_reconciliation_concurrency.py`（SQLite 5 轮） | 5 passed |
| 4 告警生命周期 | `test_v0343_alert_*.py` 19 + PG 4 | 19 passed / 4 passed（真实 PG） |
| 5 PG 矩阵 | `test_v0343_pg_*compatibility.py` 19 + PG17→17 1 | 20 passed（本地） |
| 回归 | v0.34.1/v0.34.2 payment、observability、restore drill、CI report | 全绿 |

## 3. 环境事件（真实记录，不作为失败掩盖）

1. 首次全量回归因 `/tmp` tmpfs 被旧 `pytest-of-yao`（2.5G）填满，457 个 setup 报 `database or disk is full`；清理后恢复，`PYTEST_DEBUG_TEMPROOT` 改到 `/home/yao/.cache/pytest-tmp`。
2. 第二次全量回归因本地 PG 服务停止导致连接拒绝；重启 PostgreSQL 17 后恢复。
3. 第三次全量回归暴露 3 个真实问题：两个路由总数断言旧值 279（新增 4 路由后应为 283，已更新）；SQLite 并发扫描游标短暂锁冲突（已在 `reconcile_all(db=None)` 增加有界重试 + 退避，事务回滚后不虚报入账）。修复后第四次全量回归全绿。

所有失败均已修复并重跑，最终数字来自第四次全量回归。
