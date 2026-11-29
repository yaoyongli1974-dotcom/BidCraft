# 专项六：发布证据一致性自动校验

## 实现

- `scripts/validate_release_evidence.py`：fail-closed 校验器（exit 0 PASS / 1 FAIL / 2 INCOMPLETE）。校验 Schema、Git（tag/release/CI SHA 一致）、CI（必需 Job 全部存在且成功、无跳过）、测试（必需 Suite/JUnit/计数守恒/未授权 skip）、PG 四组合矩阵、Artifact 校验和、文档状态冲突，并由证据推导决策。
- `docs/development/rc/v0.34.4/release-evidence.json`：结构化清单，当前 `decision=PENDING`，云端 CI 证据为空。
- CI 新增 `reliability-tests`、`long-running-reliability-smoke`、`release-evidence-validation` 作业；`ci-report` 升级至 v0.34.4 路径、13 个必需 Job 与 11 个必需 Suite；CI 中由 Job result 与 JUnit XML 自动填充清单后调用校验器，声明 PASS 但证据不齐即 FAIL。
- 校验器对 `decision=PENDING` 的缺口返回 INCOMPLETE（不是 FAIL/PASS），仅声明 PASS 时缺失证据才硬性失败。

## 验证

`tests/test_v0344_release_evidence.py` 21 项通过：SHA 不一致、缺 Job、失败/跳过 Job、矩阵组合缺失/失败、JUnit 缺失/失败、Artifact 缺失/校验和错误、报告冲突、决策由证据推导、Schema 与完整 PASS 路径。
本地执行校验器：exit 2 / INCOMPLETE（无 CI Run、Tag、Artifact、PG 证据）——真实结果，未记为 PASS。
