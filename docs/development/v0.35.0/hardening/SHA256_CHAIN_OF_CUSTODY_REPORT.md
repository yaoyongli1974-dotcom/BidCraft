# 暗标结果与最终交付 SHA256 证据链报告（P0-02）

## 修复前问题

- `_anonymization_findings()` 优先 `job.source_sha256 == artifact_sha256`，找不到回退 `jobs[0]`：原始文件与交付文件相同也会被当作“已脱敏”，或旧任务冒充当前文件。
- 里程碑 `_condition_blind_check` 只看最近任务 `passed`，不校验交付 artifact、质检报告或文件是否变化。
- 交付质检 `report_type=anonymization` 在无任务/未匹配时可能因为 finding 为空而“通过”。

## 修复内容

1. **精确匹配（`evaluation/delivery_quality.match_anonymization_job`）**
   - 仅 `artifact_sha256 == job.sanitized_sha256` 且 `status == applied` 才允许关联；`source_sha256` 只作来源证明，绝不作为脱敏证据。
   - 取消/失败/未完成任务不参与匹配；找不到时返回候选排查原因，**取消 `jobs[0]` 兜底**，不跨项目、不跨版本替代。
   - 多个任务产生同一副本时优先 `passed=True` 且最新。
2. **证据链 stats**：`anonymization_job_id/status/passed/rules_version/source_sha256/sanitized_sha256/artifact_sha256/sha256_match/applied_by/applied_at/created_by` 全部进入报告 summary，可追溯到原始文件 → 脱敏副本 → 交付 artifact。
3. **未匹配即阻断**：`report_type=anonymization` 与 full 报告中无匹配任务时产出 `DQ-ANONYMIZATION-UNCHECKED`（critical，needs_manual），`measured=False`；pending/unchecked/failed/图片待替换/residual 均产出阻断/需整改 finding。
4. **里程碑前置（`collaboration/workflow._condition_blind_check`）**
   - 最近 `applied` 任务必须 `passed`、有 `sanitized_sha256`、副本文件仍在且哈希一致；
   - 已登记交付件时 `artifact.sha256 == sanitized_sha256` 且文件未被修改；
   - 当前交付质检必须对应同一 `artifact_id`，报告 `artifact_sha256 == 实际文件哈希`，`check_is_stale` 必须为 False；
   - 任何不一致阻止 `delivery` 里程碑推进；未登记 artifact 的历史项目要求脱敏副本文件真实存在且哈希一致。
5. **门禁语义**（详见 DELIVERY_GATE_REPORT）：`purpose=final` 额外要求暗标副本绑定 + 交付质检 passed/waived + 交付里程碑完成；不匹配即 409。

## 测试证据

- `tests/test_delivery_quality.py` 新增：sanitized-only 匹配（source 相同不算脱敏）、取消/未完成不匹配、跨项目不匹配、单字节变更立即 stale/409、PDF 无文本层不判合规。
- `tests/test_bid_delivery_workflow.py`：`_seed_anonymization/_seed_delivery_qa` 升级为携带 `sanitized_sha256` 与 `source='delivery'` 报告；7 个里程碑/交付用例全部通过。
- `tests/test_delivery_quality_gate.py`：final 门禁在缺证据时 409、豁免/强制的审计与文件变更失效。

## 残余风险

- `DeliveryArtifact` 由上传/导出登记；若项目从不登记交付件，final 导出会被拦截（预期行为，草稿导出仍可用）。
- 历史数据（修复前 applied 任务）若没有 `sanitized_sha256`，无法通过 final 门禁，需要重新生成脱敏副本；未做数据回填（不回填伪造哈希）。
