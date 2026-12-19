# v0.35.3 RC2 正式 PR 合并评审报告（PR_FINAL_REVIEW_REPORT）

## 1. 审查时间

2026-12-19（UTC+8）

## 2. 仓库及分支

- 仓库：`https://github.com/yaoyongli1974-dotcom/BidCraft`
- 目标分支：`main`
- 源分支：`fix/v0.35.3-rc2-merge-verification`（未合并、未 force push、未删除分支/Tag）
- 审查结论仅针对 Stage A；**未获得负责人授权，未执行 Stage B 合并**。

## 3. main 基线 SHA

`dcb3ad041fa5499f3a9910632df7469947c76b02`（审查开始时重新 `git fetch` 核实，与任务书一致，无新提交）

## 4. 源分支最终 SHA

`eb339ed23e9f67eed8643c2172a7a872afe905ce`

审查经过：
- 初始验证提交：`36e7358336c5c58bc9758ca64a65757a5bb22f7c`（CI run `50488935380` 18/18 success）
- 创建 PR #22 后，PR 事件触发的 CI run `50492470021` 在 `release decision (cloud evidence)` 失败：
  `pull_request` 事件下 `github.sha` 是合成 merge ref，而 GitHub API 的 `run.head_sha` 是 PR 源提交，
  脚本 fail-closed 校验 `release_commit == cloud run.head_sha` 必然不一致。
- 修复提交 `3318e1c`（release 证据/决策 job 在 PR 事件 checkout 源提交）后，PR run `50495116002` 仍失败：
  `GITHUB_SHA` 属 GitHub 默认环境变量，step `env:` 不能覆盖，manifest 仍写入 merge ref。
- 修复提交 `eb339ed`（`finalize_v0345_evidence.py` 新增 `--release-sha`，workflow 显式传
  `github.event.pull_request.head.sha || github.sha`；push/tag 保持 `github.sha`；校验逻辑与 fail-closed 强度不变；
  新增单测 `test_finalize_release_sha_overrides_env_for_pr_head`）。
- 新增差异仅 CI 工作流与发布证据脚本（`ci.yml`、`scripts/finalize_v0345_evidence.py`、
  `tests/test_v0345_evidence_generation.py`），不改变业务代码；已重新完成 CI 全量验证。

## 5. PR 编号及 URL

- PR **#22**：https://github.com/yaoyongli1974-dotcom/BidCraft/pull/22
- 标题：`feat: release v0.35.3 RC2 competitive upgrade and merge verification`
- 状态：OPEN，`mergeable=MERGEABLE`，`mergeStateStatus=CLEAN`
- 方向：`fix/v0.35.3-rc2-merge-verification` → `main`

## 6. 完整差异文件统计

`git diff --shortstat origin/main...origin/fix/v0.35.3-rc2-merge-verification`：

- **191 files changed, 42247 insertions(+), 106 deletions(-)**
- 35 commits（`main..源分支`）
- 新增 136 文件，修改 55 文件，无删除文件
- 相对上游 RC2 基线 `5fff71a` 的新增：`tests/postgres/test_v0353_final_delivery_recovery_pg.py`、
  `tests/test_v0353_image_review_gate.py`、`docs/development/v0.35.3/rc2-merge-verification/`、
  后端图片复核门禁与前端复核入口、以及上述 2 个 CI 修复提交。

## 7. 后端审查结果（13 项核查）

重点文件已逐一比对（`anonymize*.py`、`anonymization.py`、`routes/anonymization.py`、`schemas.py`、
`collaboration/workflow.py`、`evaluation/delivery_quality.py`、`final_delivery.py`、`routes/projects.py`、
`api/shared.py`、`cli.py`、`mcp.py`）：

