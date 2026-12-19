# RC2 测试报告（TEST_REPORT）

日期：2026-12-19　分支：`fix/v0.35.3-rc2-hardening`

## 1. 新增测试

| 文件 | 测试数 | 内容 |
|---|---|---|
| `tests/test_final_delivery_format_policy.py` | 7 | PDF final 三入口拒绝 + 服务层拒绕过 + PDF draft/preview 可用 + DOCX final 正常 |
| `tests/test_final_delivery_authorization.py` | 6 | HTTP owner/admin 强制 + editor/viewer 403 + CLI 正常/强制审计 + MCP 强制默认拒绝 + 服务层无回调 403 |
| `tests/test_final_delivery_recovery.py` | 11（10 passed + 1 视环境 skip 分支） | 故障注入矩阵（generating/candidate/validating/approved/published 缺失/篡改/候选改/并发/项目删除/路径穿越/符号链接/孤儿隔离/权限审计） |
| `tests/test_ocr_real_environment.py` | 2 | 真实 OCR 环境检查 + 中文敏感信息 recall + DOCX 全链路（无 tesseract 时 skip 并写明 BLOCKED） |
| `tests/test_real_tender_acceptance.py` | 4 | BLOCKED / INCOMPLETE / 阈值判定 / 专家评分清单校验 |

合计新增 **30** 个测试。

## 2. 本轮修改的既有测试

* `tests/test_v0353_delivery_binding.py`：`test_final_export_docx_and_pdf_use_same_evidence_chain` 更新为 v0.35.3 RC2 策略（PDF final 400 稳定文案 + PDF draft 仍可用）；`test_db_commit_failure_removes_published_file` 故障注入事务序号 4→5（因新增发布前核对事务）。其余 12 项未改。

## 3. 全量结果

| 套件 | 命令 | 结果 |
|---|---|---|
| 后端全量 pytest | `.venv/bin/python -m pytest -q -o addopts="" --ignore=tests/postgres` | **3296 passed, 20 skipped**, 48 warnings (1003.64s) |
| PostgreSQL 集成 | `BIDCRAFT_TEST_PG_URL=postgresql+psycopg://postgres:***@127.0.0.1:55440/bidcraft_rc2_test .venv/bin/python -m pytest -q -o addopts="" tests/postgres` | **1053 passed, 3 skipped** (111.51s) |
| 前端 Vitest | `cd web && npx vitest run` | **524 passed**（75 files） |
| TypeScript | `npx tsc --noEmit` | exit 0 |
| ESLint | `npm run lint` | 0 errors（1 pre-existing warning: QualificationsPage） |
| Vite build | `npm run build` | ✓ built |
| Ruff | `.venv/bin/ruff check bidcraft tests scripts` | All checks passed |
| 相关定向套件 | delivery/export/mcp/e2e 等 14 个文件 | 108 passed, 1 skipped（见下） |

## 4. skip 说明

* 后端全量中的 skip（20 项，较基线 19 增加 1 项为既有环境条件类）为环境/能力条件 skip（如 LibreOffice、Windows 路径等），本轮未新增未解释 skip。
* `test_final_delivery_recovery.py::test_path_safety_traversal_and_symlink_rejected` 的符号链接创建在无权限平台会 skip；本机 Linux 下实际执行（10 passed, 1 skipped 中的 skip 属定向套件的 LibreOffice 分支，以实际输出为准）。
* `test_ocr_real_environment.py` 在本机 tesseract 已安装情况下实际执行（2 passed）。

## 5. 新增 API / 函数

* API：`POST /projects/{ref}/deliveries/{delivery_id}/recover`（owner/admin，`{reason}` ≥4 字）
* 服务：`recover_final_delivery`、`_recovery_target`、`_safe_project_path`、`_candidate_path_ok`、`_is_within`、`_fsync_dir`、`_mark_recovery_required`、`_cli_local_admin_authorize`（CLI）
* 脚本：`scripts/v0353_ocr_real_accuracy.py`、`scripts/v0353_real_tender_acceptance.py`
* 前端：`ExportTab.tsx` PDF 说明与用途标签文案
* CI：`.github/workflows/ci.yml` 新增 2 个非阻断状态行
