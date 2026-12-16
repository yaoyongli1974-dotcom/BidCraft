# v0.35.0 最终验收报告

## 结论

**CONDITIONAL PASS（条件通过）**

- P0 阻断项：0（代码、测试、迁移、权限与审计已落地并通过本机回归）。
- 已确认 P1 缺陷：0；未完成/部分完成事项如下「条件项」。

## 条件项与证据缺口

1. **PostgreSQL 集成测试未在本机执行**：本机仅安装 PostgreSQL 客户端、无服务端；`tests/postgres/` 依赖 `BIDCRAFT_TEST_PG_URL`，本地为 skip。迁移脚本按 SQLite/PG 通用写法实现并在 SQLite 全链 downgrade/upgrade 通过，CI 的 PostgreSQL job 需补跑确认。
2. **真实客户样本缺口**：端到端验证使用仓库内置脱敏招标夹具与程序生成的真实 DOCX；未获得客户真实脱敏招标/投标文件，相关验证以样本级证据为准。
3. **OCR 未内置**：图片文字识别登记为「未检查」，不会误判为通过；需人工复核或部署 OCR 后启用。
4. **大文件压力基准**：未做接近 50MB 的 DOCX/多页 PDF 压测。

## 交付功能清单

| 优先级 | 能力 | 关键实现 |
| --- | --- | --- |
| P0-01 | 暗标智能脱敏 | `documents/anonymize*.py`、`anonymization.py`、路由/worker/迁移 0025、前端 `AnonymizationPanel` |
| P0-02 | 最终交付文件独立质检 | `evaluation/delivery_quality.py`、路由/worker/迁移 0026、`export_gate.py` 扩展、`DeliveryQaPanel` |
| P0-03 | 质检多版本差异与整改闭环 | `evaluation/version_diff.py`、`remediation.py`、迁移 0030、`QualityDiffPanel`/`FindingRemediationPanel` |
| P1-01 | 四模式 AI 编制入口 | `generation/authoring.py` + `outline.py` 新模式、`GET authoring/modes`、`AuthoringModesPanel` |
| P1-02 | 企业智能模板中心 | `enterprise/templates.py`、`routes/templates.py`、迁移 0027、`TemplateCenterPanel` |
| P1-03 | 企业知识资产复用与生命周期 | `knowledge_assets.py` 扩展、`enterprise/recommendations.py`、企业/管理端路由 |
| P1-04 | 投标里程碑与任务协作 | `collaboration/workflow.py`、`routes/workflow.py`、迁移 0028、`BidWorkflowPanel` |
| P1-05 | 企业经营数据分析 | `enterprise/metrics.py`、`routes/enterprise_metrics.py`、迁移 0029、`EnterpriseMetricsPanel` |

## 验收矩阵

- 数据库迁移：新增 6 个 Alembic revision，单 head `0030_quality_remediation`；`tests/test_alembic.py`、`test_v0344_migration_compat.py` 通过（SQLite）。
- 后端全量 pytest：通过（忽略 opt-in 的 `tests/postgres`）。
- Rust/ruff：`uv` 不可用环境下使用 `.venv/bin/ruff check bidcraft tests scripts` 通过。
- 前端：vitest 521 用例通过、tsc 通过、eslint 0 error、vite build 通过。
- 安全：权限矩阵、跨项目/跨企业隔离、文件指纹、路径穿越防护、审计测试通过。
- Git：分支 `feat/v0.35.0-competitive-upgrade`，基于 main `dcb3ad041fa5499f3a9910632df7469947c76b02`；未创建 Tag/Release；未修改 VERSION/pyproject 版本一致性策略（版本号保持 0.34.9，发布前按任务书要求统一升级）。

## 发布前检查清单

- 统一升级 `pyproject.toml` / `bidcraft/__init__.py` / `web/package.json` / `CHANGELOG` 版本号（本轮按任务约束未改版本文件）。
- 在具备 PostgreSQL 的环境运行 `tests/postgres` 全量迁移与并发用例。
- 部署 OCR 引擎后补跑图片脱敏验证；用真实脱敏样本补充压测与端到端验收。
