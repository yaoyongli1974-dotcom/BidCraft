# v0.35.3 P1 缺陷修复报告（P1_REMEDIATION_REPORT）

日期：2026-12-18
分支：`feat/v0.35.0-competitive-upgrade`（基线 `d75298dfc5cb5ab00444259bb9f185f2faeb4d8d` = tag v0.35.2）

## 1. P1-01：0031 迁移 SQLite / PostgreSQL 孤儿数据一致性

### 1.1 问题（基线代码事实）
- `bidcraft/migrations/versions/0031_anonymization_fk_integrity.py` 的 PostgreSQL 分支在
  `op.create_foreign_key` 前用 `_has_bad_data()` 检查孤儿行，孤儿存在时跳过并告警；
  **SQLite 分支**却直接 `_rebuild_table_authoritative(..., with_fks=True)` 重建整表加入全部
  `EXPECTED_FKS`。遇孤儿行时：要么重建后约束不可满足（后续写入失败），要么整表重建失败；
  且没有结果记录、没有 `PRAGMA foreign_key_check`、异常路径不恢复 `PRAGMA foreign_keys`。

### 1.2 修复（commit 2d44c38）
文件：`bidcraft/migrations/versions/0031_anonymization_fk_integrity.py`（revision id 不变，down 0030；不修改 0025—0030）

| 函数 | 变更 |
|---|---|
| `_orphan_count(bind, table, column, ref_table, ref_column)` | 只读 COUNT 孤儿检查（SQLite/PG 同一 SQL） |
| `_ensure_results_table()` / `_record_result()` | 新建 `anon_fk_migration_results` 表（id/migration/direction/dialect/table_name/parent_table/local_column/ref_column/orphan_count/result/detail/created_at），逐外键记录 `created` / `already_present` / `skipped_orphans` / `failed` / `foreign_key_check_ok` / `foreign_key_check_violations`；downgrade 保留记录表 |
| `_rebuild_table_authoritative(bind, table, *, with_fks, keep_fks=None)` | 支持只保留「无孤儿的合法外键子集」（`keep_fks`）；重建前后 `rows_before/rows_copied/rows_after` fail-closed 计数校验；异常时删除临时表 `__fk_rebuild` 并重新抛出；`try/finally` 恢复进入前的 `PRAGMA foreign_keys` 值（特定连接可能为 ON） |
| `_run_fk_migration()` upgrade（SQLite） | 先逐外键 `_orphan_count`，记录每个待添加外键的父表/子表/列/孤儿数/结果；无孤儿外键保留（`created`），有孤儿外键跳过（`skipped_orphans` + `logger.warning`），不删除任何数据；随后重建一次（`keep_fks = kept ∪ existing`）；结束执行 `PRAGMA foreign_key_check` 并对全部 `EXPECTED_FKS` 复核孤儿（被跳过的外键没有 REFERENCES 声明，PRAGMA 检查不覆盖它）→ 写入 `foreign_key_check_ok` / `foreign_key_check_violations` |
| `_run_fk_migration()` upgrade（PG） | 与基线一致（逐外键 `_has_bad_data` → ADD CONSTRAINT 或跳过+告警），新增结果记录 |
| 异常路径 | `_run_fk_migration` 记录 `failed` 结果后重新抛出；临时表被清理，无半重建表 |

### 1.3 测试
`tests/test_alembic.py`（+4，共 30 项通过）：
- `test_0031_sqlite_no_orphans_records_results_and_fk_check_clean`（A）
- `test_0031_sqlite_orphans_keep_data_skip_only_bad_fk_and_record`（B）
- `test_0031_sqlite_partial_orphans_keep_valid_fks_only`（B 细化）
- `test_0031_sqlite_midway_error_restores_pragma_and_leaves_no_partial_table`（C）

`tests/postgres/test_v0350_fk_integrity.py`（+1，共 4 项通过）：
- `test_pg_orphan_rows_skip_constraint_and_record_results`（E；使用真实 PostgreSQL 17）
- F（重复迁移 / downgrade→upgrade）由 `test_pg_downgrade_upgrade_cycle_preserves_data` 覆盖

命令与结果：
```
.venv/bin/python -m pytest -q tests/test_alembic.py            → 30 passed
BIDCRAFT_TEST_PG_URL=postgresql+psycopg://postgres:postgres@127.0.0.1:55432/bidcraft_test \
  .venv/bin/python -m pytest -q tests/postgres/test_v0350_fk_integrity.py → 4 passed
```

## 2. P1-02：最终导出文件与质检 artifact 绑定

### 2.1 问题（基线代码事实）
`bidcraft/api/routes/projects.py::export()`（基线 2889 行）：事务 1 内 `enforce_export_gate()`
校验「最近登记的 artifact」的交付质检/暗标绑定状态；事务 2 外调用 `export_docx()` /
`export_pdf()` 重新渲染到 `output/bid.docx` 并 `FileResponse` 返回。校验过的 artifact 与最终
下载字节并非同一份文件（证据链断点）。

