# 风险登记（v0.35.5）

| 编号 | 级别 | 风险 | 当前状态 |
|---|---|---|---|
| R1 | P1/生产阻断 | 租户级外部模型数据外发授权表未落地；仅默认拒绝+白名单缓解 | 未完成，见 LLM_TENANT_DATA_PRIVACY.md |
| R2 | P1 | 真实授权脱敏招标语料缺失，仅 SYNTHETIC_ONLY 3 例 | 未完成，见 LLM_TENDER_EVALUATION_REPORT.md |
| R3 | P2 | `delivery_quality._PdfDocument` 使用 pdfplumber 同步进程内解析 | 本轮未实施子进程隔离，风险等级 P2，见 REVIEW_REPORT.md |
| R4 | P1 | Pillow 13.0.0 / CVE-2026-137940 继续由 pip-audit 报告；未加 ignore/allowlist | 既有风险，不属本次代码缺陷 |
