# v0.35.3 RC2 最终验收报告（FINAL_ACCEPTANCE_REPORT）

日期：2026-12-19　分支：`fix/v0.35.3-rc2-hardening`　基线：`1a44ec7`

## 1. 结论

**CONDITIONAL PASS**（代码与自动化测试全部通过；OCR 真实环境已实测通过；真实招标语料仍为 BLOCKED——无外部数据集，不伪造 PASS）。
本轮未合并 main、未创建 Tag/Release、未创建新迁移、未升级版本号（仍 0.35.3）。

| 验收项 | 要求 | 实际 |
|---|---|---|
| 最终交付状态机/恢复 | 中断场景可恢复或安全阻断 | ✅ 10 类故障场景全部覆盖（见 FINAL_DELIVERY_RECOVERY_REPORT） |
| SHA256 证据绑定 | 候选==质检==正式==暗标 | ✅ 既有 + 恢复发布校验 |
| 路径安全 | 无越界/符号链接绕过 | ✅ `_safe_project_path` / `_candidate_path_ok` |
| 并发控制 | 无重复有效发布 | ✅ 唯一约束 + 条件 UPDATE（发布 + 恢复并发测试） |
| PDF final | 不支持时统一拒绝 | ✅ HTTP/CLI/MCP/服务层 400 稳定文案 |
| MCP force | 无授权上下文 fail-closed | ✅ MCP 默认拒绝；服务层无回调 403 |
| OCR | 真实环境执行，缺失 BLOCKED | ✅ 本机 tesseract 5.5.0 + chi_sim：check PASS；accuracy recall 0.833；DOCX 全链路 applied/passed |
| 真实招标语料 | 有真实数据才 PASS | ⚠️ **BLOCKED**（无外部数据集；入口/状态/门槛/测试已就绪） |
| SQLite/PG 迁移 | 升级回滚矩阵通过 | ✅ SQLite 全量（含 0031 孤儿 + 0032）；PG 1053 passed / 3 skipped |
| 后端测试 | 全量通过 | ✅ 3296 passed, 20 skipped (1003.64s) |
| 前端 | lint/test/build | ✅ vitest 524 passed；tsc 0；eslint 0 errors；vite build ✓ |
| Docker | 镜像/非 root/OCR/Compose | ✅ `docker build` BUILD_RC=0；uid=10001(bidcraft)；tesseract + chi_sim/eng/osd；Dockerfile `USER bidcraft` + `HEALTHCHECK` |
| CI | 准确 HEAD 全绿 | ✅ run **50433322572** @`07c774b` **18/18 success**（含 release evidence / release decision / pg-compat ×4） |
| 发布证据 | Run/Job/Artifact/Commit 一致 | 本地与 CI 矩阵一致；release evidence 既有机制未改 |
| Git | 工作区干净、提交清晰 | 3 个语义提交 + 本报告提交；工作区 clean |

## 2. 18 项汇报（任务书第十三章）

1. **原始基线 SHA**：`1a44ec7f7aa7850f38475f11f74d9cfd01dd2045`（feat/v0.35.0-competitive-upgrade）
2. **新分支与最终 HEAD**：`fix/v0.35.3-rc2-hardening`，最终代码提交 `07c774b`（文档填充提交为其子提交）
3. **修改文件清单**（`git diff 1a44ec7..HEAD --stat`）：
   - 后端：`bidcraft/final_delivery.py`、`bidcraft/api/routes/projects.py`、`bidcraft/api/schemas.py`、`bidcraft/api/shared.py`、`bidcraft/cli.py`、`bidcraft/mcp.py`
   - 前端：`web/src/pages/tabs/ExportTab.tsx`
   - CI：`.github/workflows/ci.yml`
   - 脚本：`scripts/v0353_ocr_real_accuracy.py`、`scripts/v0353_real_tender_acceptance.py`
   - 测试：`tests/test_final_delivery_format_policy.py`、`tests/test_final_delivery_authorization.py`、`tests/test_final_delivery_recovery.py`、`tests/test_ocr_real_environment.py`、`tests/test_real_tender_acceptance.py`、`tests/test_v0353_delivery_binding.py`（改）
   - 文档：`docs/development/v0.35.3/{BASELINE_AUDIT,MERGE_READINESS_REPORT,TEST_REPORT}.md`、`docs/development/v0.35.3/rc2/*.md`（11 份）
