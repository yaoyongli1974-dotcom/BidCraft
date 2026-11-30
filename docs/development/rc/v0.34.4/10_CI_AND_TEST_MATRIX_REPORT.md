# 专项十：CI 与测试矩阵

## 本地真实执行（记录命令/退出码/数量）

- `ruff check bidcraft tests scripts`：exit 0，无错误。
- `pytest -q tests/test_v0344_schedule_persistence.py`：12 passed。
- `pytest -q tests/test_v0344_sqlite_lease.py`：13 passed / 1 skipped（总计 14；JUnit `artifacts/v0344-sqlite-lease.xml`：`tests=14 failures=0 errors=0 skipped=1`；PG 环境未配置，skip 有明确原因）。v0.34.4 早期手工报告曾误写为 12 passed / 1 skipped，v0.34.5 起所有数字以 JUnit XML 为唯一事实来源重新生成。
- `pytest -q tests/test_v0344_alert_outbox.py`：24 passed。
- `pytest -q tests/test_v0344_reliability_faults.py`：8 passed。
- `pytest -q tests/test_v0344_alert_archive.py`：9 passed。
- `pytest -q tests/test_v0344_migration_compat.py`：9 passed。
- `pytest -q tests/test_v0344_reliability_api.py`：7 passed。
- `pytest -q tests/test_v0344_release_evidence.py`：21 passed。
- `pytest -q tests/postgres`（PG16.16 / PG17.12）：每版 1046 collected / 1040 passed / 6 skipped（psql 客户端缺失/版本指向不符，有因）；`test_v0344_reliability_pg.py` 两版各 6 passed；JUnit 见 `artifacts/pg{16,17}-junit.xml`。
- `pytest -q`：全量后端回归 **真实通过**（`TMPDIR=/home/yao/project/.pytest-tmp`，exit 0）：3975 collected / 2908 passed / 1067 skipped（opt-in 环境测试，含 PostgreSQL 与云依赖）/ 0 failed / 0 errors。原始输出见 `artifacts/full-backend-final.log`。
- 3× 重复执行 8 个 v0.34.4 测试套件：每轮 104 collected / 103 passed / 1 skipped（PG），69.0s / 76.7s / 75.5s，JUnit 见 `artifacts/stability/`。
- `cd web && npm run typecheck && npm run lint && npm run test -- --run && npm run build`：exit 0；68 文件 / 499 测试 PASS，构建成功（ErrorBoundary 故意抛错造成的 console 噪声属预期）。
- PG16/PG17 四组合恢复矩阵：4 passed / 0 skipped（16→16、16→17、17→16、17→17；pg_dump 客户端版本校验通过），JUnit `artifacts/pg-matrix-junit.xml`。
- Bandit SAST：exit 0 / GATE OK（2 个 MEDIUM B608 均精确 allowlist），报告 `artifacts/bandit.json`。
- 云端 CI（python-lint/python-tests/docker-image/web/postgres/compat-matrix/docx/security*/reliability/smoke/evidence）：**PENDING**，无 GITHUB_RUN_ID，不计 PASS。

## CI 门禁变更

`ci.yml` 新增 3 个 Job；`ci-report` 必需 Job 由 10 增至 13，必需 Suite 增至 11，报告路径改为 v0.34.4；`release-evidence-validation` 从 JUnit + Job result + Git SHA 推导最终决策。未使用 `continue-on-error`、`|| true`、`--ignore`、`-k` 绕过测试。

- PG16 `tests/postgres`：1046 collected / 1040 passed / 6 skipped / 0 failed，803.6s（JUnit `artifacts/pg16-junit.xml`）；PG17 同类结果见 `artifacts/pg17-junit.xml`（357.7s）。
