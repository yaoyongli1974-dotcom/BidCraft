# API 变更清单（v0.35.0，全部向后兼容/新增）

所有新接口均位于既有根命名空间 `/projects`、`/enterprise`、`/admin` 下，未新增代理命名空间。

## 暗标处理（P0-01）

- `POST /projects/{ref}/anonymization/scan`（multipart .docx ≤50MB）
- `POST /projects/{ref}/anonymization/scan-ref`（`AnonymizationScanRequest`: source_file_id | delivery_id）
- `GET /projects/{ref}/anonymization`、`GET /projects/{ref}/anonymization/{job_id}`
- `POST /projects/{ref}/anonymization/{job_id}/confirm`（`AnonymizationConfirmRequest`）
- `POST /projects/{ref}/anonymization/{job_id}/apply`（`AnonymizationApplyRequest`）
- `GET /projects/{ref}/anonymization/{job_id}/report`（`?format=markdown`）
- `DELETE /projects/{ref}/anonymization/{job_id}`

## 最终交付文件质检（P0-02）

- `POST /projects/{ref}/delivery-quality/checks`（multipart DOCX/PDF 或 JSON `{artifact_id|delivery_id|source_file_id|from_export, report_type, async}`）
- `GET /projects/{ref}/delivery-quality/checks`、`GET .../checks/{check_id}`
- `GET .../checks/{check_id}/report?type=full|critical|scoring|commercial|format|anonymization|recommendation`
- `POST .../checks/{check_id}/waive`（owner/admin）
- `GET /projects/{ref}/delivery-quality/status`
- 导出 `POST /projects/{ref}/export` 在不改变请求/响应结构的前提下接入交付质检门禁。

## 质量版本差异与整改闭环（P0-03）

- `GET /projects/{ref}/evaluation/reports/diff?from=&to=`
- `GET /projects/{ref}/evaluation/findings/{finding_id}`
- `POST /projects/{ref}/evaluation/findings/{finding_id}/assignment`（`QualityFindingAssign`）
- `POST /projects/{ref}/evaluation/findings/{finding_id}/evidence`（multipart）
- `GET /projects/{ref}/evaluation/findings/{finding_id}/evidence/{stored_name}`
- 既有 `report_payload` / `finding_payload` 追加可空字段：`previous_report_id/source/artifact_id/artifact_sha256`、`assignee_*/due_at/evidence_files/history/reopened_*/overdue`。

## 多模式编制（P1-01）

- `GET /projects/{ref}/authoring/modes`
- `POST /projects/{ref}/outline` 扩展可选字段：`mode` 增加 `quick|scoring-driven|custom|history`；`custom_chapters`、`instructions`。

## 企业模板中心（P1-02）

- `POST/GET /enterprise/{enterprise_id}/templates`
- `GET /projects/templates/personal`、`GET/POST /projects/templates/center`
- `GET/PATCH/DELETE /projects/templates/center/{template_id}`
- `POST/GET /projects/templates/center/{template_id}/versions`
- `GET /projects/templates/center/{template_id}/compare?from=&to=`
- `POST /projects/templates/center/{template_id}/instantiate`
- `GET /projects/{ref}/template-matches`

## 企业知识资产复用（P1-03）

- `GET/POST /enterprise/{id}/assets/{doc_id}/lifecycle`、`POST .../metadata`
- `GET/POST /enterprise/{id}/assets/recommendations`
- `GET /projects/{ref}/enterprise/recommendations?target=&q=`
- `GET/POST /admin/kbs/{kb_id}/assets/{doc_id}/lifecycle`、`POST .../metadata`

## 里程碑与任务（P1-04）

- `GET /projects/{ref}/milestones`、`POST /projects/{ref}/milestones/seed`
- `POST/PUT/DELETE /projects/{ref}/milestones[/{id}]`
- `POST /projects/{ref}/milestones/{id}/advance|rollback`
- `GET/POST /projects/{ref}/tasks`、`PUT/DELETE /projects/{ref}/tasks/{id}`
- `POST /projects/{ref}/tasks/{id}/rectify`
- `POST/GET/DELETE /projects/{ref}/tasks/{id}/attachments[/{stored_name}]`

## 经营数据分析（P1-05）

- `GET /enterprise/metrics?enterprise_id=`、`GET /enterprise/{enterprise_id}/metrics`
- `GET/PUT/DELETE /projects/{ref}/outcome`

## 异步任务

- 新增 Job kind：`anonymize`、`delivery_qa`（已注册 worker 与 `jobqueue` 参数重建）。

## 错误码约定

- 404：不存在或跨项目/越权不可见；403：可见但无写权限或非 owner 执行豁免/强制；400：参数/规则校验失败；409：状态冲突（并发扫描、文件指纹不一致、门禁未通过、乐观锁过期）；413：文件超限；422：请求体校验失败。
