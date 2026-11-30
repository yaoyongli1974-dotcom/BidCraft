# 发布门禁不可降级报告（机器生成）

## 代码级强制项

Required Jobs（13）：python-lint, python-tests, docker-image, web, postgres, postgres-compat-matrix, docx-render, security-dependency-audit, security-sast, security-secret-scan, reliability-tests, long-running-reliability-smoke, release-evidence-validation

Required Suites（14）：backend pytest, PostgreSQL, PG compat 16->16, PG compat 17->17, PG compat 17->16, PG compat 16->17, docx render, reconciliation-scheduler, sqlite-multiworker, alert-outbox, alert-delivery-failure, migration-compatibility, long-running-reliability-smoke, postgres-reliability

校验器不再使用 `manifest.get(...) or DEFAULT_*`；空数组、缺失字段、重复项、非法状态均
不能删除或降低默认强制项。发布决策由校验器从证据推导，Manifest 的 `decision` 只参与
矛盾检查。CI 使用同一校验器与同一份代码级策略。

## 绕过测试

- 删除任意 Required Job / Suite → FAIL。
- 空数组、缺失字段、重复项、SKIPPED / 未知状态 → FAIL。
- 增加额外合法项 → PASS。
- Manifest 声明 PASS 但证据不完整 → FAIL。

JUnit 证据（`tests/test_v0344_release_evidence.py`）：见本报告 JUnit 汇总行。
