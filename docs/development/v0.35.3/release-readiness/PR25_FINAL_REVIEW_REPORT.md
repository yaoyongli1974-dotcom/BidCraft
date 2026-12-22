# PR #25 正式发布准入报告归档前最终核验报告（PR25_FINAL_REVIEW_REPORT）

核验时间：2026-12-22T09:22:12Z（UTC）
仓库：`https://github.com/yaoyongli1974-dotcom/BidCraft`
审查结论：**FAIL（不得进入合并授权阶段；CI 存在已复现的阻断性依赖安全门禁失败）**

## 1. 远程基线与 PR 状态

| 项 | 实测值 |
|---|---|
| 远程 main | `6ff65a03da130b55e83fef38de65611ffd62940a`（与任务给定的历史审查基线一致，未变化） |
| PR #25 | https://github.com/yaoyongli1974-dotcom/BidCraft/pull/25 |
| PR 状态 | OPEN，`mergedAt=null` |
| base | `main` @ `6ff65a03da130b55e83fef38de65611ffd62940a` |
| head | `docs/v0.35.3-release-readiness` @ `236c14fc0b714bb623221b9a7fe926ef9333d007` |
| 提交数 | 1（提交时间 `2026-12-22T03:06:58Z`）；与审查基线一致，无未经审查的新提交 |
| ahead/behind main…head | `0 / 1` |
| mergeable / mergeStateStatus | `MERGEABLE` / `UNSTABLE`（因最新 CI 失败） |
| Reviews / Comments / Review Threads | 0 / 0 / 无未解决线程 |
| 冲突 | 无 |
| 本地工作区 | 干净 |

## 2. PR #25 CI 与 Push CI 完整结果

两个 CI 均已完成，但均失败。

| 事件 | Run | SHA | 状态 | 时间 (UTC) | Job 结果 |
|---|---|---|---|---|---|
| pull_request | `50960138571` | `236c14f` | completed / **failure** | 2026-12-22T03:07:05Z → 03:32:19Z | 14 success，1 failure，1 failure，2 skipped（18/18 completed） |
| push | `50960129909` | `236c14f` | completed / **failure** | 2026-12-22T03:07:02Z → 03:29:24Z | 14 success，1 failure，1 failure，2 skipped（18/18 completed） |

PR run `50960138571`：

- 成功：docker、python lint/static、python pytest、postgres、docx、web、security bandit SAST、security secret scanning、dependency audit？（不成立；见下）、reliability ×2、pg-compat ×4。
- 准确结果：14 success；`security (dependency audit)` failure；`report (CI_REPORT.md)` failure；`release evidence validation` skipped；`release decision` skipped。
- Push run `50960129909` 为同样 14 success、2 failure、2 skipped。
- 失败步骤：两个 run 的 `security (dependency audit) → pip-audit (Python)` 失败；report job 因 `J_DEP_AUDIT: failure` 写 `status=FAIL` 后退出 1。

## 3. 阻断问题与复现

PR CI 日志（两个 run 相同）：

```text
Found 1 known vulnerability in 1 package
pillow 13.0.0  CVE-2026-137940
```

本地复现（main @ `6ff65a0`，`uv export --frozen --format requirements-txt --no-emit-project --extra api --extra postgres` 后执行 `pip-audit`）：

```text
Found 1 known vulnerability in 1 package
pillow 13.0.0  CVE-2026-137940
```

`uv.lock` 当前锁定 `pillow 13.0.0`。PR #20 的 Python 补丁组 diff 未更新 pillow 版本，因此不能把 PR #20 视为已修复该 CVE。

历史对照：main run `50851507012`（@`6ff65a0`，完成 `2026-12-21T17:23:43Z`）当时 `security (dependency audit)` success；PR #25 run `50960138571`（@`236c14f`，完成 `2026-12-22T03:32:19Z`）在相同业务基线的文档提交上 failure。该差异属于漏洞数据源/审计窗口变化，不能继续写成“当前 main 依赖审计 green”。

## 4. 变更范围审查

`git diff --numstat origin/main...origin/docs/v0.35.3-release-readiness`：

| 文件 | 变更 |
|---|---|
| `docs/development/v0.35.3/release-readiness/R1_REAL_TENDER_CORPUS_REPORT.md` | 新增 61 行 |
| `docs/development/v0.35.3/release-readiness/R2_OCR_IMAGE_REVIEW_REPORT.md` | 新增 83 行 |
| `docs/development/v0.35.3/release-readiness/R3_PDF_FINAL_POLICY_REPORT.md` | 新增 52 行 |
| `docs/development/v0.35.3/release-readiness/R4_DEPENDENCY_SECURITY_REPORT.md` | 新增 63 行 |
| `docs/development/v0.35.3/release-readiness/R5_INDEPENDENT_REVIEW_REPORT.md` | 新增 42 行 |
| `docs/development/v0.35.3/release-readiness/RELEASE_READINESS_REPORT.md` | 新增 63 行 |
| `docs/development/v0.35.3/release-readiness/RELEASE_RISK_REGISTER.md` | 新增 36 行 |

