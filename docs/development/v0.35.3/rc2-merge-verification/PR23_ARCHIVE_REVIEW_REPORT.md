# PR #23 归档审查报告（PR23_ARCHIVE_REVIEW_REPORT）

执行日期：2026-12-20（UTC+8）
仓库：`https://github.com/yaoyongli1974-dotcom/BidCraft`
PR：#23 https://github.com/yaoyongli1974-dotcom/BidCraft/pull/23
状态范围：仅 Stage A/B/C（合并前检查、文档审查、PR 准备）。**本报告不构成 PR #23 合并授权。**

## 1. 执行日期与范围

本轮为 PR #22 合并后集成报告的纯文档归档与证据闭环审查；不重复执行业务代码整改、数据库迁移、Tag/Release、生产部署或生产数据库迁移。历史事实依据 2026-12-19 的 PR #22 合并及 main CI 证据。

## 2. PR #23 远程状态

- 目标：`main`；源分支：`docs/v0.35.3-post-merge-integration-report`。
- 远程核验：`origin/main = aaac2af7f58e60af5b6dff5198b850ce28ed7cbc`（仍为 PR #22 合并提交，未变化）。
- PR 状态：OPEN；`mergeable=MERGEABLE`；`mergeStateStatus=CLEAN`；`mergedAt=null`；无审查意见、无 PR 评论、无未解决 Review Thread、无冲突。
- 源分支初始 SHA：`e1a76398de258972af052f1b29fcf460645eec4f`；本轮因文档历史证据口径补充新增 `6a9de5e6e8f9b52d2fb64a1645bdb4551d6ac43d`；本报告作为后续文档提交加入同一 PR。
- 本任务书本身不构成合并授权；尚未收到“批准合并 BidCraft PR #23 到 main”。

## 3. main 当前 SHA

`aaac2af7f58e60af5b6dff5198b850ce28ed7cbc`（`git fetch --all` 后 `git rev-parse origin/main`；`gh pr view 22` 显示 baseOid 同值，仍包含 PR #22 合并结果）。

## 4. PR #23 源分支与最终 SHA

分支：`docs/v0.35.3-post-merge-integration-report`；审查基线 `e1a7639`；补充文档口径提交 `6a9de5e`；本审查报告提交后最终 SHA 以 GitHub 远程状态为准。

## 5. 文件变更清单

允许范围：`docs/development/v0.35.3/rc2-merge-verification/POST_MERGE_INTEGRATION_REPORT.md`（原提交 1 文件，+170 行）。
本轮新增：`docs/development/v0.35.3/rc2-merge-verification/PR23_ARCHIVE_REVIEW_REPORT.md`。
两份均为 docs-only；未包含 Python 业务代码、Web 前端代码、测试代码、数据库迁移、依赖清单、CI Workflow、Docker 配置、版本元数据或部署配置。`git diff --check` 通过。

## 6. 文档证据审查结果（Stage B）

- Git：`gh pr view 22` 远程实测 MERGED、base `dcb3ad0…`、head `59525a8…`、merge commit `aaac2af…`、merged_at `2026-12-19T15:41:30Z`、36 commits；报告区分合并前 main/源分支 SHA、merge commit、合并后 main SHA 三个不同SHA，并写明 merge commit 方式、源分支保留；`git diff 59525a8 aaac2af` 无业务差异。
- CI：远程 `gh run view 50506325645` = push@`aaac2af`，2026-12-19T15:41:33Z→16:01:04Z，completed/success，18/18 jobs success、0 failures；PR #22 合并前 `50501911654`(pull_request) 与 `50501904591`(push) @`59525a8` 均 18/18 success。报告未混用 PR CI 与 main CI；时间、SHA、事件一致。
- 测试：`gh run download 50506325645 --pattern '*junit*'` 后解析 JUnit XML：pytest 4394 tests/0 failures/0 errors/1090 skipped（pass 3304）；postgres 1096/0/0；docx 28/0/0；pg-compat 四组合各 1/0/0；postgres-reliability 11/0/0；v0344-api 56、archive 9、faults 8、migration 9、outbox 24、scheduler 12、smoke 1、sqlite-lease 14/0/0/1 skipped。报告未把 skipped 计为 passed、未把 CI PostgreSQL 与全量 pytest 或本地 PG17（1063 passed/3 skipped）相加。合并后本地定向回归 60 passed 单独标注，未与全量统计累加。
- Web：`web/node_modules/.bin/vitest run --reporter=dot` 本轮独立复核 75 files / 525 tests passed，与报告记录一致；web CI job success。
- 迁移：本地 Alembic `ScriptDirectory` 实测唯一 head `0032_final_deliveries`，32 revisions、链长 32；报告准确列示新增 8 个迁移（0025–0032），明确本轮无生产数据库迁移，测试库验证不等同生产环境升级成功。
- 风险：R1 真实外部招标语料 BLOCKED、R2 OCR 识别质量 CONDITIONAL、R3 PDF final UNSUPPORTED、R4 Dependabot PENDING、R5 第三方独立审查 PENDING 原样保留；报告明确 CI stub OCR 不代表真实 OCR 质量、Dependabot 未处理。
- 内容修正：`POST_MERGE_INTEGRATION_REPORT.md` 开头新增一句“本报告记录的是 PR #22 合并及其后 main 集成验证时的历史证据（2026-12-19 至 2026-12-20）……不应据此覆盖或改写本文记录的历史事实”，以满足 Stage C2 历史证据标注要求；其余 SHA/CI/测试/风险结论经远程实测一致，未修改。

