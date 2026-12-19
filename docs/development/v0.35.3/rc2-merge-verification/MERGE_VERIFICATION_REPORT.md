# v0.35.3 RC2 合并验证与独立复审报告（MERGE_VERIFICATION_REPORT）

日期：2026-12-19　分支：`fix/v0.35.3-rc2-merge-verification`
基线：`fix/v0.35.3-rc2-hardening` @ `5fff71a`（同 `feat/v0.35.0-competitive-upgrade` @ `1a44ec7` 之后）
main：`dcb3ad041fa5499f3a9910632df7469947c76b02`（未变更）

## 1. 本轮目标与结论摘要

本轮对 RC2 硬化分支（`fix/v0.35.3-rc2-hardening`，基线 `1a44ec7`）做合并前独立复审与差异审查，
并在发现缺陷后完成修复、新增 PostgreSQL 服务级测试与前端闭环。

**最终结论：CONDITIONAL PASS（可合并候选，条件见 §8）**。理由：

* 复审发现并修复 4 项真实缺陷（OCR 未命中图片无人工复核门禁、替换图有效状态口径、
  apply 重建丢失复核结论、前端缺少复核入口），均已补充回归测试。
* 最终代码提交 `f54d1a5` 的远程 CI run `50473403973`：**18/18 作业 success**
  （含 python pytest 3303 passed / 0 unexpected fail、真实 PostgreSQL integration、
  pg-compat ×4、web 525 tests、docker、bandit、gitleaks、release evidence validation、release decision）。
* 本地补充验证：图片/暗标/质检/交付定向套件 90 passed；真实 PostgreSQL 全量 1063 passed / 3 skipped。
* 未合并 main、未创建 Tag/Release、未升级版本号（仍 0.35.3）、未合并任何 Dependabot PR。

## 2. 提交清单（`5fff71a..f54d1a5`）

| 提交 | 内容 |
|---|---|
| `b1277a9` | `test(v0.35.3 merge-verify)`：PostgreSQL 最终交付恢复服务级并发与原子性测试 PG-R1..R8（10 用例，真实 PostgreSQL + 线程 Barrier） |
| `4f16b32` | `fix(v0.35.3 merge-verify)`：OCR 图片人工复核门禁——OCR「已执行未命中」≠ 图片安全，未替换图片必须 `reviewed_clean` 或替换；扫描报告/apply 报告/job.passed/交付质检/里程碑门禁联动；新增 `POST /projects/{ref}/anonymization/{job_id}/images/review` |
| `ff194f4` | `fix`：有效 OCR 状态与扫描报告复核计数一致（替换图不再计入未检查/待复核） |
| `97678b7` | `fix`：apply 重建保留人工图片复核结论（`reviewed_clean` 可过，`flagged` 生成拦截 finding 且仍阻断） |
| `8a0a98e` | `feat`：暗标页图片人工复核入口（前端复核 API 闭环 + 待复核提示） |
| `924d4f8` | `chore`：测试常量避免触发 gitleaks generic-api-key（与前序约定一致） |
| `f54d1a5` | `test`：图片复核门禁测试固定 stub OCR（消除 CI runner 无 tesseract 的环境依赖；CI run 50470342077 失败根因） |

差异统计（`git diff 5fff71a..f54d1a5 --stat`）：14 files changed, 1985 insertions(+), 32 deletions(-)。

### 修改文件清单

