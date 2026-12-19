# v0.35.0 RC1 基线报告（2026-12-17）

## 仓库基线（修复前）

- 分支：`feat/v0.35.0-competitive-upgrade`
- HEAD：`8edf4258045a6db1b26a9c339d5a1d21a4d633f2`（`chore(release): v0.35.0 version bump, changelog and release notes`）
- main 基线：`dcb3ad041fa5499f3a9910632df7469947c76b02`（未改动）
- 远端：`origin/feat/v0.35.0-competitive-upgrade` = 上述 HEAD；`origin/main` = dcb3ad0
- 工作区：干净；无未审查提交
- Alembic head：`0030_quality_remediation`（单 head）
- 版本号：`pyproject.toml` / `bidcraft/__init__.py` / `web/package.json` = `0.35.0`

## 关键差异（dcb3ad0...8edf425）

- 上一轮 v0.35.0 已提交 P0-01/02/03 与 P1-01..05 全部后端/前端/文档（两次提交 `bc6a8bf`、`ce526c0`）与版本提交 `8edf425`。
- 已有 Tag/Release：`v0.35.0`（annotated，tag object `5019e37` → `8edf425`）与 GitHub Release。按本轮纪律**未创建新 Tag/Release、未合并 main**；现有 Tag/Release 指向修复前提交，最终发布需在复审后按发布流程重新打标。

## 本轮复审定位的缺陷（与任务书一致）

1. 图片 OCR 命中后 `sanitize_docx` 只改 OOXML 文本，图片二进制未处理；仅凭 finding.confirmed 会“看起来已处置”。
2. 交付文件与暗标任务按 `source_sha256` 匹配，且找不到时回退 `jobs[0]`，存在误判通过风险。
3. `anonymization_scan/apply` 实际同步执行（`_SYNC_SCAN_LIMIT_BYTES` 未生效），Worker 只有注册没有真实入口。
4. 平台模板 `can_read` 允许 draft/pending/approved 公开读取；列表 SQL 只按 enabled 过滤。
5. `0025_anonymization` 未声明外键；ORM 已声明 `projects/anonymization_jobs` 外键，结构不一致。
6. 交付质检 PDF 无文本层仅 critical finding 但 `measured` 概念不完整；DOCX 文本框/嵌套表格未纳入文本。
7. 交付门禁未区分草稿导出与最终交付；里程碑 blind_check 只看最近任务 passed。
8. 迁移 0030 downgrade 与 `_migrate_columns` 的 SQLite 兼容问题（已在本轮之前修复，本轮回归确认）。

## 修复原则

- 复用既有模块；不新建平行引擎。
- 不修改 main、不强制推送、不创建新 Tag/Release、不擅自升级版本号（版本保持 0.35.0）。
- 所有“通过”结论必须来自真实文件/真实数据库证据；证据缺口如实记录。
