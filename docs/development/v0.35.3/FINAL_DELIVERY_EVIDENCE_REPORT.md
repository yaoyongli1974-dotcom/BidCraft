# v0.35.3 最终交付证据链报告（FINAL_DELIVERY_EVIDENCE_REPORT）

日期：2026-12-18
分支：`feat/v0.35.0-competitive-upgrade`

## 1. 目标与结论

目标（任务书 P1-02 / P2-02）：消除「门禁校验的 artifact ≠ 最终下载文件」的证据链断点；
最终交付件必须满足 `candidate.sha256 == quality_report.artifact_sha256 == artifact.sha256 == anonymization.sanitized_sha256`（暗标规则适用时），并且下载字节与已质检候选文件逐字节一致。

**结论：PASS**（自动化测试与真实 DOCX E2E 实测）。
剩余条件：无真实客户投标样本（以项目离线生成 + 测试目录真实 DOCX 验证）；PDF 候选因 LibreOffice 输出非确定性无法预登记指纹，PDF 以「指纹不一致必须 409」验证（见 §5）。

## 2. 证据链（实现）

```
原文件 ──(anonymization scan/confirm/apply)──> sanitized copy
     source_sha256                                 sanitized_sha256
                                                      │
POST /export purpose=final                            │ (workflow._condition_blind_check
     │                                                 │  要求 applied+passed+sanitized 文件哈希一致+图片无未检查)
     ▼                                                 ▼
deliver_final:
  1) 过程门禁（export_gate purpose=draft）
  2) 渲染候选 output/final_delivery/<id>/candidate.<fmt>  sha256 = D
  3) 登记 candidate 为 DeliveryArtifact(sha=D)；build_delivery_report →
     QualityReport(source='delivery', artifact_id, artifact_sha256=D) + DeliveryQaCheck + delivery_qa.run 审计
  4) 最终门禁：重新计算 candidate sha == D；报告/检查绑定 project/artifact/D；
     expected_anon == D（若项目有暗标任务）；delivery_qa_state.artifact_sha256==D 且 report_id 一致；
     enforce_export_gate(purpose='final')（delivery_qa / blind_check / delivery 里程碑）；
     CAS validating→approved
  5) 原子发布 deliverables/<sha12>-<filename>（tmp + fsync + os.replace）；发布后校验 sha == D
  6) 登记 published artifact；FinalDelivery.status=published, active_key=None；
     audit export.final{delivery_id, candidate_id, quality_report_id, qa_check_id, artifact_id,
                        sha256, anonymization_sha256, format, version, filename, gate:'passed',
                        forced, force_reason, actor, user_id, delivered_at, source}
  返回 FileResponse(published_path)  ← 字节与 D 完全一致
```

## 3. 测试证据

### 3.1 单元/集成：`tests/test_v0353_delivery_binding.py`（14 项，全部通过，命令见下）
```
.venv/bin/python -m pytest -q tests/test_v0353_delivery_binding.py
→ 14 passed in 76.79s
```
覆盖任务书 4.4 的 13 个场景：
1. final 成功：响应 SHA256 == FinalDelivery.sha256 == published_sha256 == QualityReport.artifact_sha256 == row.anonymization_sha256；download 端点字节一致；`export.final` 审计含全部字段。
2. 文件生成后被替换 → 409（候选/artifact 被改）。
3. 质检报告 stale → 409（`status.state == blocked`, `stale=True`）。
4. 暗标指纹不一致 → 409「暗标」。
5. 图片未检查 → 409（含 `job.passed=True` 但 `report.images.unchecked>0` 的守卫）。
6. 存在未关闭 finding（候选质检 needs_fix）→ 409「整改」。
7. 里程碑未完成 → 409「里程碑」。
8. 普通成员 force → 403，不产生 published 行。
9. owner force：须原因（<4 字 400）、写 `delivery.final_force` + `export.final.forced=true` 审计。
10. 并发两个最终导出：`(project_id, active_key)` 唯一约束 → 一个 200 一个 409，仅 1 个 published；重复发布同一内容复用同一路径/SHA。
11. 发布失败（monkeypatch `_publish_file` 抛 OSError）→ 500，行 `failed`、`active_key` 释放、无遗留发布文件；恢复后重试 200（version=2）。
12. DB 提交失败（第 4 次 `session_scope` 抛错）→ 500，已写发布文件被 unlink，无 published 行，行标 `failed`。
13. DOCX 与 PDF 走同一证据链：DOCX 成功链；PDF 候选指纹与预登记不一致 → 409（无 LibreOffice 时 skip）。