| # | 核查项 | 结果 | 证据 |
|---|---|---|---|
| 1 | 图片人工复核状态服务层统一管理 | ✅ | `bidcraft/documents/anonymize.py` `IMAGE_REVIEW_*`、`image_review_status()`；`bidcraft/anonymization.py` `review_image()` 单一入口 |
| 2 | OCR 无命中不得等同图片安全 | ✅ | 未替换图片默认 `pending_review`；`build_scan_report/build_apply_report` passed 要求 `review_pending==0 && review_required==0` |
| 3 | 复核记录 actor/时间/图片标识/结论 | ✅ | `reviewed_by`（登录 actor）、`reviewed_at`（ISO 北京时间）、`review_status`、`review_note`、part/media 定位 |
| 4 | apply 重建保留有效复核结论 | ✅ | `_restore_image_reviews()`；`test_apply_preserves_reviewed_clean_and_passes` |
| 5 | flagged 形成正式质量问题 | ✅ | apply 生成 `image_review` 高风险 finding（verdict=kept）并落库 `AnonymizationFinding`；交付质检 `DQ-ANONYMIZATION-UNCHECKED` critical finding |
| 6 | 图片替换后重算 OCR/指纹 | ✅ | `replace_image` 验 SHA256/格式/大小/PIL 解码，`_image_replacements_for_rescan` 复扫替换图；`sanitized_sha256 = sha256_file(output)` |
| 7 | service 绕过路径 | ✅ | `apply_sanitization` 自身计算 `passed`（含 review 计数）；worker 与 HTTP 同路径；无其它调用点 |
| 8 | blind_check 阻止未复核图片 | ✅ | `collaboration/workflow.py` `_condition_blind_check` 校验 unchecked/review_required/review_pending（兼容无 review_status 历史记录视为待复核） |
| 9 | 最终交付阻止未复核图片发布 | ✅ | `final_delivery.py` 调 `_condition_blind_check` + `enforce_export_gate(purpose="final")` + `expected_anon == digest` 校验 |
| 10 | HTTP/CLI/MCP 一致 | ✅ | `final_delivery.deliver_final` 统一服务；MCP force 无回调 403 fail-closed；CLI 本机管理员边界；PDF final 三入口统一 400 |
| 11 | 跨租户/跨项目访问拒绝 | ✅ | `_project` 项目授权、`load_job` 校验 `job.project_id == project_id`（404）；企业资产按 KB 归属 404；`_enterprise_document` 同 |
| 12 | 权限放宽检查 | ✅ | `git diff` 未移除既有 `_require_write/_require_owner/require_super/billing_user`；新增路由均带相应权限（复核 `_require_write`，恢复/豁免 `_require_owner`，admin 资产 `require_super`） |
| 13 | 审计一致 | ✅ | `anonymization.scan/confirm/image_review/apply/cancel`、`export.run`（含 purpose）、`export.final.*`、`quality.*` 等与业务同事务记录 |

## 8. 前端审查结果（7 项核查）

| # | 核查项 | 结果 | 证据 |
|---|---|---|---|
| 1 | 人工复核入口真实可操作 | ✅ | `AnonymizationPanel.tsx`「确认无身份信息」「标记需替换」按钮 → `reviewAnonymizationImage`（`web/src/api/anonymization.ts`） |
| 2 | 区分待复核/确认安全/发现风险 | ✅ | `reviewStatusOf` + 徽标 `待人工复核` / `人工复核：无身份信息` / `已人工替换`；待复核图片计数徽标 |
| 3 | 请求失败反馈 | ✅ | try/catch → `toast.error('图片复核失败', messageOf(err))`；按钮 loading 态 |
| 4 | 前端展示与服务端一致 | ✅ | `review_status` 来自服务端 `job_payload`；apply 按钮对 `ocr_detected` 未替换图片禁用 |
| 5 | 刷新后恢复复核状态 | ✅ | 服务端持久化 `report.images[].review_status`；挂载 `refresh()` 重新加载最新任务 |
| 6 | 前端显示通过/后端未通过不一致 | ✅ | 徽标/提示以 `current.passed` 与 `counts` 为准；未复核时 `passed=false` 服务端返回并有「不算通过」提示；toast 仅在 `result.passed` 为真时提示通过 |
| 7 | 前端绕过服务端权限 | ✅ | 前端仅在 `canWrite` 时显示操作按钮；后端 route 强制 `_project`+`_require_write` |

测试：`web/src/pages/tabs/AnonymizationTab.test.tsx` 7 tests（含待复核提示 + 确认无身份信息交互）；
CI web job 75 files / 525 tests passed、tsc/eslint/build 通过。

## 9. PostgreSQL 审查结果

- `tests/postgres/conftest.py` 明确 `assert connection.dialect.name == "postgresql"`，使用 `BIDCRAFT_TEST_PG_URL`
  真实连接；CI `postgres (real integration)` 使用 `postgres:16-alpine` 服务容器，`pg-compat` 使用 PG16/PG17。
- `tests/postgres/test_v0353_final_delivery_recovery_pg.py`（10 用例，线程 Barrier 起跑 + 独立 Session，无 sleep/mock 锁）：
  PG-R1/R1b 并发恢复单一有效发布；PG-R2 事务回滚不留未追踪 published 文件；PG-R3/R3b 不同 SHA 409；
  PG-R4 篡改文件恢复被拒；PG-R5 幂等；PG-R6 并发新交付与恢复；PG-R7 项目删除并发不产生孤儿；
  PG-R8 审计原子性。
- 合并验证结果：本地真实 PostgreSQL 17 全量 `tests/postgres` 1063 passed / 3 skipped（120.62s）；
  新增 PG + FK 用例 14 passed（6.65s）；CI run `50498295732` postgres job 与 pg-compat ×4 全 success。

