# v0.35.3 RC2 合并后主分支集成验证报告（POST_MERGE_INTEGRATION_REPORT）

日期：2026-12-19 / 2026-12-20（UTC+8）
仓库：`https://github.com/yaoyongli1974-dotcom/BidCraft`
目标分支：`main`
PR：#22 `feat: release v0.35.3 RC2 competitive upgrade and merge verification`

> 本报告记录的是 PR #22 合并及其后 main 集成验证时的历史证据（2026-12-19 至 2026-12-20）。后续 CI、main SHA 或 Dependabot 状态发生变化时，不应据此覆盖或改写本文记录的历史事实。

## 1. 合并授权依据

负责人于本轮对话中明确指令：

> 批准合并 BidCraft PR #22 到 main。授权 OpenCode 执行 Stage B1 正式合并及 Stage C 合并后集成验证。必须重新核实 PR、main、源分支和最新 CI 状态，严格遵守 Git 纪律，不绕过检查，不执行 Tag、Release、生产部署或生产数据库迁移。

授权仅覆盖 PR #22 合并与合并后验证；未授权 Tag/Release/生产部署/生产数据库迁移/Dependabot 处理/直接向 main 推送其他提交。

## 2. PR #22 最终状态

| 项 | 值 |
|---|---|
| PR | #22 https://github.com/yaoyongli1974-dotcom/BidCraft/pull/22 |
| 状态 | **MERGED** |
| merged_at | `2026-12-19T15:41:30Z` |
| 合并方式 | merge commit（`gh pr merge 22 --merge`，仓库允许 merge commit/squash/rebase；未 force push、未绕过检查、未绕过审批、未删除源分支） |
| base | `main` |
| head | `fix/v0.35.3-rc2-merge-verification`（保留，未删除） |
| merge_commit_sha | `aaac2af7f58e60af5b6dff5198b850ce28ed7cbc` |

合并前最后一次核验（B1-01）：PR OPEN、`mergeable=MERGEABLE`、`mergeStateStatus=CLEAN`、无 review/changes-requested、无冲突、PR/push 最新 CI 均 success、main 与源分支 SHA 未变。

## 3. 合并前 main SHA

`dcb3ad041fa5499f3a9910632df7469947c76b02`

## 4. 合并前源分支 SHA

`59525a81a55bab863c00819d7c6592857ae6caab`（= Stage A 最终 SHA，未发生未申报变更）

## 5. merge commit SHA

`aaac2af7f58e60af5b6dff5198b850ce28ed7cbc`

## 6. 合并后 main SHA

`aaac2af7f58e60af5b6dff5198b850ce28ed7cbc`（远程 `origin/main` 实测；合并树与 `59525a8` 树 `git diff` 为空，确认包含 PR #22 全部预期代码变更）

## 7. 合并时间和方式

- 合并时间：`2026-12-19T15:41:30Z`
- 方式：GitHub merge commit（保留 PR 全部 36 个提交历史）
- 源分支 `fix/v0.35.3-rc2-merge-verification` 保留在远程 `59525a8`，未删除
- 未创建 Tag、未创建 GitHub Release、未部署、未触碰生产数据库

## 8. PR CI 结果（合并前最新 HEAD `59525a8`）

| 事件 | Run | SHA | 结果 |
|---|---|---|---|
| pull_request | `50501911654` | `59525a81a55bab863c00819d7c6592857ae6caab` | completed / **success**，18/18 jobs success |
| push | `50501904591` | `59525a81a55bab863c00819d7c6592857ae6caab` | completed / **success**，18/18 jobs success |

## 9. main CI 结果（合并后）

Run **`50506325645`**（`push`，branch `main`，head SHA `aaac2af7f58e60af5b6dff5198b850ce28ed7cbc`）
创建 `2026-12-19T15:41:33Z`，完成 `2026-12-19T16:01:04Z`：
**completed / success，18/18 jobs success，0 failed / 0 cancelled / 0 in-progress**
URL：https://github.com/yaoyongli1974-dotcom/BidCraft/actions/runs/50506325645

## 10. 各 Job 真实状态（main run `50506325645`）

| Job | 结果 | 耗时区间 (UTC) |
|---|---|---|
| python (lint + static checks) | success | 15:41:39 → 15:41:52 |
| python (pytest + regression) | success | 15:41:39 → 15:58:29 |
| docker (production image + compose hardening) | success | 15:41:51 → 15:43:27 |
| web (lint + test + build) | success | 15:41:40 → 15:43:02 |
| postgres (real integration) | success | 15:41:40 → 15:49:37 |
| pg-compat (16→16) | success | 15:58:36 → 15:59:31 |
| pg-compat (16→17) | success | 15:58:51 → 16:00:04 |
| pg-compat (17→16) | success | 15:58:39 → 15:59:50 |
| pg-compat (17→17) | success | 15:58:35 → 15:59:41 |
| docx (CJK render + fidelity) | success | 15:41:40 → 15:42:17 |
| security (dependency audit) | success | 15:41:39 → 15:41:59 |
| security (bandit SAST) | success | 15:41:40 → 15:41:59 |
| security (secret scanning) | success | 15:41:39 → 15:41:46 |
| reliability (scheduler / sqlite lease / outbox / migration) | success | 15:41:39 → 15:42:29 |
| reliability (long-running smoke) | success | 15:41:44 → 15:42:01 |
| release evidence validation (fail-closed) | success | 16:00:12 → 16:00:26 |
| release decision (cloud evidence, fail-closed) | success | 16:00:33 → 16:00:46 |
| report (CI_REPORT.md) | success | 16:00:53 → 16:01:04 |