### 3.2 E2E：`tests/test_v035_e2e_acceptance.py`（4 项，全部通过）
```
.venv/bin/python -m pytest -q tests/test_v035_e2e_acceptance.py → 4 passed
```
- `test_v035_business_chain_with_real_docx`（v0.35.0 基线链，未改动）
- `test_v0353_final_delivery_e2e_success_and_audit`：真实招标文件 → 解析 → 评分驱动大纲 → 生成正文 → 确认章节 → 事实补齐（project.name/number/buyer, bidder.name）→ 正文补商务要素（投标人/报价/Markdown 表格）→ 整改占位符与条款响应 → draft 渲染取摘要 → 登记暗标任务（sanitized_sha256=候选摘要）+ 里程碑 → `purpose=final` 200：
  SHA256 == 已质检候选 == FinalDelivery.sha256 == published_sha256 == anonymization_sha256；QualityReport artifact_id/artifact_sha256 绑定；`export.final` 审计 `gate='passed'`；`/deliveries` 列表与 download 端点字节一致。
- `test_v0353_final_delivery_e2e_block_scenarios`：7 类阻断（未暗标、图片未检查、指纹不一致、里程碑未完成、报告 stale（发布文件追加 1 字节）、未整改 needs_fix、无权限 viewer 403 含 force）；每类均确认 `_published(pid) == []`。
- `test_v0353_final_delivery_force_waiver_audit_and_traceable`：无证据 409 → 短原因 400 → owner 强制 200（SHA == 候选摘要）→ `delivery.final_force`（conditions+reason）+ `export.final.forced=true` + `force_reason`。

### 3.3 语义一致：`tests/test_v0353_export_purpose_channels.py`（3 项通过）
HTTP/MCP final 同 SHA256；CLI draft/preview/final；MCP 默认 draft、xlsx final 拒绝。

### 3.4 回归
- `tests/test_delivery_quality*.py`、`test_export_review_gate.py`、`test_batch4_export_channels.py`（含 draft 路径 monkeypatch 契约 `routes_projects.export_docx` / `enforce_export_gate`）、`test_api.py`、`test_chapter_review.py`、`test_mcp.py`、`test_bid_delivery_workflow.py` 全通过。
- 全量后端 pytest：**3267 passed, 19 skipped**（948.93s，命令见 TEST_REPORT 段的 `full_pytest_v0353.log`）。

## 4. 并发 / 事务矩阵（对应任务书 4.3）

| 场景 | 机制 | 测试 |
|---|---|---|
| 两用户同时最终导出 | `uq_final_delivery_active (project_id, active_key)` | 并发测试（monkeypatch 慢发布，第二请求 409） |
| 导出期间项目内容变化 | 候选在独立 tx 渲染；门禁绑定候选 sha；若内容变了重新导出得到不同 sha → 不匹配旧报告 | 指针一致 + 替换测试 |
| 质检后文件替换 | 步骤 4.1 重算 sha + `check_is_stale` | 场景 2/3 |
| 同一候选重复发布 | `_publish_file` 同 sha 复用路径，`(project_id, version)` 唯一 | 并发测试 r3 |
| 发布进程崩溃 | 状态机 `approved` 停留 → `reconcile_final_deliveries` 超时 3600s 标 `recovery_required` + `delivery.reconcile` 审计 | reconcile 端点测试 |
| 文件已写但 DB 回滚 | 步骤 6 commit 失败 → unlink 发布文件 + `failed` | 场景 12 |
| DB 提交成功但文件发布失败 | 步骤 5 失败 → `failed`，无 published 行 | 场景 11 |

## 5. 已知缺口 / 条件

1. **无真实客户招标/投标样本**：E2E 以仓库 `tests/fixtures/tender_cabling.txt` + 离线生成 DOCX + 真实 `export_docx` 字节验证；真实客户样本到位后需复跑。
2. **PDF 成功路径**：LibreOffice 每次转换嵌入时间/ID，PDF 候选摘要不可预知，无法预登记暗标脱敏副本指纹 → 自动化验证「PDF 指纹不一致必须 409」；生产上 PDF 候选需经暗标 apply 产生脱敏 PDF 副本后再 final（当前暗标引擎解析 DOCX；PDF 暗标脱敏不在本轮范围）。
3. **强制豁免**：owner force 仍写 `delivery.final_force` / `export.final.forced` 审计并可放行；这是既有设计（任务书 6.3 要求保留并审计），非绕过。
