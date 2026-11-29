# BidCraft v0.34.2 CI 质量门禁真实性报告

## 改造

`scripts/generate_ci_report.py` 由 fail-open 重写为 fail-closed：

- `_job_status()` 归一化 success/failure/cancelled/timed_out/skipped/unknown/missing/空串及别名；仅 success 放行；failure/cancelled/timed_out/skipped → FAIL，unknown/missing/空 → INCOMPLETE。
- `_suite_stats()` 返回 `SuiteStats(status, tests, passed, skipped, failures, errors, missing, invalid, reason)`；缺文件/不可读/零 testcase → INCOMPLETE；空 XML、解析失败、根节点错误、属性与实际 testcase 数不符、failure/error、重复 testcase、全部 skipped（required）→ FAIL。
- `build_report()` 判定顺序：required job failed → FAIL；required suite failed → FAIL；required data missing → INCOMPLETE；required data invalid → FAIL；否则 PASS。
- `main()` 报告先落盘再返回退出码：PASS=0，FAIL=1，INCOMPLETE=2。
- CLI 新增 `--optional-job`、`--optional-suite`；未声明 optional 的 job/suite 均为 required，必须在报告中显示。

## Workflow

`.github/workflows/ci.yml`：3 处 JUnit 上传改 `if-no-files-found: error`；`ci-report` 仍 `if: always()` 且 `needs` 全部 9 个作业；新增步骤校验报告文件存在、状态值合法、9 个 required Job 名称齐全、必需章节齐全；报告路径与 artifact 改为 v0.34.2。全程无 `continue-on-error: true`。

## 证据

```
.venv/bin/pytest -q tests/test_v0342_ci_report.py tests/test_v0341_ci_report.py
27 passed
```

覆盖矩阵：全 success→PASS；failure/cancelled/timed_out/skipped→FAIL；missing/unknown→INCOMPLETE；JUnit 缺失→INCOMPLETE；XML 损坏/截断/空/错根/数量不符→FAIL；failure/error→FAIL；零 testcase→INCOMPLETE；全 skipped→FAIL；optional 项不阻断；Job 与 JUnit 冲突→FAIL；生成器异常→非零退出。

结论：CI_REPORT 不再存在假 PASS。
