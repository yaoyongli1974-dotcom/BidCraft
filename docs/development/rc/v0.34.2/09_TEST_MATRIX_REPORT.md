# BidCraft v0.34.2 测试矩阵

| 类别 | 命令 | 结果 |
|---|---|---|
| CI Report | `.venv/bin/pytest -q tests/test_v0342_ci_report.py tests/test_v0341_ci_report.py` | 27 passed |
| ZIP Security | `.venv/bin/pytest -q tests/test_v0342_restore_zip_security.py` | 41 passed |
| Restore Drill 回归 | `.venv/bin/pytest -q tests/test_v0341_restore_drill.py tests/test_fix3_backup_drill.py` | 全部通过 |
| Payment Reconciliation | `.venv/bin/pytest -q tests/test_v0342_payment_reconciliation.py tests/test_v0341_payment_reconciliation.py` | 32 passed |
| Observability/Alert | `.venv/bin/pytest -q tests/test_v0342_observability.py tests/test_v0341_observability.py` | 23 passed |
| PostgreSQL Restore Drill | `BIDCRAFT_TEST_PG_URL=... .venv/bin/pytest -q tests/postgres/test_v0342_pg_restore_drill.py` | 2 passed |
| Backend 全量 | `.venv/bin/pytest -q`（含 BIDCRAFT_TEST_PG_URL + PG bin 路径） | **EXIT=0；3783 collected：3776 passed，7 skipped**（日志 `/tmp/opencode/pytest_full.log`） |
| Web | `cd web && npm run typecheck && npm run lint && npm run test && npm run build` | EXIT=0；68 test files / 499 tests passed；build 965ms |
| Lint | `.venv/bin/ruff check bidcraft tests scripts` | All checks passed! |
| Docker | 环境无 Docker 守护进程 | 未验证（不宣称通过） |
| GitHub Actions 云端 | 本地无法触发云端 9 作业 | 未验证；本地已校验 workflow 与报告生成器 |

所有测试真实执行；未删除测试、未新增 skip/xfail、未放宽既有断言。
