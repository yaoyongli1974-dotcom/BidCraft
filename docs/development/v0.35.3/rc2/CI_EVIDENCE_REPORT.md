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

### 3.1 首次 RC2 CI（push 触发，run 50428997765 @478e151）

| Job | 结果 |
|---|---|
| python (lint + static checks) | success |
| docker (production image + compose hardening) | success |
| web (lint + test + build) | success |
| postgres (real integration) | success |
| pg-compat ×4 | skipped（needs 链：见下） |
| docx (CJK render + fidelity) | success |
| security (dependency audit / bandit SAST / secret scanning) | success ×3 |
| reliability (scheduler / sqlite lease / outbox / migration) | success |
| reliability (long-running smoke) | success |
| **python (pytest + regression)** | **cancelled** — 25 分钟 `timeout-minutes` 在 pytest 93% 处取消（`##[error]The operation was canceled`，02:27:15Z） |
| report (CI_REPORT.md) | failure（cascade：缺 junit） |
| release evidence validation / release decision | skipped（needs） |

根因：测试套件增至 ~3300 用例（本地 1003.64s / 16.7min），GitHub 托管 runner 上超出 25 分钟作业超时；与此前 v0.35.3 运行 19m18s 相比新增了本轮 5 个测试文件与稀疏负载波动。
处置：**仅放宽超时** `timeout-minutes: 25 → 45`（commit `f539aaa`，不跳过/删减任何测试，不改门禁逻辑）。

### 3.2 复跑（run 50432552119 @f539aaa）

### 3.2 复跑（run 50433322572 @07c774b）— **18/18 success**

URL：https://github.com/yaoyongli1974-dotcom/BidCraft/actions/runs/50433322572

| Job | 结果 |
|---|---|
| python (lint + static checks) | success |
| python (pytest + regression) | success |
| postgres (real integration) | success |
| pg-compat (16→16 / 16→17 / 17→16 / 17→17) | success ×4 |
| docker (production image + compose hardening) | success |
| web (lint + test + build) | success |
| docx (CJK render + fidelity) | success |
| security (dependency audit / bandit SAST / secret scanning) | success ×3 |
| reliability (scheduler / sqlite lease / outbox / migration) | success |
| reliability (long-running smoke) | success |
| release evidence validation (fail-closed) | success |
| release decision (cloud evidence, fail-closed) | success |
| report (CI_REPORT.md) | success |

说明：run 50432552119 @f539aaa 因随后推送 07c774b 被 concurrency（cancel-in-progress）取消（其已完成的 job 与 07c774b 一致）；最终有效运行以 @07c774b 为准。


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
