# 最终交付文件独立质检设计（P0-02）

## 双轨质量口径

| 轨道 | 报告 `source` | 输入 | 说明 |
| --- | --- | --- | --- |
| 项目过程质量 | `project` / NULL | 台账、章节、评分点、问题等业务数据 | 复用既有 `build_quality_report` 与历史报告 |
| 最终文件质量 | `delivery` | 真实 DOCX/PDF 字节流 | `build_delivery_report` 重新解析实际文件，不复用项目当前分数 |

`QualityReport` 通过新增可空列 `source / artifact_id / artifact_sha256 / previous_report_id` 区分谱系；历史行保持 NULL，读取端兼容。

## 文件登记与失效

- `delivery_artifacts` 保存真实文件（`filename / stored_path / sha256 / size / file_format / uploaded_by`）。
- `delivery_qa_checks` 绑定 `artifact_id`、`artifact_sha256`、状态与报告；`delivery_qa_waivers` 记录豁免人/原因/时间。
- 每次质检前重算 sha256 与登记值比对；不一致抛 409。`check_is_stale` 与 `gate_status` 在文件被替换/移动后把旧报告与旧豁免判为失效（状态 `blocked`）。

## 检查内容（规则化，无 LLM 自评分）

- 招标响应：评分项对应章节、★/▲ 实质性条款响应、遗留占位符、空白内容、商务/报价一致性（基于台账与已批报价，仅作比对基准）。
- 文件格式：DOCX 包完整性、标题层级、目录与正文一致性、页码/页眉页脚、表格/图片、空段落与空白页、PDF 文本质量。
- 一致性：企业名称/项目名称/编号/日期/人员/资质等与台账事实一致性。
- 暗标：关联暗标任务 findings；未检查按未测量处理。

每条 finding 证据字段：`rule_id / level / title / description / recommendation / evidence_quote / sha256 / page / location / tender_basis / confidence / needs_manual`。DOCX 无可信页码定位时 `page` 一律 `null`（不伪造）；PDF 使用 pdfplumber 真实页码。

## 报告与状态机

- 报告类型：`full / critical / scoring / commercial / format / anonymization`（`recommendation` 为附加视图）。
- 质检状态：`unchecked → checking → passed / needs_fix / blocked`，owner/admin 可 `waived`。
- 定级：存在 blocking → 0 分 D `blocked`；否则按 critical/major/minor 扣分得 A/B/C/D 与 `pass/warn`。

## 导出门禁（复用 `export_gate.py`）

- 新增 `enforce_delivery_qa_gate`：仅当项目登记过交付文件（`engaged=True`）时生效，未接入项目保持历史导出行为。
- 当前交付件的最新有效质检必须 `passed` 或存在有效 `waived`；`force` 需先通过 `authorize_force`（HTTP 为 owner/admin），原因 ≥4 字，并记录被越过的全部 finding 到 `delivery_qa.force` 审计。
- 豁免：`waive_delivery_qa` 仅 owner/admin，原因 ≥4 字，写 `delivery_qa_waivers` 行与 `delivery_qa.waive` 审计（含 finding 证据/页码/位置）；豁免绑定 `artifact_sha256`，文件变更后失效。
- 普通成员无 owner/admin 权限，无法用 force 或 waive 绕过阻断 finding。

## API（`/projects` 命名空间）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/projects/{ref}/delivery-quality/checks` | multipart 上传 DOCX/PDF（≤50MB）或 JSON `{artifact_id|delivery_id|source_file_id|from_export, report_type, async}` |
| GET | `/projects/{ref}/delivery-quality/checks` | 历史列表 |
| GET | `/projects/{ref}/delivery-quality/checks/{id}` | 检查详情（含 findings） |
| GET | `/projects/{ref}/delivery-quality/checks/{id}/report?type=` | 报告视图 |
| POST | `/projects/{ref}/delivery-quality/checks/{id}/waive` | owner/admin 豁免 `{reason}` |
| GET | `/projects/{ref}/delivery-quality/status` | 当前门禁状态 |

异步：Job kind `delivery_qa`（`bidcraft/workers/delivery_quality.py`，已注册）。

## 数据库

- 新表 `delivery_artifacts`、`delivery_qa_checks`、`delivery_qa_waivers`；`quality_reports` 新增 4 列；迁移 `0026_delivery_quality`。

## 测试

`tests/test_delivery_quality.py`、`tests/test_delivery_quality_api.py`、`tests/test_delivery_quality_gate.py` 使用 python-docx 生成的真实 DOCX 样本，覆盖真实文件读取、证据字段、文件替换失效、门禁拦截、owner 强制导出与豁免审计、跨项目隔离、异步任务。

## 限制与风险

- PDF 规则集少于 DOCX（依赖文本抽取质量）。
- 一致性检查基于项目台账，不替代人工对投标文件的最终法律/商务复核。
- 文件大小/页数上限沿用 50MB；超大文件性能见 PERFORMANCE_REPORT。
