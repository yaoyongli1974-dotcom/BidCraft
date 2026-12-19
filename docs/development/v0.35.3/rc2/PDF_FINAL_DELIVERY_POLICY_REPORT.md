# PDF 最终交付能力边界报告（PDF_FINAL_DELIVERY_POLICY_REPORT）

提交：`f10a854`

## 1. 问题

v0.35.2 的 `FINAL_FORMATS = ("docx", "pdf")` 允许 `purpose=final` 产出 PDF，但：

* 暗标脱敏引擎仅处理 DOCX（OOXML 文本/图片/元数据），PDF 没有原生脱敏；
* PDF 由 LibreOffice 转换生成，实测两次转换同一 DOCX 的 PDF 字节不同（含时间戳/ID），
  无法满足 `candidate.pdf.sha256 == anonymization.sanitized_sha256`；
* 因此 PDF final 不能宣称完成了暗标证据绑定。

## 2. 本轮策略（安全优先）

| 入口 | 行为 |
|---|---|
| HTTP | `POST /projects/{ref}/export` `{format:"pdf", purpose:"final"}` → **400** `detail = PDF_FINAL_MESSAGE`（稳定文案）；`format:"pdf", purpose:"draft"/"preview"` 仍正常 |
| CLI | `bidcraft export --format pdf --purpose final` → exit 1 并打印同一文案；`--format pdf`（draft/preview）仍正常 |
| MCP | MCP 原本不支持 PDF 格式（`_resolve_format` 拒绝并提示用 API/Web），描述更新为「暂不支持 PDF 导出（含 draft/preview）」 |
| 服务层 | `deliver_final(fmt="pdf")` 直接抛 `FinalDeliveryError(400, PDF_FINAL_MESSAGE)` —— 不能通过直接调用服务绕过（策略在服务层） |

代码：
* `bidcraft/final_delivery.py`：`FINAL_FORMATS = ("docx",)`；`UNSUPPORTED_FINAL_FORMATS = ("pdf",)`；`PDF_FINAL_MESSAGE`；`deliver_final` 与 `_render_candidate` 均拒绝 pdf。
* `bidcraft/api/routes/projects.py`：final 分支直接走 `_export_final` → `deliver_final`（异常映射到 HTTP）。
* `bidcraft/cli.py` / `bidcraft/mcp.py`：同服务；MCP 描述与错误文案更新。
* `web/src/pages/tabs/ExportTab.tsx`：PDF 卡片说明改为「仅草稿/预览导出」；用途选择标签「最终交付（仅 Word · …）」；PDF 提示补充「PDF 目前仅支持草稿/预览导出，暂不支持作为正式最终交付件」。

未删除任何暗标检查或 SHA256 绑定逻辑。

## 3. 测试（`tests/test_final_delivery_format_policy.py`，7 passed）

| 用例 | 断言 |
|---|---|
| `test_format_policy_constants` | `FINAL_FORMATS==("docx",)`、pdf ∈ UNSUPPORTED、文案稳定 |
| `test_docx_final_enters_unified_service` | DOCX final 成功且 published row sha == draft digest |
| `test_pdf_draft_and_preview_still_work` | PDF draft/preview 可用（无 LibreOffice 时 500 转换错误也允许），且不产生正式交付件 |
| `test_pdf_final_rejected_http_with_stable_message` | HTTP pdf final（含 force=True）均 400 + 精确文案；无 published |
| `test_pdf_final_rejected_cli` | CLI pdf final exit 1 + 文案；CLI pdf draft 不被该策略拦截 |
| `test_pdf_final_rejected_mcp` | MCP pdf final isError=True；无 published |
| `test_direct_service_call_cannot_bypass_pdf_policy` | `deliver_final(fmt="pdf")` 400，不建任何 FinalDelivery 行 |

## 4. 未来 PDF 正式交付准入条件（未实现，仅登记）

1. PDF 文本层提取与解析（已有 `pypdf`/`pdfplumber` 可用于质检，但脱敏需往返写 PDF）。
2. 扫描图片 OCR（`bidcraft/parsing/ocr.py::ocr_pdf` 已具备 PDF 逐页 OCR 能力，但仅文本，无坐标）。
3. 页面图像敏感信息检测与坐标级遮盖。
4. 文本 + 图像双重脱敏与二次残留扫描。
5. PDF 元数据（Info/XMP/附件/批注）检查与清洗。
6. 原始 PDF 与脱敏 PDF 的 SHA256 绑定（`anonymization.sanitized_sha256 == candidate.pdf.sha256`）——需要移除或控制 LibreOffice 的非确定性（例：在脱敏后用同一份已脱敏 PDF 作为候选，而不是重新转换）。
7. 字体、页数、文本层、图片完整性校验与最终交付独立质检（`_PdfDocument` 质检已具备文本层/空页/占位符/一致性规则）。
8. 通过后修改 `FINAL_FORMATS` 并新增 PDF final 成功路径测试（含 SHA 绑定 + 并发 + 恢复）。
