# 图片 OCR 脱敏闭环修复报告（P0-01）

## 修复前问题

- `_scan_images` 只登记 finding，图片字节从未修改；`Finding.effective_action()` 对图片文本 finding 与普通文本同口径，人工 `confirmed` 即被视为已处置。
- 扫描与 `apply_sanitization` 重建扫描时 OCR 回调不一致（apply 未传 `ocr`），复扫可能“看不到”图片文字。
- 通过判定 `passed = not high_pending and pending == 0` 未纳入 unchecked 图片与待替换图片。

## 修复内容（`bidcraft/documents/anonymize.py`、`anonymize_report.py`、`bidcraft/anonymization.py`）

1. **图片级记录**：`ScanResult.images` / `image_stats()` 输出每张图片的 `part/media/sha256/rel_id/size/width/height/ocr_status/ocr_text/has_findings/replacement_*`；`counts` 新增 `images_total/checked/unchecked/ocr_failed/replaced/pending_replace`。
2. **图片内文字强制人工替换**：OCR 命中的身份信息 finding 标记 `requires_image_replacement=True`、风险提升为 high；无 `replacement_sha256` 时 `effective_action()` 恒为 `keep_flag`，即使 verdict=confirmed 也不会被当作已脱敏。
3. **OCR 语义修正**：OCR 未启用/失败 → `unchecked`（不计通过）；OCR 成功但无文字 → `no_text`（已检查且通过）。扫描/复扫使用同一个 `_ocr_runner()` 构造的回调与同一探测结果。
4. **图片替换 API**：`POST /projects/{ref}/anonymization/{job_id}/images/replace`（multipart + finding_id/part）。校验扩展名白名单（PNG/JPG/GIF/BMP/WEBP）、≤5MB、PIL 真实解码、拒绝 `MZ/ELF/#!` 与 `<script` 伪装；保存到任务目录并登记 `replacement_sha256/format/width/height/replaced_by/replaced_at`。
5. **写入与校验**：`sanitize_docx(..., image_replacements=...)` 在 ZIP 写入时替换 `word/media/*`，替换前校验字节哈希与记录一致；替换后 `_verify_image_relations()` 校验媒体部件存在、内容哈希一致、关系文件仍引用该部件；原文件 SHA256 不变；临时文件 + `os.replace` 原子落盘，失败清理。
6. **复扫一致性**：`rescan_docx()` 接收同一 OCR 与 `image_replacements` / `image_replacement_bytes`；被替换图片按替换后内容复核（可 OCR），不再按原图 logo 线索报错。
7. **通过判定**：`build_scan_report` / `build_apply_report` / `apply_sanitization` 统一要求：无未确认高风险、无待替换图片、无 unchecked/failed OCR、无 residual、DOCX 校验通过、`sanitized_sha256` 非空。

## 测试证据

- `tests/test_anonymize_images.py`（8 个用例）：Logo 文件名识别、OCR 命中企业名/手机号、OCR 不可用/失败、人工替换后 DOCX 可打开且内容一致、哈希不一致拒绝、复扫 OCR 失败不再通过、替换图片复扫跳过、重复/多图片。
- `tests/test_anonymization_security.py`：新增替换接口安全用例（伪装可执行文件、扩展名、非图片、超限、跨项目、不存在 part、viewer 不可写）。
- `tests/test_document_anonymize.py`、`tests/test_anonymization_api.py` 既有用例全部保持通过。

## 限制

- 本机无 tesseract，实际 OCR 调用未在 CI 机器执行；OCR 文本通过回调注入方式测试，替换图片的 OCR 复核同样依赖部署环境 OCR。
- 无坐标 OCR 时不自动遮盖图片文字，只能人工替换（符合任务书要求）。
