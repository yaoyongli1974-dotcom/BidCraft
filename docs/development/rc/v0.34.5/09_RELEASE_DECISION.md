# v0.34.5 发布决策（机器生成）

- Overall Status: CONDITIONAL PASS
- Release Decision: CONDITIONAL PASS
- Validator Derived Decision: FAIL
- Errors: 1
- Incomplete: 30
- Release Commit: `2d02268ffac77f2f7b83b76f7383d71e11196d44`
- Base Commit: `2d02268ffac77f2f7b83b76f7383d71e11196d44`
- JUnit 汇总（本地）：collected=5339 passed=4249 skipped=1090

## 决策依据

1. 本地代码级 P0 修复（发布门禁不可降级、Artifact SHA256 真实校验、Outbox fencing rowcount=1）已通过 SQLite/PostgreSQL 真实数据库测试。
2. JUnit XML 是测试计数唯一事实来源；manifest 计数由 `parse_junit` 现场计算。
3. 云端 CI Run ID、正式 Release Tag、PG17 兼容矩阵、云端 Artifact 尚不可用，因此证据闭环未闭合，derived=INCOMPLETE。
4. INCOMPLETE 不得视为 PASS；本决策仅代表代码验证通过的条件通过，**不构成生产放行**。

## 未完成项（阻断正式生产放行）

- tag_sha is empty
- ci_run_id missing
- ci_overall_status not PASS
- document PENDING: 00_RC_MASTER_ACCEPTANCE_REPORT.md
- document PENDING: 01_BASELINE_AND_CHANGELOG.md
- document PENDING: 02_RELEASE_GATE_HARDENING_REPORT.md
- document PENDING: 03_ARTIFACT_SHA256_VALIDATION_REPORT.md
- document PENDING: 04_OUTBOX_ATOMIC_FENCING_REPORT.md
- document PENDING: 05_TEST_EVIDENCE_CONSISTENCY_REPORT.md
- document PENDING: 06_CI_AND_SECURITY_REPORT.md
- document PENDING: 07_DATABASE_COMPATIBILITY_REPORT.md
- document PENDING: 08_REMAINING_RISKS.md
- document PENDING: 09_RELEASE_DECISION.md
- required job not successful: python-lint (pending)
- required job not successful: python-tests (pending)
- required job not successful: docker-image (pending)
- required job not successful: web (pending)
- required job not successful: postgres (pending)
- required job not successful: postgres-compat-matrix (pending)
- required job not successful: docx-render (pending)
- required job not successful: security-dependency-audit (pending)
- required job not successful: security-sast (pending)
- required job not successful: security-secret-scan (pending)
- required job not successful: reliability-tests (pending)
- missing required job: long-running-reliability-smoke
- required job not successful: release-evidence-validation (pending)
- postgres matrix leg missing/failed: pg16->pg16
- postgres matrix leg missing/failed: pg17->pg17
- postgres matrix leg missing/failed: pg17->pg16
- postgres matrix leg missing/failed: pg16->pg17

## 错误项

- base_commit equals release_commit
