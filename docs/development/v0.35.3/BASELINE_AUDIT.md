# v0.35.3 基线审计报告（BASELINE_AUDIT）

日期：2026-12-17
审计人：OpenCode（自动化执行）
仓库：https://github.com/yaoyongli1974-dotcom/BidCraft

## 1. Git 基线

| 项目 | 值 |
|---|---|
| 当前分支 | `feat/v0.35.0-competitive-upgrade` |
| 基线 HEAD（= 标签 `v0.35.2` 指向） | `d75298dfc5cb5ab00444259bb9f185f2faeb4d8d` |
| main HEAD（= origin/main） | `dcb3ad041fa5499f3a9910632df7469947c76b02` |
| 专项分支领先 main | 11 个提交（本报告为 v0.35.2 基线时点；v0.35.3 完成时点为 19 个，见 `rc2/BASELINE_AUDIT.md`） |
| 专项分支落后 main | 0 个提交 |
| 工作树 | 干净（无未提交/未跟踪改动） |
| 最新 Release | `v0.35.2 — 发布证据门禁迁移`（指向 d75298d） |
| 历史 Tag | v0.35.0（8edf425）、v0.35.1（3106612）、v0.35.2（d75298d） |
| 未合并 PR | 仅 10 个 dependabot 依赖升级 PR，无业务 PR |

main..HEAD 提交清单（11）：

```
d75298d fix(release): migrate release evidence gate constants to v0.35.2
5f87a02 fix(ci): bandit SAST 门禁、gitleaks 历史指纹与 v0.35.1 镜像标签一致性
3106612 chore(release): v0.35.1 version bump, changelog and release notes
aad0257 docs(v0.35.0 RC1): 专项硬化报告（13 份，实测数据）
aaf864c fix(v0.35.0 RC1): P1-02 平台公共模板权限收紧
dc0babd fix(v0.35.0 RC1): P1-03 暗标表外键完整性（0025 与 ORM 对齐 + 0031 补齐迁移）
a92ded3 fix(v0.35.0 RC1): P0-02 暗标副本SHA256绑定交付件 + P0-03 草稿/最终交付语义分离 + P1-04 质检可靠性
b08e573 fix(v0.35.0 RC1): P0-01 暗标图片真实脱敏与 P1-01 真实异步任务闭环
8edf425 chore(release): v0.35.0 version bump, changelog and release notes
ce526c0 feat(v0.35.0): web UI for anonymization, delivery QA, quality diff/remediation, authoring modes, template center, workflow and metrics
bc6a8bf feat(v0.35.0): backend capabilities P0-01/02/03 and P1-01..05
```

## 2. 版本文件一致性

| 位置 | 值 |
|---|---|
| `pyproject.toml` | `version = "0.35.2"` |
| `bidcraft/__init__.py` | `__version__ = "0.35.2"` |
| `web/package.json` | `"version": "0.35.2"` |
| `web/package-lock.json` | root + packages[""] = 0.35.2 |
| `uv.lock`（bidcraft 包） | 0.35.2 |
| `deploy/docker-compose.yml` | `image: bidcraft:0.35.2`（含 test 服务） |
| `CHANGELOG.md` 顶部 | `## v0.35.2 (2026-12-17) · 发布证据门禁迁移` |
| `docs/release-notes/` | 含 `v0.35.0.md`、`v0.35.1.md`、`v0.35.2.md` |
| Alembic 单 head | `0031_anonymization_fk_integrity`（down 0030_quality_remediation） |

## 3. v0.35.0—v0.35.2 已实现功能（来自真实代码）

### 3.1 暗标引擎（P0-01）
- `bidcraft/documents/anonymize_rules.py`、`anonymize.py`、`anonymize_report.py`：DOCX 扫描（正文/表格/嵌套表格/页眉页脚/文本框/超链接/图片 Logo 线索+可选 OCR/核心属性/custom.xml/app.xml/comments/修订/隐藏文字），`sanitize_docx(image_replacements=...)`、`rescan_docx/rescan_residual`；`parse_docx_part_xml` 拒绝 `<!DOCTYPE`/`<!ENTITY`。
- `bidcraft/anonymization.py`：`run_scan`、`confirm`、`replace_image`、`apply_sanitization`、`claim_scan_slot`、`validate_replacement_image`；`passed` 条件 = 结构校验 && 无残留 && 高风险未确认==0 && image_pending==0 && images_unchecked==0 && sanitized_sha256 生成。
- `bidcraft/api/routes/anonymization.py`：`POST /projects/{ref}/anonymization/scan`（multipart，≤50MB，`?async=true`）、`/scan-ref`、`GET /{job_id}`、`POST /{job_id}/confirm`、`POST /{job_id}/replace-image/{finding_id}`、`POST /{job_id}/apply(?async=true)`、`GET /{job_id}/report`、`DELETE /{job_id}`。
- `bidcraft/workers/anonymize.py`：Job `kind='anonymize'`，`phase=scan|apply`，幂等。
- 前端：`web/src/components/AnonymizationPanel.tsx`、`web/src/api/anonymization.ts`。