JUnit 工件统计（`gh run download 50506325645 --pattern '*junit*'` 解析）：

| 工件 | tests | failures/errors | skipped |
|---|---|---|---|
| pytest-results.xml | 4394 | 0 | 1090（CI 环境条件跳过；pass = 3304） |
| pg-results.xml (postgres real integration) | 1096 | 0 | 0 |
| pg-compat-results.xml ×4 | 1 ×4 | 0 | 0 |
| docx-results.xml | 28 | 0 | 0 |
| postgres-reliability.xml | 11 | 0 | 0 |
| v0344-api.xml | 56 | 0 | 0 |
| v0344-archive.xml | 9 | 0 | 0 |
| v0344-faults.xml | 8 | 0 | 0 |
| v0344-migration.xml | 9 | 0 | 0 |
| v0344-outbox.xml | 24 | 0 | 0 |
| v0344-scheduler.xml | 12 | 0 | 0 |
| v0344-smoke.xml | 1 | 0 | 0 |
| v0344-sqlite-lease.xml | 14 | 0 | 1 |

## 11. 数据库迁移验证

- 本地 `ScriptDirectory`（`bidcraft/migrations`）：**唯一 head = `0032_final_deliveries`**，共 32 revision，`walk_revisions("base","heads")` 链路长度 32，无多 head、无断链/孤立 revision。
- 本 PR 引入迁移文件 8 个：`0025_anonymization`、`0026_delivery_quality`、`0027_template_center`、`0028_bid_workflow`、`0029_bid_outcomes`、`0030_quality_remediation`、`0031_anonymization_fk_integrity`、`0032_final_deliveries`。
- 未修改任何既有历史迁移文件（`git diff dcb3ad0..aaac2af -- bidcraft/migrations/versions` 中仅新增 8 个文件）。
- 重点：`0031_anonymization_fk_integrity`（SQLite 重建表/PG ADD CONSTRAINT，幂等、保留数据、孤儿行跳过告警）、`0032_final_deliveries`（最终交付记录、候选/正式状态、SHA256 指纹、项目关联、恢复状态）。
- 迁移相关自动化测试（main CI）：`tests/postgres/test_v032_migrations.py`、`test_v0341_migration_matrix.py`、`test_v0350_fk_integrity.py` 等包含在 postgres 1096 tests（0 failure）；`v0344-migration` 9 passed；`reliability (scheduler / sqlite lease / outbox / migration)` success；SQLite 迁移兼容包含在 pytest 套件。
- 未连接任何生产数据库。

## 12. SQLite / PostgreSQL 兼容验证

- SQLite：main CI `python (pytest + regression)` 3304 passed / 1090 skipped / 0 failed；`reliability (scheduler / sqlite lease / outbox / migration)` success；本地新增/核心定向测试 60 passed。
- 真实 PostgreSQL：
  - main CI `postgres (real integration)`：1096 tests / 0 failed / 0 skipped（services `postgres:16-alpine`）。
  - main CI `pg-compat` 四组合（16→16、16→17、17→16、17→17）：全部 success。
  - 合并后本地真实 PostgreSQL 17（临时容器 `bidcraft-pg-merge-test`，独立测试库 `bidcraft_test`，127.0.0.1:55450）：
    `BIDCRAFT_TEST_PG_URL=... pytest -q -o addopts="" tests/postgres` → **1063 passed, 3 skipped**（116.70s）；
    `test_v0353_final_delivery_recovery_pg.py + test_v0350_fk_integrity.py + test_v032_migrations.py` → 16 passed（8.00s）。
- 无 schema 意外变更，迁移升/降级往返、孤儿外键处理与约束/索引一致性由测试覆盖。

## 13. 核心业务回归结果（合并后本地执行）

命令：`.venv/bin/python -m pytest -q -o addopts="" tests/test_v0353_image_review_gate.py tests/test_anonymize_images.py tests/test_v0353_delivery_binding.py tests/test_v0353_export_purpose_channels.py tests/test_final_delivery_authorization.py tests/test_final_delivery_format_policy.py tests/test_final_delivery_recovery.py`
→ **60 passed**（118.18s）。

覆盖映射：

