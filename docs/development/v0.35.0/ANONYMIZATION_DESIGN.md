# 暗标智能处理引擎设计（P0-01）

## 目标与边界

- 输入：项目内最终 DOCX 文件（上传 multipart ≤50MB，或引用 `source_file_id` / `delivery_id`）。
- 输出：原文件只读保留；脱敏副本写入 `projects/<project_id>/anonymized/<job_id>/`，通过临时文件 + `os.replace` 原子落盘，失败清理半成品。
- 不处理文件格式转换与版式重排；不修改原文件 SHA256；不自动删除招标要求保留的资格/人员/证书/业绩信息（规则支持保留列表）。

## 扫描覆盖矩阵

| 部位 | 实现位置 | 说明 |
| --- | --- | --- |
| 正文段落 / 表格 / 嵌套表格 | `bidcraft/documents/anonymize.py` | 遍历 `w:p` 与 `w:tbl`（含嵌套） |
| 页眉页脚 / 封面 / 文本框 | `anonymize.py` | `w:headerReference`/`w:footerReference`、`w:txbxContent` |
| 超链接显示文本 | `anonymize.py` | 仅检查显示文本，不改关系目标以外的内容 |
| 图片 | `anonymize.py` | 支持 Logo 线索（文件名/属性/alt/匹配图片资产）；OCR 未内置时登记 `unchecked`，**未检查不等于通过** |
| 核心属性 | `anonymize.py` | `docProps/core.xml`（title/creator/subject/description/keywords 等） |
| 自定义属性 | `anonymize.py` | `docProps/custom.xml` |
| 应用属性 / people.xml | `anonymize.py` | `docProps/app.xml`、`docProps/people.xml` |
| 批注 | `anonymize.py` | `word/comments.xml` |
| 修订记录 | `anonymize.py` | `w:ins` / `w:del` 作者与文本 |
| 隐藏文本 | `anonymize.py` | `w:vanish` |

## 识别与规则

- 规则定义在 `bidcraft/documents/anonymize_rules.py`（占位符、风险等级、规则版本号 `RULES_VERSION`、企业/项目自定义敏感词归一化）。
- 识别项：企业名称/简称、法定代表人、项目负责人、联系人、手机号、邮箱、地址、网站、统一社会信用代码（18 位规则）、Logo 及其他项目规定标识。
- 三种处理动作：`replace`（替换为占位文本，如 `[投标人名称]`）、`delete`（删除身份标识）、`keep_flag`（保留但标记人工复核）。
- 高风险项（企业名/法代/项目负责人/手机/邮箱/地址/信用代码/Logo）必须由人工逐条 `verdict="confirmed"` 或 `kept` 才能进入正式改写；存在未确认高风险时任务 `passed=False`，报告显式标注未通过。

## 工作流

原始文件 → 扫描（`anonymization.scan`）→ 敏感定位 → 人工确认（`anonymization.confirm`）→ 生成副本（`anonymization.apply`）→ 二次残留扫描 → `documents.validator.validate_docx_package` 格式校验 → 报告。

- 并发：同项目存在 `queued/scanning/scanned/confirming` 任务时再次扫描返回 409。
- 异步：Job kind `anonymize`（`bidcraft/workers/anonymize.py`，已注册 `jobqueue` 与 `_rebuild_args`）。
- 审计：`anonymization.scan / scan_ref / confirm / apply / cancel`；报告保存源/脱敏 SHA256、规则版本、发现/自动/人工/未处理数量、操作者与时间。

## API（均在既有 `/projects` 命名空间）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/projects/{ref}/anonymization/scan` | multipart 上传 .docx 同步扫描（201） |
| POST | `/projects/{ref}/anonymization/scan-ref` | JSON `{source_file_id | delivery_id}` |
| GET | `/projects/{ref}/anonymization` | 任务列表 |
| GET | `/projects/{ref}/anonymization/{job_id}` | 任务详情（含 findings） |
| POST | `/projects/{ref}/anonymization/{job_id}/confirm` | `{verdicts:[{id, verdict, action?, note?}]}` |
| POST | `/projects/{ref}/anonymization/{job_id}/apply` | 生成脱敏副本 + 二次扫描 + 校验 |
| GET | `/projects/{ref}/anonymization/{job_id}/report` | JSON 报告，`?format=markdown` 导出 |
| DELETE | `/projects/{ref}/anonymization/{job_id}` | 取消未完成任务 |

权限：`_project`（非成员 404）+ `_require_write`（viewer 403）。

## 数据库

- `anonymization_jobs`（项目、来源、源/脱敏 SHA256、状态、findings/counts/unchecked/residual/validation/report JSON、passed、created_by/applied_by/applied_at 等）。
- `anonymization_findings`（job_id、project_id、finding_id、category、risk、action、matched_text、placeholder、location、occurrences、verdict、note、confirmed_by/at）；唯一约束 `(job_id, finding_id)`。
- 迁移 `0025_anonymization`（`down_revision="0024_personnel_cert_fields"`）。

## 测试与证据

- `tests/test_document_anonymize.py`、`tests/test_anonymization_api.py`、`tests/test_anonymization_security.py` 全部通过（合计见 TEST_REPORT）。
- 覆盖：表格企业名、页眉页脚、Logo 线索与 OCR 不可用登记、隐藏文本、批注、修订、文档属性、XML 元数据、脱敏残留复扫、原文件 SHA256 不变、越权访问、并发扫描冲突、失败清理。

## 限制与风险

- 未内置 OCR 引擎：图片内文字默认 `unchecked`，需人工复核；OCR 失败不会当作通过。
- 仅支持 DOCX；PDF 需先转为 DOCX 再进入本流程。
- 歧义项不自动推断，进入人工确认。