## 7. CI 结果

PR 初始审查 SHA `e1a7639` 对应 PR CI `50508897057`（pull_request）completed/success，18/18 jobs success；push CI `50508859874` success。文档口径补充提交 `6a9de5e` 的 push CI `50816140954` 已触发；本报告提交后的最新 PR HEAD CI 状态以提交后 GitHub 实测为准（见文末更新）。文档归档未修改或弱化任何业务 CI 门禁。仓库未配置专门 Markdown lint；已执行 `git diff --check`，并逐项核查标题层级、表格、SHA/URL/路径、测试口径和风险状态。

## 8. 测试统计核对结果

均为真实来源，不互相累加：CI JUnit（pytest 4394/0fail/1090skip；postgres 1096/0fail；docx 28；pg-compat 4×1；reliability 11）；合并后本地 PG17 容器 tests/postgres 1063 passed/3 skipped；本地定向回归 60 passed（image review 11、anonymize images 8、delivery binding 13、export purpose 3、authorization 6、format policy 7、recovery 11）；本地 vitest 75 files/525 tests。测试数量不等于覆盖率。

## 9. 数据库迁移证据核对结果

Alembic 单 head 0032_final_deliveries；32 revisions、无断链；新增 0025–0032 共 8 个迁移；`git diff dcb3ad0..aaac2af -- bidcraft/migrations/versions` 不含对既有迁移的修改（依据合并验证与 main CI 证据）；SQLite pytest/reliability 与 PostgreSQL 1096 tests、pg-compat 四组合均 success。PR #23 无迁移文件变更，不执行生产迁移。

## 10. 剩余风险核对结果

R1–R5 状态与报告及任务书要求一致，未因 PR #22 合并或 main CI 全绿而升级；main 无分支保护/rulesets，无强制审批保障；未创建 v0.35.3 Tag/Release；合并完成不代表正式发布准入通过。

## 11. 文档修改记录

| 原始内容 | 修正内容 | 证据依据 |
|---|---|---|
| 缺少历史证据声明 | 在报告开头增加历史证据口径声明 | Stage C2 文档质量要求；不覆盖后续真实状态 |
其余内容经核对无需修正。

## 12. 是否包含非文档变更

否。PR 文件范围仅两份 Markdown 报告。

## 13. 是否存在冲突

否。PR `MERGEABLE` / `CLEAN`，main 未变化。

## 14. 合并准备结论

**CONDITIONAL PASS**：文档内容准确、PR 差异范围受控、初始 CI 全绿；条件为最新 PR HEAD 的完整 CI 结果确认，且合并须待负责人明确授权。未发现 P0/P1 阻塞、伪造证据或非文档变更。本结论不代表合并授权，也不代表正式发布准入。

## 15. 合并授权状态

**未获得**。任务书仅授权 Stage A/B/C；未授权合并 PR #23、直接推送 main、创建 Tag/Release、生产部署或生产数据库迁移。

## 16. 最新 CI 更新

最终 PR HEAD `3478b1b6584a0cd8e0c6b1c9dd7b8391d1bfbe24` 对应 PR CI `50816712358`（`pull_request`，2026-12-21 完成）：**completed / success，18/18 jobs success、0 failures、0 cancelled、0 in progress**（含 release evidence validation、release decision、report、python pytest、postgres、pg-compat ×4、web、docker、安全与可靠性全部成功）。同 SHA 的 push CI `50816701833` 同步触发（无需作为 PR 必需门禁等待）。无针对文档归档的专用 Markdown lint；已执行 `git diff --check`，并人工核对标题层级、表格、SHA/URL/路径、测试口径与风险状态。
