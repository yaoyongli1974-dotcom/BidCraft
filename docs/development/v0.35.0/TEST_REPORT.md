# 测试报告（v0.35.0）

## 后端

- 全量：`.venv/bin/python -m pytest -q --ignore=tests/postgres` → 全部通过（含新增与既有测试）。
- 新增专项（20 个文件，共 139 个用例，`-o addopts=""` 计数）：
  - 暗标：`test_document_anonymize.py`、`test_anonymization_api.py`、`test_anonymization_security.py`
  - 交付质检：`test_delivery_quality.py`、`test_delivery_quality_api.py`、`test_delivery_quality_gate.py`
  - 版本差异与整改：`test_quality_version_diff.py`、`test_quality_finding_lifecycle.py`
  - 多模式编制：`test_authoring_modes.py`
  - 模板中心：`test_enterprise_template_center.py`、`test_template_matching.py`
  - 知识资产：`test_enterprise_knowledge_reuse.py`、`test_enterprise_asset_lifecycle.py`
  - 里程碑与任务：`test_bid_milestones.py`、`test_bid_task_permissions.py`、`test_bid_delivery_workflow.py`
  - 经营指标：`test_enterprise_bid_metrics.py`、`test_bid_win_rate.py`、`test_bid_metrics_isolation.py`
  - 端到端：`test_v035_e2e_acceptance.py`
- 迁移与契约：`tests/test_alembic.py`、`tests/test_v0344_migration_compat.py`、`tests/test_batch8_contract.py`、`tests/test_api_package.py` 全部通过。
- Lint：`.venv/bin/ruff check bidcraft tests scripts` 通过。
- PostgreSQL：`tests/postgres/` 需要 `BIDCRAFT_TEST_PG_URL`；本机未安装 PostgreSQL 服务端，用例为 skip（证据缺口，见 FINAL_ACCEPTANCE_REPORT）。

## 前端

- `cd web && npx vitest run` → 75 个测试文件、521 个用例全部通过（含新增 `AnonymizationTab.test.tsx`、`AuthoringModes.test.tsx`、`TemplateCenter.test.tsx`、`QualityTab.versionDiff.test.tsx`）。
- `npx tsc --noEmit` → exit 0。
- `npx eslint .` → 0 errors（1 条既有 `QualificationsPage.tsx` fast-refresh warning）。
- `npm run build`（tsc + vite build）→ 成功。

## 覆盖要点

- 同一测试环境（SQLite + 临时 home，`offline=True`）隔离执行；真实 DOCX 由 python-docx 动态生成；未使用 mock 结果冒充真实文件检查。
- 关键权限矩阵：viewer 写 403、非成员 404、仅 owner 可豁免/强制导出、跨项目/跨企业隔离。
- 并发与冲突：暗标并发扫描 409、任务/里程碑乐观锁 409、交付质检文件指纹不一致 409。
