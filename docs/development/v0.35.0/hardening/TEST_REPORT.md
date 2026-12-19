# v0.35.0 RC1 测试报告（2026-12-17）

## 后端（SQLite）

- 全量：`.venv/bin/python -m pytest -q -o addopts="" --ignore=tests/postgres` → **3229 passed, 19 skipped, 48 warnings（810.76s，2026-12-17 复跑于 /tmp/opencode/full_pytest_final.log；同日首轮 824.87s 一致通过）**。
- RC1 定向套件（全部通过）：
  - 暗标：`test_document_anonymize`、`test_anonymization_api`、`test_anonymization_security`、`test_anonymize_images`（8）、`test_anonymization_async`（6）
  - 交付质检/门禁：`test_delivery_quality`（9）、`test_delivery_quality_api`、`test_delivery_quality_gate`（5）
  - 版本/整改：`test_quality_version_diff`、`test_quality_finding_lifecycle`
  - 工作流：`test_bid_milestones`、`test_bid_task_permissions`、`test_bid_delivery_workflow`（7）
  - 模板：`test_enterprise_template_center`（23）、`test_template_matching`
  - 指标：`test_enterprise_bid_metrics`、`test_bid_win_rate`、`test_bid_metrics_isolation`
  - 迁移：`test_alembic`（17）、`test_v0344_migration_compat`、`test_batch8_contract`
  - E2E：`test_v035_e2e_acceptance`
- Lint：`.venv/bin/ruff check bidcraft tests scripts` → All checks passed。

## 后端（PostgreSQL 真实实例）

- `BIDCRAFT_TEST_PG_URL=postgresql+psycopg://...@127.0.0.1:55432/bidcraft_test pytest tests/postgres` → **1052 passed, 3 skipped**。

## 前端

- `npx vitest run` → **524 passed**（75+ 文件，含新增 6 个暗标面板用例）。
- `npx tsc --noEmit` → exit 0。
- `npx eslint .` → 0 errors（1 条既有 `QualificationsPage.tsx` fast-refresh warning）。
- `npm run build` → 成功（tsc + vite build）。

## 压测

- 真实 DOCX 10/30/50MB、24 图多图片、4 并发：见 PERFORMANCE_STRESS_REPORT（扫描/脱敏/质检均为秒级，峰值 RSS <350MB；不含 OCR 执行）。

## 说明

- 本机无 tesseract：真实 OCR 调用未执行，OCR 通过回调注入测试；部署环境需补真实 OCR 验证。
- 未取得客户真实脱敏样本；使用仓库夹具 + 生成的真实 DOCX。
