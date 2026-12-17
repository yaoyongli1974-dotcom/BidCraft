# 最终交付门禁与草稿导出语义分离报告（P0-03）

## 修复前问题

- 交付质检门禁在项目未登记 artifact 时返回 `not_required`，与历史草稿导出共用同一入口，无法区分“草稿/预览/最终交付”。
- `purpose` 不存在，前端无法声明“最终交付”；里程碑 blind_check 只检查最近任务。
- 项目状态（ExportGate/DeliveryQA/Anonymization/BidMilestone）可能各自为政。

## 修复内容

1. **导出用途 `purpose`**（`api/schemas.ExportRequest`）：`draft`（默认，兼容历史请求）/ `preview` / `final`。
2. **门禁分层**（`export_gate.enforce_export_gate(purpose=...)`）
   - `draft/preview`：保持既有章节门禁 + 风险/provenance 门禁 + 已接入交付质检时的 P0-02 门禁（不降低历史安全水位）。
   - `final`：额外执行 `_delivery_final_gate()`：
     * 必须登记当前交付 artifact（未接入 → 阻断）；
     * 交付质检状态必须 passed / 有效 waived（文件变化即失效）；
     * `blind_check` 条件必须对应当前 artifact（sanitized_sha256 精确匹配、报告绑定 artifact_id/sha256）；
     * 若项目已初始化里程碑，`delivery` 必须为 done；否则阻断；
     * force 需 owner/admin + 原因 ≥4 字，写独立审计 `delivery.final_force`（含条件、qa_state、artifact_sha256、被越过 finding）。
3. **同一套真实数据**：final 门禁直接调用 `evaluation.delivery_quality.gate_status` 与 `collaboration.workflow._condition_blind_check/_condition_delivery_qa`，读同一库表；不复制规则。
4. **审计**：`export.run` 记录 `purpose`；`delivery.final_force` 与 `delivery_qa.force/waive` 分离，避免混淆“草稿强制”和“最终交付强制”。
5. **前端**：ExportTab 增加“导出用途”选择（默认草稿，保持历史行为；选择最终交付才发送 `purpose=final`），强制导出弹窗沿用。

## 验证

- `tests/test_delivery_quality_gate.py` 新增 2 用例（全部通过）：
  - 未登记交付件：默认导出 200；`purpose=final` 409；editor force 403；owner 原因过短 400；owner 强制成功并写 `delivery.final_force`；默认导出审计标注 `purpose=draft`。
  - 具备匹配暗标副本 + passed 交付质检 + delivery 里程碑时 final 导出 200；文件改一字节后 final 立即 409、status=blocked/stale；草稿导出在读侧同样被 P0-02 门禁拦截（项目已接入交付质检）。
- 既有 `test_export_review_gate`、`test_batch4_export_channels/engine/golden`、`test_commercial_export/gate`、`test_mcp` 全部通过；历史请求（无 purpose）行为兼容。

## 限制

- `preview` 当前与 draft 同语义（保留扩展位）；未新增独立“预览水印”。
- 若项目从未登记交付件，final 导出只能由 owner 强制（审计留痕），这是有意的 fail-closed 设计。