合计 7 文件、400 行新增、0 删除；全部为 `docs/` Markdown。无业务代码、数据库模型/迁移、依赖文件、CI、Docker、部署配置、版本元数据或其他未申报文件。`git diff --check` 通过。

## 5. 文档事实核验

以下事实核对准确：

- main @`6ff65a0`，`pyproject.toml`、`bidcraft/__init__.py`、`web/package.json` 均为 0.35.3。
- remote tags 中无 `v0.35.3`（已有 0.35.0/0.35.1/0.35.2）。
- Alembic 单 head：`0032_final_deliveries`；32 revisions、32 链长。
- main 存在任务书要求的 5 份历史归档报告：`MERGE_VERIFICATION_REPORT.md`、`PR_FINAL_REVIEW_REPORT.md`、`POST_MERGE_INTEGRATION_REPORT.md`、`PR23_ARCHIVE_REVIEW_REPORT.md`、`PR23_FINAL_ARCHIVE_REPORT.md`。
- R1 风险脚本实测 BLOCKED；三套真实语料清单缺失，IR/tender_quality/critical metrics 为 null，未伪造真实语料指标。
- R2 状态 CONDITIONAL：Tesseract 5.5.0 + chi_sim/eng 环境实测 PASS，受控合成图 6 样本 5 命中、recall 0.833，DOCX 图片替换与 apply 闭环通过；真实客户图像集与 CER/WER 未测量。
- R3 状态 ACCEPTED_LIMITATION：`FINAL_FORMATS=('docx',)`、`UNSUPPORTED_FINAL_FORMATS=('pdf',)`，PDF final 稳定 400，PDF draft/preview 支持；HTTP/CLI/MCP 与前端能力表述一致。
- R4 状态 BLOCKED：历史采集时（2026-12-22T02:57Z）存在 11 个 open Dependabot PR；复核时（2026-12-22T09:20Z）11 个仍为 open。Dependabot alerts API 403（disabled）、code scanning alerts 404（no analysis）、secret scanning 404（disabled）均再次确认。
- R5 状态 OPEN/BLOCKED：未获得可确认的独立第三方审查人员或报告；自审未冒充独立审查。
- 定向回归：本轮相关定向测试 66 passed；OCR 环境测试 2 passed；另一次相关组合 64 passed、1 skipped。报告未将其等同于完整 pytest。
- PR22/PR23/PR24 合并 SHA 和状态（MERGED）准确；PR24 head `2929e33`，merge commit `6ff65a0`。

需要修正/补充的文档口径：

1. PR #25 的 `R4_DEPENDENCY_SECURITY_REPORT.md` 和 `RELEASE_READINESS_REPORT.md` 仍把 main CI dependency audit写成“green”（历史证据）；当前 PR `236c14f` 同一基线已实测 `pillow 13.0.0 CVE-2026-137940` 失败，且本地复现。报告必须明确历史 green 与当前 FAIL，不得以历史 green 作为当前状态。
2. 11 个 Dependabot PR 的采集时间必须保留（历史与当前均仍 11 个 open）；不得写成永久实时数量。
3. `npm audit` prod/full 在 2026-12-22T09:11Z 再次复核均为 0 vulnerabilities；该事实准确，但不能覆盖 Python pillow 已知漏洞。

## 6. 审查结论

**FAIL。** 虽然 PR #25 内容本身 docs-only、范围受控，14 项主要 CI jobs success，且风险报告未将 BLOCKED 风险粉饰为 PASS；但 PR HEAD 的完整 CI 已复现失败：`security (dependency audit)` 发现 `pillow 13.0.0 CVE-2026-137940`，`report` job 随之失败。这是可复现的发布门禁阻断问题，不能满足“全部 CI success”的归档合并条件。

PR #25 应保持 OPEN；不建议进入合并授权阶段。建议：先处理 pillow 已知漏洞（通过已评估的依赖升级或在独立分支修复锁定版本并重新验证 CI），再在 PR #25 文档中追加当前审计事实，重新取得完整 CI 成功后，方可重新提出合并授权。

本审查未合并任何 PR、未推送 main、未 force push、未删除源分支、未创建 Tag/Release、未部署、未执行生产数据库迁移、未代替负责人接受风险。