## 10. 数据库迁移结果

- 单 head：`0032_final_deliveries`（`alembic` ScriptDirectory 读取 `bidcraft/migrations`，共 32 revision，唯一 head）。
- 相对 main 新增迁移文件 8 个（0025_anonymization、0026_delivery_quality、0027_template_center、
  0028_bid_workflow、0029_bid_outcomes、0030_quality_remediation、0031_anonymization_fk_integrity、
  0032_final_deliveries）；**未修改任何既有历史迁移文件**（仅 `tests/test_v0344_migration_compat.py` 动态读取 head）。
- 本轮合并验证/CI 修复提交未修改任何迁移；SQLite/PG 升降级矩阵、PG16/PG17 兼容矩阵（4 leg）通过。
- 无意外 schema 变更（迁移头与 v0.35.3 一致）。

## 11. 安全审查结果

- 权限：新增/修改路由均执行身份认证 + 项目/企业权限；`review_image` 仅写权限成员；强制最终交付仅 owner/admin
  （HTTP 回调）；CLI 显式本机管理员；MCP force 默认 403 fail-closed。
- 文件安全：上传大小/后缀/真实格式/PIL 解码校验；脱敏副本原子写入、不覆盖原文件（`source_sha256` 不变）；
  最终交付候选目录隔离 + 路径安全校验（`_safe_project_path`）；失败不留半成品。
- 不向普通用户泄漏内部路径/异常（`job_payload` 不含 server path；异常映射稳定文案）。
- CI 安全门禁全 success：bandit SAST、gitleaks secret scanning、pip-audit + npm audit high。
- 代码评审发现问题：PR 事件下 release evidence/decision job 因 `GITHUB_SHA` merge ref 与 cloud run.head_sha
  不一致失败；已通过 `--release-sha`（显式源提交参数）+ checkout 源提交修复，**未弱化 fail-closed 校验**，
  新旧 push/tag 语义保持 `github.sha`。
- 已知限制：GitHub 仓库 `main` **未启用分支保护**（`GET branches/main/protection` 404；`rulesets` 为空），
  无 required status checks/审批强制配置，管理员可合并。需由负责人人工把关合并授权。

## 12. CI Job 结果

### PR 最新 CI（`pull_request` 事件）

Run **`50498295732`** @ `eb339ed23e9f67eed8643c2172a7a872afe905ce` —
https://github.com/yaoyongli1974-dotcom/BidCraft/actions/runs/50498295732

| Job | 结果 |
|---|---|
| python (lint + static checks) | success |
| python (pytest + regression) | success |
| postgres (real integration) | success |
| pg-compat (16→16 / 16→17 / 17→16 / 17→17) | success ×4 |
| web (lint + test + build) | success |
| docker (production image + compose hardening) | success |
| docx (CJK render + fidelity) | success |
| security (dependency audit) | success |
| security (bandit SAST) | success |
| security (secret scanning) | success |
| reliability (scheduler / sqlite lease / outbox / migration) | success |
| reliability (long-running smoke) | success |
| release evidence validation (fail-closed) | success |
| release decision (cloud evidence, fail-closed) | success |
| report (CI_REPORT.md) | success |

总计 18/18 success。

### 源分支 push CI

Run **`50498291423`** @ `eb339ed23e9f67eed8643c2172a7a872afe905ce`：18/18 success。

### 历史 Run 记录

| Run | SHA / 事件 | 结果 | 说明 |
|---|---|---|---|
| `50488935380` | `36e7358` push | success | 初始最终验证 CI |
| `50492470021` | `36e7358` pull_request | failure | release decision SHA mismatch（发现并修复） |
| `50495116002` | `3318e1c` pull_request | failure | step env 无法覆盖默认 `GITHUB_SHA`（发现并修复） |
| `50498295732` | `eb339ed` pull_request | **success** | PR 最新 CI，18/18 |
| `50498291423` | `eb339ed` push | **success** | 18/18 |

> 本报告提交后 PR head 会新增一个**仅文档**提交；该提交触发的新 CI 以 PR #22 最新 checks 为准（无业务代码差异）。
> 历史「源分支 18/18」不能替代 PR 检查：PR run `50498295732` 已独立验证为全绿。

## 13. 分支保护状态

- `gh api repos/yaoyongli1974-dotcom/BidCraft/branches/main/protection` → **404 Branch not protected**。
- `gh api repos/.../rulesets` → `[]`（无规则集）。
- 仓库设置：`allow_merge_commit=true`、`allow_squash_merge=true`、`allow_rebase_merge=true`、
  `delete_branch_on_merge=false`、`default_branch=main`。
- 结论：无 GitHub 强制 required checks / 审批要求；合并前的人工审批与合并方式由负责人在 Stage B 明确授权，
  不得以 CI 通过替代审批。