### 3.2 最终交付文件独立质检（P0-02）
- `bidcraft/evaluation/delivery_quality.py`：`build_delivery_report(db, project, artifact, report_type, created_by, previous_report_id)`、`match_anonymization_job(db, project_id, artifact_sha256)`（仅精确匹配 `status=='applied' && sanitized_sha256==artifact_sha256`）、`_anonymization_findings`、`check_is_stale`、`latest_check`、`latest_artifact`、`gate_status`、`_DocxDocument`（含 `full_text` 文本框/页眉页脚、`nested_tables`）、`_PdfDocument`、`_pdf_check_text_quality`（无文本层 → blocking `DQ-PDF-NO-TEXT`）。
- 模型：`DeliveryArtifact`、`DeliveryQaCheck`、`DeliveryQaWaiver`（`bidcraft/models.py` 1626 起）。
- `bidcraft/api/routes/delivery_quality.py`：`POST/GET /projects/{ref}/delivery-quality/checks`、`GET .../checks/{id}`、`GET .../checks/{id}/report?type=`、`POST .../checks/{id}/waive`、`GET .../status`；`_register_artifact`（同 sha256 复用 artifact 行）。
- `bidcraft/workers/delivery_quality.py`：Job `kind='delivery_qa'`。

### 3.3 导出用途与最终门禁（P0-03）
- `bidcraft/export_gate.py`：`EXPORT_PURPOSES=('draft','preview','final')`、`FINAL_PURPOSES={'final'}`、`enforce_export_gate(..., purpose=)`、`_delivery_final_gate()`（依赖 `workflow._condition_blind_check`、`delivery_qa_state`、`_condition_delivery_qa`、`BidMilestone(key='delivery')`）、`enforce_delivery_qa_gate`、`waive_delivery_qa`；force 写 `delivery.final_force`/`delivery_qa.force`/`export.force` 审计。
- HTTP：`bidcraft/api/routes/projects.py` `export()`（2889 行）先门禁后渲染；`ExportRequest.purpose: Literal['draft','preview','final']='draft'`（`bidcraft/api/schemas.py`）。
- CLI：`bidcraft/cli.py` `export()`（712 行）与 `run` 内导出（973 行）调用 `enforce_export_gate(source="cli")`，**尚未传 purpose**。
- MCP：`bidcraft/mcp.py` `_tool_export_document`（245 行）调用 `enforce_export_gate(source="mcp")`，inputSchema **无 purpose**。
- 里程碑：`bidcraft/collaboration/workflow.py` `_condition_blind_check`（323 行）、`_condition_delivery_qa`（427 行）、`_condition_approvals` 等。

### 3.4 质检版本差异与整改闭环（P0-03）
- `bidcraft/evaluation/version_diff.py`、`remediation.py`，`GET /projects/{ref}/evaluation/reports/diff?from=&to=`，finding 指派/证据/重开/历史；前端 `QualityTab.tsx`。

### 3.5 多模式编制（P1-01）
- `bidcraft/generation/outline.py`（模式 quick/scoring-driven/custom/history + 既有 auto/package/scoring/tender-format）、`bidcraft/generation/authoring.py`、`GET /projects/{ref}/authoring/modes`。

### 3.6 企业模板中心（P1-02）
- `bidcraft/enterprise/templates.py`：`BidTemplate`/`BidTemplateVersion`；平台模板仅 `enabled && review_status==published` 对普通用户可见（管理员全量）。

### 3.7 知识资产复用（P1-03）
- `bidcraft/knowledge_assets.py`（10 类资产、生命周期派生态）、`bidcraft/enterprise/recommendations.py`（四目标推荐，仅企业隔离库，过期/未发布剔除，`reference_only=True`）。

### 3.8 投标工作流（P1-04）与经营指标（P1-05）
- `bidcraft/collaboration/workflow.py`（里程碑、任务、`_condition_*`）、`bidcraft/api/routes/workflow.py`。
- `bidcraft/enterprise/metrics.py`、`bidcraft/api/routes/enterprise_metrics.py`（真实 `BidOutcome` 口径，无数据返回 null）。

### 3.9 迁移
- `0025_anonymization`（已含 FK）、`0026_delivery_quality`、`0027_template_center`、`0028_bid_workflow`、`0029_bid_outcomes`、`0030_quality_remediation`、`0031_anonymization_fk_integrity`。

## 4. 已通过的测试范围（v0.35.2 基线，来自上一轮最终记录）