### 2.2 修复（commit 527fe0b，迁移修正 commit 681394f）
新模块 `bidcraft/final_delivery.py`（~790 行）+ 模型 `FinalDelivery`（`final_deliveries` 表）+ 迁移
`0032_final_deliveries`（down `0031_anonymization_fk_integrity`）+ 路由扩展。

**状态机**：`generating → candidate → validating → approved → published`；失败终态
`rejected`（门禁拒绝）/ `failed`（渲染/发布/提交失败）；`recovery_required`（对账发现）。

**`deliver_final(project_id, fmt, actor, actor_user_id, force, force_reason, authorize_force, source)`** 六步：
1. 短事务：`enforce_export_gate(purpose='draft')`（过程门禁：未处置 blocking、过期 provenance、章节确认）→ 载入 ledger/nodes（无正文→409）→ 插入 `FinalDelivery(status='generating', active_key='active', version=next)`；`(project_id, active_key)` 唯一约束冲突 → 409「该项目已有另一个最终交付正在进行」。
2. 事务外：`_render_candidate()` 渲染到 `final_delivery/<id>/candidate.<fmt>`（docx 走 `export_docx` + `_require_docx_integrity`；pdf 走 docx→`export_pdf`）→ SHA256/大小/文件名；失败 `_mark_failed` 并 500。
3. 事务：CAS `generating→candidate`（写入 sha256/size/filename）→ `_register_artifact()` 登记候选为 `DeliveryArtifact` → CAS `candidate→validating` → `_run_candidate_qa()` 对候选文件执行 `build_delivery_report(report_type='full')`（写入 `QualityReport(source='delivery', artifact_id, artifact_sha256)` + `DeliveryQaCheck` + `delivery_qa.run` 审计）。
4. 事务：`_sha256_file(candidate)` 必须 == digest（质检后被改 → `_fail_gate`）；报告/检查必须属于本项目、本 artifact、本 sha；`_anonymization_sha_for()` 取暗标脱敏副本指纹（来自 `workflow._condition_blind_check`，`ok` 时返回 `sanitized_sha256`）；`enforce_export_gate(purpose='final', force, force_reason, authorize_force)`（`ExportGateError` → `_fail_gate(status=exc.status)`，`HTTPException` → `_fail_gate(status=exc.status_code)`）；`expected_anon and expected_anon != digest` → `_fail_gate`；`delivery_qa_state` 必须 `artifact_sha256==digest && report_id==report.id`；CAS `validating→approved`（`approved_at`, `forced`, `force_reason`）。
5. 事务外：`_publish_file()` 原子发布到 `deliverables/<sha12>-<filename>`（临时文件 + fsync + `os.replace`；同 sha 已存在复用、内容不同则递增序号；写后校验哈希）；失败 `_mark_failed` 并 500。
6. 事务：登记发布 artifact；写 `published_path/published_sha256/status='published'/published_at/active_key=None/artifact_id`；`record_audit('export.final', detail{delivery_id, candidate_id, quality_report_id, qa_check_id, artifact_id, sha256, anonymization_sha256, format, version, filename, gate:'passed', forced, force_reason, actor, user_id, delivered_at, source})`；**DB 提交失败 → unlink 发布文件 + `_mark_failed('发布记录提交失败')` + 500**（不留下可下载的正式交付件）。

**并发与恢复**：
- `(project_id, active_key)` 唯一约束保证同一项目同一时刻仅一个活动最终交付（并发请求 409）。
- `(project_id, version)` 唯一约束保证交付版本唯一。
- `_fail_gate` / `_mark_failed` 使用独立短事务落终态并释放 `active_key`（避免外层事务回滚丢失状态、避免留下 `generating` 僵死占位）。
- `reconcile_final_deliveries(db, project_id=None)`（`POST /projects/{ref}/deliveries/reconcile`，owner）：published 行物理文件缺失/哈希不一致 → 标记 `recovery_required` + `delivery.reconcile` 审计；统计无主发布文件。

**HTTP 变更**（`bidcraft/api/routes/projects.py`）：
- `POST /projects/{ref}/export`：`purpose=='final'` → `_export_final()` → `deliver_final(source='http')` → 返回已发布文件 `FileResponse`（字节 == 已质检候选 SHA256）。非 owner/admin 携带 `force=true` 在进入服务前直接 403「仅项目负责人可强制最终交付」。`purpose` 缺省 `draft` 路径保持基线行为不变。
- 新增：`GET /projects/{ref}/deliveries`、`GET /projects/{ref}/deliveries/{delivery_id}`、`POST /projects/{ref}/deliveries/{delivery_id}/download`（未发布 409 / 文件丢失 410 / 哈希不符 409）、`POST /projects/{ref}/deliveries/reconcile`（owner）。
- `bidcraft/collaboration/workflow.py::_condition_blind_check`：成功返回附带 `sanitized_sha256`；另加「`job.report.images.unchecked` / `image_pending` > 0 阻断」（防止旧任务 `passed=True` 但图片未检查被放行）。