## 14. Dependabot 隔离状态

开放 Dependabot PR 共 **11** 个（全部 base=`main`，未升级、未合并、未关闭）：

| PR | 变更文件 | 与本 PR 重叠（文件级） | 评估 |
|---|---|---|---|
| #1–#4 | `.github/workflows/ci.yml`、`desktop-release.yml` | ci.yml（本 PR 仅增加 PR 事件 release SHA 对齐） | Actions major（checkout/setup-node/setup-uv/upload-artifact），独立升级 |
| #5 | `desktop-release.yml` | 无 | softprops/action-gh-release major |
| #10 | `web/package.json`、`package-lock.json` | 两文件 | React 19 major，不自动合并 |
| #12 | 同上 | 同上 | jest-dom major |
| #14 | 同上 | 同上 | @types/node major |
| #15 | 同上 | 同上 | lucide-react 1.x major |
| #20 | `uv.lock` | uv.lock | Python minor/patch 组（12 包），独立全量验证后处理 |
| #21 | `web/package*.json` | 同上 | npm minor/patch 组 |

- 无源码文件重叠；重叠仅锁文件/清单/CI 配置（合并时会有版本行 rebase，但当前 PR `mergeable=CLEAN`）。
- 依赖安全：本 PR CI `security (dependency audit)`（pip-audit + npm audit high）通过；GitHub Dependabot alerts API 返回 403（仓库未启用 alerts），无平台告警证据，已如实记录。
- 结论：Dependabot 与本次合并在功能上隔离；本轮不处理 Dependabot。

## 15. 剩余风险

- **R1 真实招标语料：BLOCKED** —— 尚未取得可合法使用的真实外部招标数据集；未用合成数据替代真实业务验收。
- **R2 OCR 识别质量：CONDITIONAL** —— 真实环境曾出现生僻人名误识（实测召回 0.833），不能宣称 100%；
  当前以「未替换图片必须人工复核」作为安全兜底；CI runner 无 tesseract，真实 OCR 仅本机验证；
  后续需建立真实图片样本集与识别评估（本 PR 未声称 CI 完整验证真实 OCR）。
- **R3 PDF final：UNSUPPORTED** —— 遵循 RC2 策略（HTTP/CLI/MCP/服务层统一 400），本次不开放。
- **R4 Dependabot：PENDING** —— 11 个开放 PR 保持独立处理，不在本次合并范围。
- **R5 第三方独立代码审查：未获得** —— CI 通过不等同于第三方代码审计完成，需明确记录。
- 补充：仓库 main 无分支保护/required checks；合并须负责人授权并人工确认；未创建 v0.35.3 Tag/Release；
  本次合并不代表 v0.35.3 正式发布。

## 16. 最终合并建议

**判定：CONDITIONAL PASS**

依据：
- ✓ 源分支 SHA `eb339ed` 与 main 基线 `dcb3ad0` 已核实；工作区干净；PR #22 创建成功且 `MERGEABLE/CLEAN`。
- ✓ 完整差异审查完成（191 files / +42247 -106 / 35 commits），无 P0/P1 阻塞缺陷；发现的 PR CI 发布证据 SHA 对齐问题已在源分支修复并重新全量验证。
- ✓ PostgreSQL 真实并发恢复验证通过（PG-R1..R8，本地 + CI 真实 PG + pg-compat ×4）。
- ✓ OCR 图片人工复核门禁有效（服务层/报告/apply/质检/里程碑/最终交付/前端全链路联动）。
- ✓ HTTP/CLI/MCP 服务端权限一致；跨项目访问拒绝；审计一致。
- ✓ 数据库迁移单 head `0032_final_deliveries`，无既有迁移修改，SQLite/PG 兼容矩阵通过。
- ✓ PR 最新 CI run `50498295732` @`eb339ed` 18/18 success（源分支 push run `50498291423` 亦全绿）。
- ✓ 分支保护状态已核实（未启用，无 required checks/审批）；审批由负责人把关。
- ✓ Dependabot 隔离已核实（11 个开放 PR 不属本次合并范围）。
- ✓ 剩余风险 R1–R5 已如实披露（BLOCKED/CONDITIONAL/UNSUPPORTED/PENDING/第三方审查缺失）。

**建议**：在负责人明确授权后按仓库既有策略合并 PR #22（不 force push、不绕过检查、不删除源分支、不自动创建 Tag/Release）。
合并后进入 Stage C：核实 main 新 HEAD、合并提交 SHA、main CI 全绿、迁移与核心 API/前端构建及版本文件（0.35.3）一致；
main CI 未全绿前不得进入 v0.35.3 正式发布流程。

**当前仅获得合并评审结论，不代表获得合并授权。Stage A 结束，等待负责人授权。**