后端：
- `bidcraft/documents/anonymize.py`：图片复核状态模型（`IMAGE_REVIEW_PENDING/REVIEWED_CLEAN/REPLACED/OCR_DETECTED`、`image_review_status/effective_ocr_status/image_review_pending/image_review_required/image_reviewed_clean`）；`image_stats` 增加 `review_pending/review_required/reviewed_clean`；`_scan_images` 为替换图/命中图/未命中图设置 `review_status`，替换图复核失败置 `replacement_recheck=failed`。
- `bidcraft/documents/anonymize_report.py`：`build_scan_report` 通过判定新增 `review_pending==0 && review_required==0`；`build_apply_report` 同样纳入；报告字段 `images_review_pending/images_review_required/images_reviewed_clean`；Markdown 渲染补充复核计数。
- `bidcraft/anonymization.py`：新增 `review_image()`（人工复核 API 服务、审计）；apply 重建前 `_restore_image_reviews()` 回填复核结论并补 flagged holding finding（verdict=kept，不进入 pending 阻断正常流程）；`job_payload` 图片记录补 `review_status`；`replace_image` 置 `replaced`；`counts` 增加复核计数与 `image_pending`。
- `bidcraft/api/routes/anonymization.py`：新增 `POST /projects/{ref}/anonymization/{job_id}/images/review`（写权限 + 项目权限，审计 `anonymization.image_review`）。
- `bidcraft/api/schemas.py`：新增 `AnonymizationImageReview`（part/media、decision=`reviewed_clean|flagged`、note≤500）。
- `bidcraft/collaboration/workflow.py`：`_condition_blind_check` 二次校验图片 `unchecked`/`review_required`/`review_pending`（兼容无 `review_status` 的历史记录视为待复核）。
- `bidcraft/evaluation/delivery_quality.py`：`_anonymization_findings` 将 `images_review_pending`/`images_review_required` 纳入阻断，新增 critical `DQ-ANONYMIZATION-UNCHECKED` 图片未经人工复核 finding。

前端：
- `web/src/api/anonymization.ts`：新增 `reviewAnonymizationImage`。
- `web/src/components/AnonymizationPanel.tsx`：待人工复核提示徽标与计数；未替换图片提供「确认无身份信息」「标记需替换」；`ocr_detected` 图片禁用生成脱敏副本；apply 重建后的复核状态展示。
- `web/src/lib/types.ts`：`AnonymizationImage` 补 `review_status/review_note/reviewed_by/reviewed_at/replacement_recheck`。
- `web/src/pages/tabs/AnonymizationTab.test.tsx`：新增复核交互用例（文件 7 tests）。

测试：
- `tests/test_v0353_image_review_gate.py`（新增，11 用例）：扫描报告未复核不通过、`reviewed_clean`/替换后通过、apply 报告阻断、替换图复扫命中仍阻断、扫描/apply/复核 API 契约、flagged 必须替换、参数校验 400/404、里程碑 blind_check 阻断待复核、交付质检暴露待复核 finding、apply 保留 reviewed_clean 且通过、apply 保留 flagged 阻断且留拦截 finding。API 用例通过 fixture monkeypatch 固定 stub OCR（测试环境无关；真实 OCR 能力由 `tests/test_ocr_real_environment.py` 覆盖）。
- `tests/test_v0353_delivery_binding.py`：仅按上一轮 RC2 策略的断言调整（15 行）。
- `tests/postgres/test_v0353_final_delivery_recovery_pg.py`（新增，10 用例）：PG-R1..R8 真实 PostgreSQL 并发恢复/回滚/篡改/幂等/项目删除并发/审计原子性。

## 3. 差异审查要点（缺陷与修复）

1. **OCR 未命中≠安全（P0）**：旧实现中 OCR 成功但无命中的图片直接视为「已检查通过」；真实 OCR 召回非 100%
   （RC2 实测「林若川」被识为「林若咱」）。修复后此类图片默认 `pending_review`，必须人工
   `reviewed_clean` 或替换，且联动扫描报告 `passed`、apply `passed`、交付质检 finding、最终交付
   `blind_check` 条件。
2. **替换图状态口径**：替换图在复扫中真实 OCR，但旧 `image_stats` 仅对 OCR `ok/no_text` 视为已检查，
   替换后仍可能被计入待复核。新增 `effective_ocr_status` 统一口径，替换图不计入未检查/待复核；
   替换图复扫命中身份信息时置 `replacement_recheck=failed` 并继续阻断。
3. **apply 重建丢复核结论**：`apply_sanitization` 重建 `ScanResult` 时旧代码只有 finding→image 回填，
   `reviewed_clean` 结论在重建后丢失（导致 apply 永远 `passed=False`），`flagged` 标记被遗漏。
   新增 `_restore_image_reviews` 保留人工结论并为 flagged 补高风险 holding finding
   （verdict=`kept`，不阻塞正常 pending 确认流程但阻断 `passed`），同时落库 `AnonymizationFinding`。
