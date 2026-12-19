# RC2 CI 证据报告（CI_EVIDENCE_REPORT）

日期：2026-12-19

## 1. 分支与提交

| 项目 | 值 |
|---|---|
| 分支 | `fix/v0.35.3-rc2-hardening`（从 `1a44ec7` 创建） |
| 提交 | `f10a854`（P0 最终交付恢复/PDF 边界/强制授权）· `0153ac7`（P1 OCR/真实语料脚本/证据一致性）· 本文档提交 |
| main | `dcb3ad0`（未变更） |
| Tag/Release | 无 |

## 2. 前置基线 CI

| Run | Commit | 结果 |
|---|---|---|
| 50195717824 | 1a44ec7（feat/v0.35.0-competitive-upgrade） | 18/18 success（v0.35.3 基线） |

## 3. RC2 提交的 CI

WORKFLOW_DISPATCH_PENDING

## 4. 本地预验证（与 CI 相同的检查项）

| 检查 | 命令 | 结果 |
|---|---|---|
| ruff | `.venv/bin/ruff check bidcraft tests scripts` | All checks passed |
| 后端全量 | `.venv/bin/python -m pytest -q -o addopts="" --ignore=tests/postgres` | 3296 passed, 20 skipped (1003.64s) |
| PostgreSQL | `BIDCRAFT_TEST_PG_URL=…tests/postgres` | 1053 passed, 3 skipped |
| 前端测试 | `npx vitest run` | 524 passed（75 files） |
| TypeScript | `npx tsc --noEmit` | exit 0 |
| ESLint | `npm run lint` | 0 errors（1 pre-existing warning） |
| Vite build | `npm run build` | ✓ built |
| Docker 构建 | `docker build -t bidcraft:0.35.3-rc2 .` | BUILD_RC=0；容器内 `id` → uid=10001(bidcraft)；`which tesseract` → /usr/bin/tesseract；`tesseract --list-langs` → chi_sim, eng, osd |
| OCR 环境 | `scripts/v0353_ocr_environment_check.py --json` | PASS（5 PASS / 0 BLOCKED） |
| OCR 真实精度 | `scripts/v0353_ocr_real_accuracy.py --json` | PASS（recall 0.833；DOCX 全链路 applied/passed） |
| 真实语料验收 | `scripts/v0353_real_tender_acceptance.py --json` | BLOCKED（外部数据集未提供） |
| Bandit | `scripts/bandit_gate.py` | 本地未运行（.venv 无 bandit 二进制）；CI security (bandit SAST) 执行 |
