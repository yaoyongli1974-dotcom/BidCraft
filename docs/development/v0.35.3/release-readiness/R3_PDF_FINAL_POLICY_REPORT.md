# R3 PDF 最终交付策略报告（PDF FINAL POLICY REPORT）

日期：2026-12-22
范围：v0.35.3 发布准备度验收项 R3（PDF 是否可作为正式最终交付件）
基线：main @ `6ff65a03da130b55e83fef38de65611ffd62940a`
结论状态：**ACCEPTED_LIMITATION**（已知且接受的当前限制；**不是** PDF 最终交付已实现）

## 1. 服务端策略（实测代码）

`bidcraft/final_delivery.py`：

- `FINAL_FORMATS = ("docx",)`（`:77`）
- `UNSUPPORTED_FINAL_FORMATS = ("pdf",)`（`:79`）
- `PDF_FINAL_MESSAGE`（`:80`）稳定文案：PDF 暂不支持作为正式最终交付件；暗标脱敏与最终交付复核基于 DOCX，PDF 转换结果不确定，无法完成脱敏副本 SHA256 证据绑定；请使用 `format=docx` 完成最终交付，PDF 仅用于 draft/preview 导出。
- 校验逻辑（`:510-512`）：`fmt in UNSUPPORTED_FINAL_FORMATS` → `raise FinalDeliveryError(400, PDF_FINAL_MESSAGE)`，即稳定 400。
- 源码注释指向未来准入要求：`docs/development/v0.35.3/rc2/PDF_FINAL_DELIVERY_POLICY_REPORT.md`。

含义：**PDF 不能作为最终交付格式**；这是明确、稳定的策略限制，不是偶发错误。

## 2. 通道一致性

- HTTP / CLI / MCP / service 共用同一 `deliver_final` 与策略：各入口对 `purpose=final` + PDF 统一返回同一 400 文案，不存在某通道绕过。
- PDF 的 **draft/preview** 导出仍受支持（策略仅禁止 final）。

## 3. 前端呈现

`web/src/pages/tabs/ExportTab.tsx`：

- docx 为推荐格式（格式列表首位，`extension: '.docx'`）。
- PDF 说明：`仅草稿/预览 · 需要 LibreOffice`；描述中注明“仅草稿/预览导出”。
- 最终用途选择器：`最终交付（仅 Word · 需交付质检与暗标副本绑定）`（`:309`）。
- 前端文案与服务端策略一致。

## 4. 测试证据（均通过）

- `tests/test_final_delivery_format_policy.py`：**7 passed**
- `tests/test_v0353_export_purpose_channels.py`：**3 passed**
- `tests/test_final_delivery_authorization.py`：**6 passed**

覆盖：PDF final 稳定 400、各通道一致性、draft/preview 可用、授权边界。

## 5. 性质说明

- 本项是**已知限制被确认并固化**，而非新功能实现：未实现 PDF 最终交付，也未宣称未来会实现。
- 限制原因：暗标脱敏与 SHA256 证据绑定基于 DOCX，PDF 转换不确定性使证据链无法保证。

## 6. 残余风险、责任与处置

- **残余风险**：用户可能期望 PDF 作为最终交付；若业务确需 PDF final，需要完整设计脱敏副本 SHA 绑定与复核流程（见上述未来准入报告），当前不具备。
- **责任角色**：产品负责人（对外说明该限制）+ 交付链路负责人（维持各通道策略一致）。
- **负责人需决策**：是否正式接受“最终交付仅 DOCX、PDF 仅草稿/预览”作为 v0.35.3 的发布限制。
- **发布影响**：作为 ACCEPTED_LIMITATION 记录；若负责人不接受，则需重新评估（非代码缺陷，属策略取舍）。