4. **新增/修复函数**：见 FINAL_DELIVERY_RECOVERY_REPORT §1、MCP_AUTHORIZATION_REPORT §2、PDF_FINAL_DELIVERY_POLICY_REPORT §2
5. **迁移**：无新增迁移；单 head `0032_final_deliveries`；upgrade/downgrade 既有矩阵全通过
6. **测试**：新增 30；全量 3296 passed / 20 skipped；skip 解释见 TEST_REPORT §4
7. **PostgreSQL**：1053 passed, 3 skipped（真实 postgres:17 容器 `xm-pg-v091`，独立库 `bidcraft_rc2_test`）
8. **OCR 实际执行**：check 脚本 PASS 5/0；真实 OCR 合成中文图片 recall 5/6=0.833（生僻人名误识如实记录）；DOCX 扫描→确认→替换→apply passed、residual 0、原文件 SHA 不变
9. **真实招标语料**：BLOCKED（无外部数据集）；入口 `scripts/v0353_real_tender_acceptance.py` 状态/门槛/测试就绪
10. **PDF final 策略**：仅 DOCX；PDF final 在 HTTP/CLI/MCP/服务层统一 400 稳定文案；PDF draft/preview 保留；未来准入条件已登记
11. **MCP/CLI/HTTP 权限**：HTTP owner/admin 可强制、editor/viewer 403；CLI 显式本机管理员边界 + 原因 + 审计；MCP force 默认拒绝；服务层无回调 403
12. **故障恢复矩阵**：见 FINAL_DELIVERY_RECOVERY_REPORT §4
13. **CI Run ID 与 Job**：run `50433322572`（@`07c774b`）18/18 success，https://github.com/yaoyongli1974-dotcom/BidCraft/actions/runs/50433322572
14. **工作区**：clean（最终提交后）
15. **是否推送新分支**：是——`fix/v0.35.3-rc2-hardening` 已推送（非 main，无 Tag/Release）
16. **main**：未变更（`dcb3ad0`）
17. **Tag/Release**：未创建
18. **剩余风险**：
    - 真实招标语料/专家评分（BLOCKED，需外部数据集）
    - OCR 生僻中文人名误识可能漏检（设计上图片必须人工确认/替换；OCR 无 finding 的图片按「已检查」处理，记录为 P2 改进建议）
    - Bandit 本地未运行（CI 执行）
    - `recover_final_delivery` 在 PostgreSQL 下的服务级测试未单独新增（既有 PG 测试覆盖 0032 表/约束；服务逻辑与 SQLite 共用 SQLAlchemy）
    - 未合并 main / 未发版，需用户授权

## 3. Dependabot PR 盘点（不合并）

| PR | 类型 | 当前锁定 | PR 目标 | 评估 |
|---|---|---|---|---|
| #20 | Python minor/patch 组（12 个） | fastapi 0.163.1 / sqlalchemy 2.1.8 / pydantic 2.14.3 / pypdf 7.1.0 / pdfplumber 0.11.10 / httpx 0.28.1 / typer 0.29.1 / uvicorn 0.54.0 / pyyaml 6.0.3 / python-multipart 0.0.33 / ruff 0.17.5 / pyside6 6.12.0 | +patch/minor（fastapi 0.167.0、sqlalchemy 2.1.10、pydantic 2.14.4、httpx 0.29.0 等） | 均为兼容的 patch/minor；仍需单独跑 Python + PG + 前端全量。fix 分支基线未含此 PR。**建议**：下次维护窗口合并并在本分支/主干全量验证（本轮未合并）。注意 httpx 0.28→0.29 可能影响 TestClient 警告行为（当前已存在 StarletteDeprecationWarning）。 |
| #21 | npm minor/patch 组（7 个） | react-router-dom 7.18.6 / @vitejs/plugin-react 6.3.0 / eslint 10.15.0 / jsdom 31.0.1 / typescript-eslint 8.74.0 / vite 8.3.8 / vitest 5.1.1 | 小版本升级 | 低风险 patch/minor；需 `npm ci && vitest && tsc && eslint && build` 验证。 |
| #15 | lucide-react 0.468.0 → 1.84.0 | ^0.468.0 | ^1.84.0 | **主版本（major）**；1.x 可能移除/更名图标（如 `Loader2`→`LoaderCircle`）。需要图标用法全量检查与视觉回归。**不建议自动合并**。 |
| #14 | @types/node 22.20.5 → 26.6.11 | dev | major（undici-types 6→8） | 仅类型；Node 22 运行时下 types 26 可能引入不兼容类型，需 tsc 验证。 |
| #12 | @testing-library/jest-dom 7.0.1 → 8.0.0 | dev | major（要求 vitest >=5 <6，当前 5.1.1） | 低风险但 major；需 vitest 全跑。 |
| #10 | react 18.3.1 → 19.3.1 + @types/react 18→19 | react ^18.3.1 | ^19.3.1 | **主版本**；需全量组件与第三方库（lucide-react 旧版、react-router-dom）兼容检查、测试环境 act 语义变化。**不建议自动合并**。 |
| #5 | softprops/action-gh-release v2→v3 | v2 | v3 | GitHub Actions major；需核对 release workflow 输入兼容性。 |
| #4 | actions/upload-artifact v4→v7 | v4 | v7 | GitHub Actions major；v4 已弃用 Node 20 警告（CI 日志已出现）。需核对 `if-no-files-found` 等参数兼容。 |
| #3 | actions/setup-node v4→v7 | v4 | v7 | GitHub Actions major。 |
| #2 | actions/checkout v4→v7 | v4 | v7 | GitHub Actions major。 |
| #1 | astral-sh/setup-uv v5→v7 | v5 | v7 | GitHub Actions major。 |

> Actions 的 major 升级建议集中在一次独立 PR 中验证（CI 会直接用新 action 运行）。本轮**未合并任何 Dependabot PR**。

## 4. 历史分支治理（仅归档建议，不删除）

* `feat/v0.35.0-competitive-upgrade`（v0.35.3 基线，领先 main 19 提交）——保留，作为 rc2 合并候选的基底。
* `fix/v0.35.3-rc2-hardening`（本轮）——保留。
* 历史 `audit/v3.2.0-release-readiness` 等其它分支/标签不在本仓库（属 yunxutai 仓库）；本仓库 Tag v0.35.0/1/2 保留不动。