**数据库**：新表 `final_deliveries`（`id, project_id FK CASCADE, status, file_format, version, active_key, filename, sha256, size, candidate_path, published_path, published_sha256, artifact_id FK SET NULL, quality_report_id FK SET NULL, qa_check_id FK SET NULL, anonymization_sha256, forced, force_reason, rejection_reason, actor, created_at, approved_at, published_at, updated_at`；唯一 `(project_id, active_key)`、`(project_id, version)`；索引 `ix_final_deliveries_project_status`、`ix_final_deliveries_project_id`）。迁移 `0032_final_deliveries` 幂等（inspect 判表），`forced` 用 `sa.false()` 兼容 SQLite/PG。

### 2.3 测试
`tests/test_v0353_delivery_binding.py`（14 项全过）：final 成功返回字节 SHA256 == 质检报告 == artifact == 暗标脱敏副本；候选被替换拒绝；报告 stale 拒绝；暗标指纹不一致拒绝；图片未检查阻断（含 `job.passed=True` 但 images.unchecked>0 的守卫）；存在未关闭 finding 拒绝；里程碑未完成拒绝；无权限强制 403；owner 强制须原因 + `delivery.final_force` + `export.final.forced` 审计；并发两个最终导出只产生一个 published 版本（另一 409）；发布失败标 failed 可重试（version 递增）；DB 提交失败清理已发布文件；DOCX/PDF 同一证据链（PDF 因 LibreOffice 输出非确定，验证「PDF 指纹与预登记不一致 → 409」；无 LibreOffice 时 skip）。

`tests/test_delivery_quality_gate.py` 两条 v0.35.2 语义测试改写为「基于 draft 渲染摘要登记暗标」适配新语义；`tests/test_v035_e2e_acceptance.py` 增加 final 成功链/阻断/豁免（见 FINAL_DELIVERY_EVIDENCE_REPORT）。

完整证据见 `FINAL_DELIVERY_EVIDENCE_REPORT.md`。

## 3. P2-01：HTTP / CLI / MCP 导出语义统一（commit de27981）

| 入口 | 变更 |
|---|---|
| HTTP | `POST /projects/{ref}/export` `purpose ∈ draft/preview/final`（默认 draft）；final 走统一 `deliver_final` |
| CLI (`bidcraft/cli.py::export`) | 新增 `--purpose`（draft 默认 / preview / final）；final → `deliver_final(source='cli', actor='system')`，打印已发布路径与 SHA256，`FinalDeliveryError` → 红字 + exit 1；非法值 exit 1；`bidcraft run` 内部导出显式 `purpose='draft'` |
| MCP (`bidcraft/mcp.py::export_document`) | inputSchema 新增 `purpose` enum `[draft, preview, final]` 默认 `draft`；描述明确区分草稿/正式交付；final → `deliver_final(source='mcp', actor='system', force, force_reason)` 返回 `{path, format, purpose:'final', sha256, delivery_id, version}`；xlsx 不支持 final（ToolError）；draft/preview 走 `enforce_export_gate(purpose=...)` |

测试 `tests/test_v0353_export_purpose_channels.py`（3 项）：HTTP + MCP final 返回相同 SHA256 且审计区分 `source`；CLI draft/preview/final（无证据被拦 → 登记证据后成功 → 审计 source=cli → 非法 purpose exit 1）；MCP 默认 draft 且 xlsx final 被拒。

## 4. 附带修复：图片替换闭环 apply 失败（commit a43bcf7）

`scripts/v0353_ocr_environment_check.py` 真实运行暴露基线缺陷：人工替换图片后
`apply_sanitization` 必失败 `RuntimeError: 替换图片后 DOCX 缺少媒体部件：image1.png`
（`_replacement_bytes` 同时以 `word/media/x.png` 与短名 `x.png` 登记，
`_verify_image_relations` 把短名当作缺失 zip 成员）。修复：
- `_replacement_bytes` 仅登记完整 part 路径（`word/media/<media>` 回退）。
- `replace_image(part=...)` 匹配支持 `word/media/<media>` 形式。
- `confirm_findings` 同步 `job.findings` 后整体重新赋值（JSON 列不感知嵌套 dict 原地修改）。
- `apply_sanitization` 复扫重建时 **DB 行 `verdict` 为权威**（不再被旧 JSON 快照覆盖）。

结果：`test_anonymize_images.py::test_manual_image_replacement_yields_valid_docx_and_passed` 等
通过；OCR 环境检查 `unchecked_and_manual_replace_flow` 从 FAIL 变为 PASS（`apply_status=applied`,
`passed=True`, `residual=0`, `replaced_images=1`）。

## 5. 结论

P1-01、P1-02、P2-01 均已完成并有自动化测试证据；未关闭 P1 = 0。附带发现的图片替换闭环缺陷已修复并回归。剩余非阻塞缺口见 `FINAL_DELIVERY_EVIDENCE_REPORT.md` / `PRODUCTION_RELIABILITY_REPORT.md`（无真实客户样本；无 Tesseract → OCR 真实执行 BLOCKED；PDF 渲染非确定性）。
