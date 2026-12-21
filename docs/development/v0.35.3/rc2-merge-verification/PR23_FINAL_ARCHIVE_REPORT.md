# PR #23 最终归档报告（PR23_FINAL_ARCHIVE_REPORT）

日期：2026-12-21（UTC+8）
仓库：`https://github.com/yaoyongli1974-dotcom/BidCraft`
授权：负责人明确指令“批准合并 BidCraft PR #23 到 main。授权 OpenCode 执行 Stage D 和 Stage E。”
范围：纯文档归档与证据闭环；未创建 Tag/Release，未执行生产部署或生产数据库迁移，未修改业务代码。

## 1. PR #23 合并结果

- PR：#23 https://github.com/yaoyongli1974-dotcom/BidCraft/pull/23，标题 `docs(v0.35.3): PR #22 合并后主分支集成验证报告`
- 远程实测：状态 **MERGED**，`mergedAt = 2026-12-21T14:55:02Z`
- 合并方式：GitHub merge commit（`gh pr merge 23 --merge`），未 force push、未删除源分支、未绕过检查或审批
- base：`main`（合并前 `aaac2af7f58e60af5b6dff5198b850ce28ed7cbc`）
- head：`docs/v0.35.3-post-merge-integration-report`（保留，合并后仍为 `722add5baaaee88055792ab7e0726aa24138ad61`）

## 2. 合并 SHA 与合并后 main SHA

- merge commit SHA / 合并后 main HEAD：`4a28e8b46a04bac45fe91b67a46559a0bc94431b`
- 合并后 main HEAD 由 `git fetch && git rev-parse origin/main` 实测；merge commit 由 `gh pr view 23 --json mergeCommit` 实测；两者一致。

## 3. 两份归档文件路径

1. `docs/development/v0.35.3/rc2-merge-verification/POST_MERGE_INTEGRATION_REPORT.md`
   - blob `5f35077daa2c0bf879eb69312246c1744f365931`（main 与审查 HEAD `722add5` 完全一致）
2. `docs/development/v0.35.3/rc2-merge-verification/PR23_ARCHIVE_REVIEW_REPORT.md`
   - blob `e2d13dd8f0cae75862421f33d406092ae9a78aa9`（main 与审查 HEAD `722add5` 完全一致）
- `git diff --stat 722add5 origin/main` 无输出；PR #23 仅新增上述两个文档（首个提交新增报告，后续提交新增审查报告、补充历史证据口径与 CI 结果）。

## 4. main CI 结果

合并后 main push CI：run `50827528142`，event `push`，head SHA `4a28e8b46a04bac45fe91b67a46559a0bc94431b`，`2026-12-21T14:55:04Z` → `15:16:58Z`，**completed / success，18/18 jobs success，0 failures**（python lint/pytest、web、postgres、docker、docx、pg-compat ×4、security ×3、reliability ×2、release evidence、release decision、report）。
合并前 PR 最新 CI：run `50821168905`（pull_request）与 `50821159390`（push）@`722add5`，均 completed/success，18/18 success；`mergeStateStatus=CLEAN`、`mergeable=MERGEABLE` 于合并前实测，无 review/评论/未解决线程/冲突。

## 5. 文档一致性结果

- PR #22 合并证据（merge commit `aaac2af7f58e60af5b6dff5198b850ce28ed7cbc`、merged_at `2026-12-19T15:41:30Z`、main CI `50506325645` 18/18）与 `POST_MERGE_INTEGRATION_REPORT.md` 一致。
- 测试统计（pytest 4394/0 fail/1090 skip、postgres 1096/0 fail、docx 28、pg-compat 4×1、web vitest 75 files/525 tests）经 JUnit 与本地 vitest 独立复核；skipped 未计为 passed，统计未跨环境累加。
- Alembic 单 head `0032_final_deliveries`（32 revisions）；R1 BLOCKED、R2 CONDITIONAL、R3 UNSUPPORTED、R4 PENDING、R5 PENDING 风险状态原样保留；集成报告已标注历史证据时点。
- 两份报告互引一致，不含虚构 SHA/链接/测试结论；工作区无业务代码或迁移变更。

## 6. 最终验收结论

**PASS（文档归档与证据闭环）**。PR #23 已在负责人授权下正常合并，main 包含完整、可追溯的两份归档报告，合并后 CI 全绿，无业务代码、迁移、Tag/Release、生产部署或生产数据库变更。

**正式发布准入仍未通过**：真实招标语料 BLOCKED、OCR CONDITIONAL、PDF final UNSUPPORTED、Dependabot 与第三方审查 PENDING；未创建 v0.35.3 Tag/Release，正式发布仍须另行任务书与授权。