- **图片匿名化**：`test_v0353_image_review_gate.py`（11）覆盖 OCR 未命中→待人工复核、`reviewed_clean` 通过、`flagged` 生成高风险拦截 finding 并阻断、apply 重建保留复核结论、报告/质检/里程碑门禁联动；`test_anonymize_images.py`（8）覆盖图片扫描、OCR 命中/失败/不可用、替换图片校验/复扫、SHA256 与关系有效性。
- **最终交付**：`test_v0353_delivery_binding.py`（13）覆盖候选→质检→门禁→发布 SHA256 绑定、文件变更/篡改失效、跨项目/旧任务拒绝、恢复逻辑；`test_final_delivery_recovery.py`（11）覆盖故障注入矩阵、幂等、并发、路径安全、审计；`test_v0353_export_purpose_channels.py`（3）覆盖 HTTP/CLI/MCP purpose 一致；`test_final_delivery_format_policy.py`（7）验证 PDF final 统一稳定 400、DOCX final 正常、PDF draft/preview 可用；`test_final_delivery_authorization.py`（6）验证 owner/admin 强制授权、editor/viewer 403、CLI 本机管理员边界、MCP force 默认拒绝、服务层无回调 403。
- PostgreSQL 服务级并发/恢复：PG-R1..R8（10 用例）在 main CI postgres 与本地 PG17 均通过（并发恢复单发布、事务回滚无未追踪文件、不同 SHA 409、篡改拒绝、幂等、项目删除并发、审计原子性）。

## 14. 安全与权限回归

- main CI 安全门禁全部 success：`security (bandit SAST)`、`security (secret scanning)`（gitleaks）、`security (dependency audit)`（pip-audit + npm audit high）。
- 权限与接口一致性：HTTP/CLI/MCP `final` 统一复用 `deliver_final`；MCP force 无授权上下文 fail-closed 403；CLI 强制需本机管理员边界 + ≥4 字原因 + 审计；HTTP 强制需 owner/admin + 原因 + 审计；跨项目访问 404/403 由测试覆盖；审计事件与业务同事务（含 `export.final.recover` 原子性测试）。
- 格式支持策略：DOCX final 支持；PDF draft/preview 支持；PDF final 在 HTTP/CLI/MCP/服务层统一 400（未放开）。
- 未新增高危安全问题；无跨企业/跨项目数据泄漏迹象。

## 15. 前端回归

- main CI `web (lint + test + build)` success（15:41:40 → 15:43:02）：包含 Vitest 75 files / 525 tests passed、tsc、eslint、vite build。
- 图片人工复核 UI：`AnonymizationTab.test.tsx`（7 tests）覆盖待人工复核提示徽标/计数、确认无身份信息/标记需替换操作、替换图片登记 SHA256、异步轮询、失败反馈；三种状态（pending_review / reviewed_clean / ocr_detected）展示与服务端一致；页面刷新后由服务端持久化状态恢复；前端按钮受 `canWrite` 控制且后端强制权限，无仅前端放行路径。

## 16. 剩余风险（如实保留，未升级）

| 风险 | 状态 | 说明 |
|---|---|---|
| 真实外部招标语料验证 | **BLOCKED** | 未取得可合法使用的真实外部招标数据集；未用合成数据替代真实业务验收 |
| OCR 识别质量 | **CONDITIONAL** | 真实环境召回非 100%（实测 0.833，生僻人名误识）；以未替换图片强制人工复核兜底；CI runner 无 tesseract，真实 OCR 仅本机验证 |
| PDF 最终交付 | **UNSUPPORTED** | 沿用 RC2 策略统一 400，未在本次放开 |
| Dependabot 11 个 PR | **PENDING** | #1–#5、#10、#12、#14、#15、#20、#21 仍开放，独立处理，未合并/删除/升级 |
| 第三方独立代码审查 | **PENDING** | 仍未获得独立第三方代码审计；CI 通过不等同第三方审查 |

补充：`main` 未启用分支保护/rulesets，无 GitHub 强制审批保障（依赖负责人授权与人工审查）；未创建 v0.35.3 Tag/Release；本合并完成不代表 v0.35.3 正式发布。

## 17. 是否满足后续正式发布准入条件

- **合并与 main 集成验证：通过**。PR #22 已按授权以 merge commit 合并；main CI run `50506325645` 18/18 success；迁移单 head/兼容矩阵通过；核心业务、安全权限、前端回归通过；无新增 P0/P1 缺陷。
- **正式发布准入：尚未满足（需另行任务书）**。原因：
  1. 真实招标语料验证仍 BLOCKED；OCR 质量 CONDITIONAL；PDF final UNSUPPORTED；
  2. Dependabot 11 个开放 PR 与第三方独立审查仍 PENDING；
  3. 未执行正式发布准入任务书（版本元数据核验、Tag/Release、生产部署准入、生产数据库迁移等均未授权）。
- 后续应在独立任务书《BidCraft v0.35.3 正式发布、版本元数据核验与生产部署准入专项任务书》中，基于 main HEAD `aaac2af7f58e60af5b6dff5198b850ce28ed7cbc` 完成发布准入核验后方可创建 `v0.35.3` Tag/Release。
