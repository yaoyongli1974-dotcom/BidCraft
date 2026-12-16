# v0.35.0 基线报告

## 1. Git 基线

| 项目 | 值 |
| --- | --- |
| 仓库 | https://github.com/yaoyongli1974-dotcom/BidCraft |
| 基线分支 | `main` |
| 基线 HEAD | `dcb3ad041fa5499f3a9910632df7469947c76b02` |
| 是否与任务书一致 | 是（执行前 `git rev-parse HEAD` 校验通过） |
| 工作区状态 | 干净（无未提交改动） |
| 专项分支 | `feat/v0.35.0-competitive-upgrade`（自基线 HEAD 创建） |
| 已有 Tag | 历史 Tag 保留；本轮**不创建** Tag / Release |

## 2. 版本号

- `pyproject.toml` → `version = "0.34.9"`
- `bidcraft/__init__.py` → `__version__`（由包元数据派生，与 pyproject 一致）
- `web/package.json` → 前端包版本，随发布评审统一核对
- 本轮只做代码与文档交付，版本号统一变更留待发布评审阶段，**不在本轮自行升版**
  （避免与 CI 版本一致性检查冲突）。

## 3. 数据库

- ORM：SQLAlchemy 2.0 Declarative（`bidcraft/models.py`）
- 初始化顺序：`Base.metadata.create_all` → SQLite 历史补列 `_migrate_columns` →
  Alembic `upgrade head`（旧库先 `stamp 0001_baseline`）
- 基线 Alembic head：`0024_personnel_cert_fields`
  （`down_revision = 0023_v0344_alert_archive`）
- 迁移要求：单 head、SQLite/PostgreSQL 双方言、`inspect()` 判存幂等、
  `render_as_batch=True` 支持 SQLite 批处理 DDL、空库可直接安装

## 4. 运行时与工具链

- Python ≥ 3.11，虚拟环境 `.venv`
- 后端：FastAPI + SQLAlchemy + Alembic + python-docx + openpyxl + pypdf/pdfplumber
- 前端：React 18 + TypeScript + Vite + Vitest + ESLint
- CI：`ruff check bidcraft tests scripts`、`pytest -q`、Alembic preflight、
  PostgreSQL 集成、DOCX/迁移专项 job
- 离线 PDF 转换依赖系统 LibreOffice（`/usr/bin/soffice`）；本机可用

## 5. 现有能力盘点（本轮必须复用）

| 领域 | 模块 | 本轮用途 |
| --- | --- | --- |
| 招标解析 | `bidcraft/parsing/`、`ledger.py`、`rules/` | 事实台账与规则包 |
| 生成 | `generation/outline.py`、`writer.py`、`chapter_plan.py`、`prompts.py` | P1-01 多模式编制 |
| 质检 | `evaluation/{report,coverage,risk,scorer,learning}.py` | P0-02/P0-03 扩展，不新建评分引擎 |
| 商务 | `commercial.py`、`export/commercial_*` | 商务完整性 |
| 查重 | `similarity/`、`dedup.py`、`textqa.py` | 不改动 |
| 企业 | `enterprise/{assets,evidence,matching}.py` | P1-02/P1-03 |
| 知识 | `knowledge.py`、`knowledge_assets.py` | P1-03 资产复用 |
| 协作 | `collaboration/{assignments,locks,revisions}.py` | P1-04 |
| 文档 | `documents/{document_ir,renderer,validator,template_parser}.py` | P0-01/P1-02 |
| 导出 | `export/`、`export_gate.py` | P0-02 门禁扩展 |
| 指标 | `health.py`、`evaluation/quality_metrics.py` | P1-05 |

## 6. 基线测试状态

- `pytest -q` 基线全绿（~289 个用例，含 PostgreSQL/迁移专项标记）
- `web` 侧 `vitest run`、`tsc --noEmit`、`eslint .`、`vite build` 基线全绿
- 基线未做任何修改的证明：`git status --short` 为空
