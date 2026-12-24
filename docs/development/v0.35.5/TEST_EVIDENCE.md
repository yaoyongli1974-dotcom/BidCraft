# 测试证据（v0.35.5）

## 最终 PR HEAD
`b3023079d5d902d764f79d43cc1acbf91c0d5285`（代码实现与验证同 `3a04614`，最终提交仅归档本证据文档）（branch `security/v0355-llm-production-reliability`，PR #30 OPEN）

## 本地定向验证
- `uv run ruff check bidcraft tests scripts`：All checks passed
- `uv lock --check`：OK
- `uv run pytest -q tests/test_parse_llm.py tests/test_parse_llm_grounding.py tests/test_tender_llm_evaluation.py tests/test_api.py tests/test_extract.py tests/test_perf_fix_regressions.py tests/test_v030_stage5_limits.py tests/test_pdf_security.py tests/test_tender_source_delete.py`：通过
- `uvx --from bandit bandit -q -ll -f json -r bidcraft -o /tmp/bandit.json && uv run python scripts/bandit_gate.py /tmp/bandit.json`：BANDIT GATE OK（2 项既有迁移精确豁免，未新增豁免）
- `cd web && npm run lint && npm run test && npm run build`：76 文件 532 用例通过；tsc/vite build 通过

## Push CI Run 51510808121 / 51510802473（最终 HEAD `b302307`）
| 作业 | 结论 |
|---|---|
| python (lint + static checks) | success |
| python (pytest + regression) | success（JUnit `pytest-junit`：4445 tests / 0 failures / 0 errors / 1090 skipped；基线比对通过；RESTORE DRILL VERIFIED） |
| postgres (real integration) | success（PG integration OK: 1096 tests, 0 skipped） |
| pg-compat (16→16 / 17→16 / 16→17 / 17→17) | 4/4 success |
| web (lint + test + build) | success |
| docker (production image + compose hardening) | success |
| docx (CJK render + fidelity) | success |
| security (bandit SAST) | success |
| security (secret scanning) | success |
| security (dependency audit) | **failure**：pip-audit 报告既有 `pillow 13.0.0 CVE-2026-137940`（1 vulnerability / 1 package），未加 ignore/allowlist，按门禁真实失败 |
| reliability (scheduler / sqlite lease / outbox / migration) | success |
| reliability (long-running smoke) | success |
| report (CI_REPORT.md) | failure（级联依赖审计失败，Overall Status=FAIL） |
| release evidence validation / release decision | skipped |

## 归档证据
- 最终 HEAD CI Run：`https://github.com/yaoyongli1974-dotcom/BidCraft/actions/runs/51510808121`（另有 `51510802473`）
- 代码 HEAD CI Run：`https://github.com/yaoyongli1974-dotcom/BidCraft/actions/runs/51506021924`（另有 `51506014575`，同 `3a04614`）
- `pytest-junit` artifact：4445 tests / 0 failures / 0 errors / 1090 skipped（1090 为既有 opt-in 外部数据/环境跳过，与本专项无关）
- `postgres-junit`：1096 tests / 0 skipped