| 套件 | 结果 |
|---|---|
| 后端全量 pytest（`--ignore=tests/postgres`） | 3229 passed, 19 skipped（810.76s） |
| PostgreSQL 真实集成（docker postgres:17，`tests/postgres`） | 1052 passed, 3 skipped |
| 前端 Vitest | 524 passed；tsc 0；eslint 0 error；vite build ✓ |
| Ruff | clean |
| CI（run 50024432162，18/18 作业） | 全部 success（含 bandit、gitleaks、release evidence、pg-compat 矩阵） |
| 性能（`scripts/v0350_anonymize_benchmark.py`，实测） | 10.61MB 扫描 0.022s / 脱敏 0.277s；31.75MB 0.043/0.810s；54.07MB 0.068/1.328s；峰值 RSS 146.8/242.5/346.9MB |

## 5. 历史 CONDITIONAL PASS 遗留事项

来自 `docs/development/v0.35.0/hardening/FINAL_RC1_ACCEPTANCE_REPORT.md`：
1. 无真实客户招标/投标样本（真实业务链以项目内合成 DOCX 验证）。
2. 本机无 Tesseract，OCR 仅验证「探测不可用 → unchecked 阻断」路径，未执行真实 OCR 识别。
3. 0031 迁移遇孤儿行时跳过约束并告警（不删数据）——**本轮 P1-01 要求补齐 SQLite 分支等价检查与可追溯记录**。
4. `release-evidence` 门禁失败属仓库既有问题，已于 v0.35.2 迁移常量修复。

## 6. 本轮（v0.35.3）实际整改范围（基于对真实代码的核查确认）

| 编号 | 问题（真实代码位置） | 本轮整改 |
|---|---|---|
| P1-01 | `0031_anonymization_fk_integrity.py` SQLite 分支 `_rebuild_table_authoritative` 直接重建表，未做 `_has_bad_data` 检查，遇孤儿行时整表重建会直接失败或静默添加不可满足约束；无迁移结果记录、无 `PRAGMA foreign_key_check` 校验、异常路径不恢复 `PRAGMA foreign_keys` | SQLite 与 PG 同语义：逐外键检查孤儿数量，记录结果（父表/子表/列/孤儿数/结果）到迁移日志与 `anon_fk_migration_results` 表；有孤儿 → 仅跳过该外键（`with_fks=False` 重建或部分子集），不删数据；无孤儿 → 建外键；迁移后 `PRAGMA foreign_key_check`；try/finally 恢复 PRAGMA；异常路径清理临时表 |
| P1-02 | `projects.py:export()` 门禁在事务 1 通过后，事务 2 外调用 `export_docx/export_pdf` 重新生成文件并直接 `FileResponse` 返回 → 门禁校验的 artifact 与返回字节不是同一份 | 新增不可变最终交付候选流程：生成候选文件（临时文件，先存 `output/` 不会覆盖正式件）→ SHA256 → 对候选执行 `build_delivery_report`（delivery_qa 绑定）→ 最终门禁校验 `candidate.sha256 == report.artifact_sha256` 与 `== anonymization.sanitized_sha256`（适用时）→ 原子 `os.replace` 发布到 `deliverables/` 正式交付件 + `DeliveryArtifact` 登记（唯一约束防并发）→ 审计 → 返回已发布文件字节（与已质检文件 SHA256 完全一致） |
| P2-01 | `cli.py export()` 无 purpose 参数；`mcp.py export_document` 无 purpose；`cli run` 无 purpose | 三入口统一 `purpose ∈ draft/preview/final`（默认 draft）；final 一律走统一最终交付服务（候选生成→质检→门禁→发布），不得各自实现绕过逻辑；CLI/MCP final 记录操作身份与审计（`export.final` / `export.run` purpose=final） |
| P2-02 | `tests/test_v035_e2e_acceptance.py` 仅测 draft 导出；更强 final 路径未覆盖 | 新增 `purpose=final` 完整成功链与 9 类阻断场景测试、强制豁免测试 |
| 生产可靠性 | `scripts/v0350_anonymize_benchmark.py` 仅 4 组顺序+4线程；无 OCR 环境检查脚本；无恶意 DOCX 安全测试 | 新增 `scripts/v0353_ocr_environment_check.py`、`scripts/v0353_production_soak.py`、`tests/test_v0353_docx_security.py` |
| 文档 | 无 | `docs/development/v0.35.3/*` 6 份 + `docs/release-notes/v0.35.3.md` + 合入 main 准备报告 |

## 7. 明确排除的非本轮工作

- 不重新实现暗标/交付质检/工作流/模板/知识检索引擎（复用 v0.35.0—v0.35.2 实现）。
- 不修改 0025—0030 已发布迁移。
- 不解决 Tesseract 运行环境本体（仅提供环境检查脚本并如实报告 BLOCKED）。
- 不改动 dependabot PR。
- 不合并 main、不创建正式 Release（除非验收完成后按第 8 章条件执行，且需满足全部合并前条件；见 `MERGE_READINESS_REPORT.md`）。
- 不删除/移动既有 Tag v0.35.0/v0.35.1/v0.35.2。
- 不升级第三方依赖。

## 8. 结论

基线核实通过：分支、HEAD、Tag、版本文件、迁移头均与任务书一致；工作树干净；无用户未提交工作被覆盖。开始阶段 1 实施。
