# 端到端回归报告（v0.35.0 RC1）

## 自动化链路

- `tests/test_v035_e2e_acceptance.py::test_v035_business_chain_with_real_docx`：招标文件 → 解析 → 评分驱动大纲 → 离线生成正文 → 导出真实 DOCX → 独立交付质检 → 整改闭环 → 暗标扫描/确认/脱敏 → 二次质检 → 门禁豁免/最终导出 → 两版报告差异 → 审计。本轮在该断言链上保持通过。
- 本轮新增/扩展的端到端证据（真实文件 + 真实 SQLite/PG）：
  1. 原始文件 → 暗标扫描（含图片记录）→ 人工替换图片 → 脱敏副本 → 复扫（同一 OCR 能力）。
  2. 交付文件 = 脱敏副本（sanitized_sha256）→ 交付质检 passed → `purpose=final` 导出 200。
  3. 交付文件 ≠ 脱敏副本/未脱敏（source_sha256 相同）→ final 409（DQ-ANONYMIZATION-UNCHECKED）。
  4. 文件改 1 字节 → `gate_status` blocked/stale，旧报告失效，再次质检 409。
  5. 旧项目/旧版本/取消任务 → 不能替代当前文件检查（`match_anonymization_job` 用例）。
  6. 替换图片后原图片 SHA256 记录不变、替换图片 SHA256 与登记一致、DOCX 可重新打开。
  7. 异步扫描/脱敏（202 + Job）→ worker 完成 → 页面轮询恢复。

## 执行结果

- 新增业务链相关后端用例：`test_anonymize_images`(8)、`test_anonymization_async`(6)、`test_delivery_quality`(9)、`test_delivery_quality_gate`(5)、`test_bid_delivery_workflow`(7)、`test_enterprise_template_center`(23)、`test_alembic`(17)、`tests/postgres/test_v0350_fk_integrity`(3) 全部通过。
- 全量后端与 PG、前端见 TEST_REPORT / 最终验收报告。

## 真实样本缺口（如实记录）

- 未取得客户真实脱敏招标/投标文件；端到端使用仓库脱敏招标夹具 + python-docx 生成的真实 DOCX。**真实客户样本验收仍为条件项**。
- 图片 OCR 的真实 tesseract 执行未在本机运行（无 tesseract）；OCR 通过回调注入测试，部署环境需补真实 OCR 端到端。
