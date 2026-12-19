# v0.35.3 RC2 基线审计（BASELINE_AUDIT）

日期：2026-12-19　分支：`fix/v0.35.3-rc2-hardening`

## 1. Git 基线

| 项目 | 值 |
|---|---|
| 原始基线（此前专项分支 HEAD） | `1a44ec7f7aa7850f38475f11f74d9cfd01dd2045`（`feat/v0.35.0-competitive-upgrade` = origin） |
| main / origin/main | `dcb3ad041fa5499f3a9910632df7469947c76b02`（未变更） |
| 基线相对 main | 领先 19 个提交，落后 0 |
| 本轮新分支 | `fix/v0.35.3-rc2-hardening`（从 `1a44ec7` 创建；创建前远程不存在同名分支） |
| Tag | v0.35.0 / v0.35.1 / v0.35.2（均未移动）；无 v0.35.3 Tag/Release |
| 版本 | 保持 `0.35.3`（`pyproject.toml`、`bidcraft/__init__.py`、`web/package.json`、`uv.lock`、`deploy/docker-compose.yml`） |
| 基线 CI | run `50195717824` @`1a44ec7` → 18/18 作业 success |
| `git fetch --all --tags` | 已执行；远程无 `fix/v0.35.3-rc2-hardening` |
| 工作区 | 创建分支时 clean |

## 2. 本轮范围（仅 5 项未闭环 + 证据一致性）

| 编号 | 事项 | 处理 |
|---|---|---|
| P0 3.x | 最终交付状态机与故障恢复 | 代码 + 测试 `tests/test_final_delivery_recovery.py` |
| P0 4.x | PDF 最终交付边界 | `FINAL_FORMATS=("docx",)`，PDF final 三入口统一 400；新测试 `tests/test_final_delivery_format_policy.py` |
| P0 5.x | MCP/CLI/HTTP 强制导出权限统一 | 服务层 `deliver_final` 对 force 必须有 `authorize_force`；MCP 默认拒绝；CLI 显式本机管理员边界；新测试 `tests/test_final_delivery_authorization.py` |
| P1 6.x | OCR 真实环境 | 本机安装 `tesseract-ocr` + `tesseract-ocr-chi-sim`（tesseract 5.5.0，chi_sim/eng/osd）；`scripts/v0353_ocr_environment_check.py --json` → overall PASS（5 PASS / 0 BLOCKED）；新增 `scripts/v0353_ocr_real_accuracy.py` 与 `tests/test_ocr_real_environment.py` |
| P1 7.x | 真实招标语料验证体系 | 新增 `scripts/v0353_real_tender_acceptance.py`（复用 `tender_dataset`/`tender_quality`/`retrieval_metrics`），状态 BLOCKED/INCOMPLETE/PASS/FAIL；新测试 `tests/test_real_tender_acceptance.py`；CI 增加非阻断状态行 |
| P1 8.x | 发布证据与分支一致性 | 更新 `docs/development/v0.35.3/{MERGE_READINESS_REPORT,TEST_REPORT,BASELINE_AUDIT}.md` 中的过期数字（18→19 提交、run 50173288959→50195717824 @1a44ec7） |
| 9.x | Dependabot / 历史分支盘点 | 见 `FINAL_ACCEPTANCE_REPORT.md` §Dependabot；未合并任何 PR、未删除任何分支 |

## 3. 明确不做的内容

* 不重复建设暗标、交付质检、模板中心、工作流、知识资产、经营分析、最终交付服务。
* 不升级版本号（仍 `0.35.3`），不合并 main，不创建 Tag/Release，不 force push，不操作生产。
* 不新建迁移表/字段（0032 `final_deliveries` 复用；无新增迁移，仍单 head `0032_final_deliveries`）。

## 4. 风险预登记

| 编号 | 说明 |
|---|---|
| R-01 | 真实客户招标语料与 qrels/专家评分仍需外部挂载（`BIDCRAFT_REAL_*`），本轮状态 = BLOCKED（无数据不伪造 PASS） |
| R-02 | 真实 OCR 引擎对生僻中文人名有误识（实测「林若川」→「林若咱」），敏感信息整体召回 5/6=0.833（≥0.8 门槛），已如实记录 |
| R-03 | 本机未安装 bandit CLI，`scripts/bandit_gate.py` 未能在本地复跑（CI 环境中执行） |
| R-04 | 旧审计分支 `audit/v3.2.0-release-readiness` 等历史分支只做归档建议，不删除 |