4. **前端缺少复核入口**：新增 `reviewAnonymizationImage` 与面板按钮/徽标，形成 API→服务→UI 闭环。
5. **测试环境依赖**：首轮修复后 CI run `50470342077` 在 GitHub runner 上 3 个用例失败——runner 无
   tesseract，`_ocr_runner()` 返回 None，图片走 `unchecked` 而测试断言为 `pending_review`。已改为
   fixture 内固定确定性 stub OCR，本文件验证逻辑与环境解耦；真实 OCR 仍由
   `test_ocr_real_environment.py` 在具备 tesseract 的环境执行（本机 tesseract 5.5.0 + chi_sim 已实测）。
6. **安全**：复核接口走 `_project` + `_require_write`（无权限 403/404）；`reviewed_by` 取登录 actor；
   审计 `anonymization.image_review`；响应不含服务器路径；测试常量改为字符串拼接避免 gitleaks 误报。

## 4. 测试证据

| 项 | 命令/来源 | 结果 |
|---|---|---|
| 新增图片复核门禁 | `.venv/bin/python -m pytest -q -o addopts="" tests/test_v0353_image_review_gate.py` | 11 passed |
| 暗标/质检/交付定向回归 | 10 个相关测试文件（anonymize*、delivery_quality*、bid_delivery_workflow、v0353_delivery_binding、image_review_gate） | 90 passed |
| 真实 PostgreSQL 全量（本地） | `BIDCRAFT_TEST_PG_URL=postgresql+psycopg://postgres:***@127.0.0.1:55440/bidcraft_rc2_test .venv/bin/python -m pytest -q -o addopts="" tests/postgres` | 1063 passed, 3 skipped（120.62s） |
| 新增 PG 服务级并发测试 | `tests/postgres/test_v0353_final_delivery_recovery_pg.py` + `test_v0350_fk_integrity.py` | 14 passed（6.65s） |
| Ruff | `.venv/bin/ruff check bidcraft tests scripts` | All checks passed |
| 前端 tsc | `npx tsc --noEmit` | exit 0 |
| 前端构建 | `npm run build` | ✓ built |
| 前端测试（CI） | web job | 75 files / 525 tests passed |

## 5. 远程 CI 证据

| Run | Commit | 结果 |
|---|---|---|
| `50467556266` | `4f16b32` | cancelled（推送新提交被 concurrency 取消） |
| `50468451879` | `ff194f4` | cancelled |
| `50469874290` | `97678b7` | cancelled |
| `50470342077` | `924d4f8` | **failure**：`python (pytest + regression)` 3 项失败（runner 无 tesseract，见 §3.5）；其余 12 项 success |
| **`50473403973`** | **`f54d1a5`** | **18/18 success**：https://github.com/yaoyongli1974-dotcom/BidCraft/actions/runs/50473403973 |

`50473403973` 作业耗时：python pytest 09:57:05→10:20:19（约 23m）；postgres real integration 8m26s；
web 1m03s；docker 2m09s；release evidence validation / release decision / report 全 success。

JUnit 工件统计（run 50473403973）：pytest 3303 passed / 1090 skipped（CI 环境条件跳过，0 failures）；
PostgreSQL 1096 tests 0 failures；pg-compat 4×1 全通过；docx 28 passed；v0344 reliability 系列 0 failures。

## 6. Dependabot 风险评估（未合并任何 PR）

仓库开放 11 个 Dependabot PR（均以 `main` 为目标，不在本分支基线上）：

| PR | 类型 | 风险与建议 |
|---|---|---|
| #20 | Python minor/patch 组（12 包：fastapi 0.163.1→0.167.0、sqlalchemy 2.1.8→2.1.10、pydantic 2.14.3→2.14.4、pypdf 7.1.0→7.3.1、httpx 0.28.1→0.29.0 等） | 补丁/小版本，但 httpx 0.28→0.29 与 fastapi 0.163→0.167 属跨版本，会触动全部后端测试与 PG/前端矩阵；PR 现有 CI 为旧基线失败（stale），不可直接合并。建议独立 PR 全量验证后处理。本轮不合并。 |
| #21 | npm minor/patch 组（7 包：vite 8.3.8、vitest 5.1.1、eslint 10.15.0 等） | 低风险小版本；需 `npm ci && vitest && tsc && eslint && build` 验证。本轮不合并。 |
| #15 | lucide-react 0.468→1.84（major） | 主版本，图标导出可能更名/移除（如 `Loader2`），需全量图标用法检查与视觉回归。**不建议自动合并**。 |
| #10 | react 18.3.1→19.3.1 + @types/react 18→19（major） | 主版本，需全量组件/测试环境兼容检查。**不建议自动合并**。 |
| #14 | @types/node 22→26（major，dev） | 仅类型，需 tsc 验证（Node 22 运行时）。 |
| #12 | @testing-library/jest-dom 7→8（major，dev） | 要求 vitest>=5<6（当前 5.1.1 满足），低风险但 major。 |
| #1–#5 | GitHub Actions major（checkout 4→7、setup-node 4→7、setup-uv 5→7、upload-artifact 4→7、softprops/action-gh-release 2→3） | CI 供应链 action 主版本；upload-artifact v4 已有 Node 20 弃用警告。建议独立 PR 统一升级并在 CI 全量验证；release workflow 需核对输入兼容性。 |

