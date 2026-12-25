# R2 OCR 图像审阅验收报告（OCR IMAGE REVIEW REPORT）

日期：2026-12-22
范围：v0.35.3 发布准备度验收项 R2（OCR 环境、真实感图像识别、DOCX 图像脱敏审阅门禁）
基线：main @ `6ff65a03da130b55e83fef38de65611ffd62940a`
结论状态：**CONDITIONAL**

> 本报告区分“环境/受控合成证据”与“真实客户图像证据”。未测量项（CER/WER、真实语料召回）不写成通过。

## 1. OCR 环境核查（实测）

- 命令：`uv run python scripts/v0353_ocr_environment_check.py --json`
- 结果：`summary = PASS`，**5 pass / 0 blocked / 0 fail**。
- 机器实际环境：
  - `tesseract` 5.5.0，位于 `/usr/bin/tesseract`
  - `pdftoppm`，位于 `/usr/bin/pdftoppm`
  - 语言包：`chi_sim`、`eng`、`osd`
- 探针：`probe_image_ocr` 可用（覆盖 chi_sim + eng）；`probe_ocr` 可用。
- 结论：OCR 执行环境与中文/英文识别在实际机器上可用。

## 2. OCR 真实感准确率（受控合成图像）

- 命令：`uv run python scripts/v0353_ocr_real_accuracy.py --json`（2026-12-22）
- 结果：`PASS`。
- 样本规模：**6 张受控合成图像**，共 **6 个预期敏感字段**，识别 **5** 个，整体召回 **0.833**，耗时 **3.258s**。
- 分样本：

| 敏感字段样例 | 召回 |
| --- | --- |
| company_name（公司名） | 1.0 |
| phone（电话） | 1.0 |
| address（地址） | 1.0 |
| duplicate（重复出现） | 1.0 |
| logo（Logo 文字） | 1.0 |
| person_name（中文姓名） | **0.0**：预期 `林若川`，OCR 识别为 `林若咱`（一字之差，已知 OCR 局限） |

结论：受控合成集总体召回 0.833 达到脚本阈值（recall ≥ 0.8 且 DOCX 流程 ok），但中文人名识别存在已知缺陷，不能据此推断真实场景召回。

## 3. DOCX 图像脱敏流程（实测）

- 结果：应用/通过（applied/passed）。
- 命中：`company` + `phone` 敏感信息命中。
- 图像替换：**1 张**图像被替换。
- 脱敏后 SHA256：`0ca2d1e0d5b90d3d77229b7d8dda2ff1e4ae2601cdf6a3357b4dca34b025e7f2`
- 残留敏感信息：`[]`（空）。
- 源文件 SHA：未改变（source sha unchanged）。
- 含义：命中替换后脱敏副本 SHA 稳定，源文件保持原样，符合“脱敏副本绑定”证据链要求。

## 4. 测试证据

- `tests/test_ocr_real_environment.py`：**2 passed**。
- 更广的目标测试运行：**64 passed / 1 skipped**，另一轮 **66 passed**。
- 相关测试文件（节选）：
  - `tests/test_ocr.py`、`tests/test_certificate_ocr.py`、`tests/test_ocr_real_environment.py`
  - `tests/test_anonymize_images.py`、`tests/test_images.py`、`tests/test_image_policy.py`
  - `tests/test_v0332_image_svg_placeholder.py`、`tests/test_v0353_image_review_gate.py`
  - `tests/test_anonymization_api.py`、`tests/test_anonymization_async.py`、`tests/test_anonymization_security.py`、`tests/test_document_anonymize.py`、`tests/test_similarity_image.py`

## 5. 安全代码路径（与图像审阅门禁相关）

以下为代码/测试覆盖的安全语义，均需保持：

- **OCR 无命中 ≠ 图像安全**（no hit 不能被当作通过）。
- OCR **失败/超时**必须标记为 `unchecked` 或按异常处理，不得静默放行。
- **未审阅图像必须人工复核**（manual review required）。
- 审阅状态区分 `reviewed_clean` 与 `flagged`。
- 图像替换与 SHA 的关系：替换后副本 SHA 变化且需绑定；源文件 SHA 不变。
- 审计：图像审阅记录在 `audit.anonymization.image_review`。
- 门禁测试：`blind_check` / final delivery gate 相关测试（如 `tests/test_v0353_image_review_gate.py`、`tests/test_delivery_quality_gate.py`、`tests/test_export_review_gate.py`）覆盖最终交付前审阅门禁。

## 6. 差距与残余风险

- **无真实客户图像语料**：现有证据来自 6 张受控合成图像，不外推到真实扫描件/照片/复杂版式。
- **无 CER/WER 测量**：未做字符/词错误率量化，仅按敏感字段召回评估。
- **样本有限**：仅 6 张、6 字段；中文人名已出现识别错误（`林若川`→`林若咱`）。
- **残余风险**：真实图像中姓名/小字号/低质量扫描的漏检可能导致暗标脱敏不彻底；依赖人工审阅降低但不能消除风险。

## 7. 处置与责任

- **处置**：R2 = `CONDITIONAL`。环境验证与受控合成证据通过；真实图像效果与 CER/WER 未覆盖。
- **责任角色**：安全/脱敏负责人（OCR 与审阅门禁）+ QA（图像样本与测试）。
- **负责人需决策**：是否接受“受控合成 + 人工审阅门禁”作为 v0.35.3 的临时条件，并安排真实图像语料复核。
- **发布影响**：作为条件项纳入整体结论；不得把 CONDITIONAL 写成 PASS，也不得宣称真实图像 OCR 已达标。
