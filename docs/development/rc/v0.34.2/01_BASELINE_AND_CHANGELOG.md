# BidCraft v0.34.2 基线与变更清单

## 实际基线

`a173e4755c03e3c9fc5f70ff54dbe8cefff055e8`（v0.34.1），分支 main，起始工作区干净。未回退、未覆盖用户已有代码。

## 修改文件

- `.github/workflows/ci.yml`：JUnit 上传 `if-no-files-found: error`；ci-report 输出 v0.34.2 路径；新增「Verify CI report covers all required jobs」步骤（`if: always()`）。
- `scripts/generate_ci_report.py`：fail-closed 严格判定（详见 02 号报告）。
- `bidcraft/services/restore_drill.py`：接入安全解压；新增 `run_postgres_restore_drill()`。
- `bidcraft/services/payment_reconciliation.py`：交易号冲突、IntegrityError、单笔隔离、调度、结构化统计。
- `bidcraft/observability.py`：固定 Histogram、基数防护、告警生命周期。
- `tests/test_v0341_ci_report.py`：唯一改动为将失败场景断言 `returncode == 0` 收紧为 `!= 0`。
- 版本源：`bidcraft/__init__.py`、`pyproject.toml`、`web/package.json`、`web/package-lock.json`、`CHANGELOG.md`、`uv.lock`、`deploy/docker-compose.yml`、`deploy/README.md`、`docs/release-notes/README.md`；新增 `docs/release-notes/v0.34.2.md`。

## 新增文件

`bidcraft/services/restore_zip.py`、`tests/test_v0342_ci_report.py`、`tests/test_v0342_restore_zip_security.py`、`tests/test_v0342_payment_reconciliation.py`、`tests/test_v0342_observability.py`、`tests/postgres/test_v0342_pg_restore_drill.py`、本目录全部 RC 报告。

## 数据库 Migration

无。重试/告警状态采用有界进程内结构（上限 10000 / 1000），不新增表，避免无必要迁移。

## API 变化

既有 URL/方法/权限不变。对账结果新增可选字段：`result/reason_code/reconciled/error_class/retryable/order_id` 及批次统计；告警事件新增 `fingerprint/status/event/labels`；JUnit 严格报告为新增 CLI 参数 `--optional-job/--optional-suite`。无敏感信息泄漏到普通用户。