当前依赖安全基线：CI `security (dependency audit)`（pip-audit + npm audit high）在 `50473403973` 通过；
`security (bandit SAST)` 与 `security (secret scanning)` 通过。GitHub Dependabot alerts API 返回
403（仓库未启用 alerts），因此无法获取平台侧 alert 列表——本报告以 CI audit 门禁为证据。

**合并风险结论**：所有 Dependabot PR 均不触碰本分支改动文件，不会造成本分支冲突；本轮不应顺带合并。
建议在 v0.35.3 合并/发布后单独立项升级，尤其 #10/#15 等 major。

## 7. 独立验收检查（对照 RC2 最终验收）

| 验收项 | 结果 | 证据 |
|---|---|---|
| 图片身份信息未处理（含 OCR 未命中）不得显示通过 | ✅ | 新增 11 测试 + 报告/apply/质检/里程碑 4 层阻断 |
| OCR 未检查不被误判通过 | ✅ | `images_unchecked` 阻断保持；替换图口径修正 |
| 原文件 SHA256 不变 / 脱敏副本真实生成 | ✅ | 既有测试 + `tests/test_v0353_delivery_binding.py` 通过 |
| SHA256 证据绑定（sanitized==artifact） | ✅ | 既有 + PG 测试 |
| 文件变化后质检失效 / 旧任务不能替代 | ✅ | 既有测试通过 |
| 最终交付里程碑门禁与 blind_check | ✅ | `workflow.py` 新增复核阻断 + 测试 |
| 最终交付恢复（PG 服务级并发/回滚/篡改/审计） | ✅ | 新增 10 PG 用例，本地 + CI 真实 PG 通过 |
| SQLite/PG 迁移（head=0032） | ✅ | CI postgres + pg-compat ×4 通过 |
| 模板权限、经营数据、知识资产回归 | ✅ | CI python pytest 3303 passed（含既有套件） |
| 真实文件 E2E | ⚠️ 部分 | 合成 DOCX/PDF 全链路已覆盖；真实外部招标语料 **BLOCKED**（无外部数据集，不伪造） |
| 真实 OCR | ✅ 本机实测 / CI 为 stub | 本机 tesseract 5.5.0 + chi_sim 召回 0.833；CI runner 无 tesseract（环境缺口已记录） |
| 全量测试 / 前端 / lint / build | ✅ | CI run 50473403973 全绿 |
| 工作区干净 / 未合并 main / 未打 Tag | ✅ | 分支 `fix/v0.35.3-rc2-merge-verification`，main 仍 `dcb3ad0` |

## 8. 剩余风险与合并条件（CONDITIONAL PASS）

1. **真实客户/外部招标语料 BLOCKED**：仓库无脱敏真实数据集，真实语料验收入口就绪但无法产出 PASS；
   取得数据后需复跑 `scripts/v0353_real_tender_acceptance.py`。
2. **OCR 召回非 100%**：已通过「未替换图片必须人工复核」设计兜底；真实环境 tesseract 仅在本机验证，
   CI runner 无 tesseract（测试已改为环境无关 stub）。
3. **PDF final 不支持**：沿用 RC2 策略，仅 DOCX 可 final；PDF draft/preview 可用。
4. **Dependabot PR 未合并（11 个）**：不影响本分支合并，但建议升级窗口独立处理。
5. **未合并 main / 未创建 Tag/Release**：需用户授权后执行。
