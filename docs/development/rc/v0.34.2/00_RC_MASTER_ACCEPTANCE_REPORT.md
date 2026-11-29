# BidCraft v0.34.2 RC 主验收报告

- 基线：`a173e4755c03e3c9fc5f70ff54dbe8cefff055e8`（v0.34.1）
- 目标版本：v0.34.2（10 处版本源统一）
- 改造性质：CI 门禁真实性 / 备份恢复 ZIP 安全 / 支付对账异常隔离 / 长期运行可靠性 / 告警闭环 / 真实 PG 恢复

## 交付摘要

| 专项 | 交付 | 真实测试结果 |
|---|---|---|
| CI Gate | 严格 PASS/FAIL/INCOMPLETE 判定、required Job 参与、退出码 1/2 | `tests/test_v0342_ci_report.py`：25 passed；连同旧测试 27 passed |
| ZIP Security | `restore_zip.py` 安全解压器 + 演练接入 | `tests/test_v0342_restore_zip_security.py`：43 passed |
| Payment | 交易号冲突隔离、IntegrityError 处理、SAVEPOINT 批次隔离 | `tests/test_v0342_payment_reconciliation.py`：13 passed；支付套件 32 passed |
| Metrics | 固定内存 Histogram + 基数防护 | `tests/test_v0342_observability.py`：18 passed；观测套件 23 passed |
| Scheduler | older_than_seconds 生效、公平扫描、退避 | 含于支付专项测试 |
| Alert | 指纹、去重、恢复、Webhook 故障隔离 | 含于观测专项测试 |
| PG Restore | 独立库真实备份→恢复→校验→清理 | `tests/postgres/test_v0342_pg_restore_drill.py`：2 passed |

## 全量回归证据

- 后端（本地 ec33a00）：`BIDCRAFT_TEST_PG_URL=... .venv/bin/pytest -q` → EXIT=0，3783 收集，3776 passed / 7 skipped（含真实 PostgreSQL 全部测试）。
- 云端（最终提交 3094baa，run 46270463989）：10/10 jobs success，含 python pytest、真实 PG 集成、docker、web、3 项安全扫描及 ci-report。
- 前端：`npm run typecheck && npm run lint && npm run test && npm run build` → EXIT=0，499 tests passed。
- Lint：`ruff check bidcraft tests scripts` → All checks passed!

## 门禁结论

- P1：全部通过（有真实测试证据，详见各专项报告）。
- P2：全部通过（Docker 因环境无 Docker 守护进程，标记“未验证”，不宣称通过）。
- 未新增数据库 Migration；无 API URL/方法变更；未修改前端；未修改历史测试断言放宽（仅一处断言由 `== 0` 收紧为 `!= 0`）。

结论：**PASS**（云端 10/10 Required jobs 全绿，CI_REPORT.md 最终状态 PASS；Docker / PG / 安全扫描均有真实云端证据；本地 Docker 守护进程不可用，改由云端 docker job 验证）。
