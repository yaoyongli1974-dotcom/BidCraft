# v0.35.3 发布准备度报告（RELEASE READINESS REPORT）

日期：2026-12-22
范围：v0.35.3 发布准备度综合结论（R1–R5 + 风险登记册）
基线：main @ `6ff65a03da130b55e83fef38de65611ffd62940a`
最终结论：**BLOCKED**（不是 PASS，也不是 CONDITIONAL PASS）

> 结论为 BLOCKED 的三项硬阻塞：真实客户语料不可用（R1）、安全告警 API 被禁用（R4）、无独立复审者（R5）。
> 本报告为文档证据闭环，未修改代码/测试/配置，未提交/推送，未创建 Tag/Release，未部署。

## 1. 基线与事实

- main @ `6ff65a03da130b55e83fef38de65611ffd62940a`（分支 `docs/v0.35.3-release-readiness` 基于该提交）。
- 版本：`pyproject.toml`、`bidcraft`、`web` 均为 `0.35.3`。
- Tag：仅 `v0.35.0`、`v0.35.1`、`v0.35.2`；**无 `v0.35.3`**。
- 最新 main CI run `50851507012`：push 成功，**18/18 jobs**，时间 `2026-12-21T17:23:43Z`。
- Alembic：单头 `0032_final_deliveries`，32 修订链（32）。
- 归档报告 5 份位于 `docs/development/v0.35.3/rc2-merge-verification/`（MERGE_VERIFICATION、POST_MERGE_INTEGRATION、PR_FINAL_REVIEW、PR23_ARCHIVE_REVIEW、PR23_FINAL_ARCHIVE）。
- 合并历史：PR22 `aaac2af`（2026-12-19T15:41:30Z）、PR23 `4a28e8b`（2026-12-21T14:55:02Z）、PR24 `6ff65a0`（2026-12-21T16:54:44Z）；均已完成，未 force push / 未绕过检查。

## 2. 分项结论

| 项 | 主题 | 状态 | 摘要 |
| --- | --- | --- | --- |
| R1 | 真实招标语料 | BLOCKED | 三套真实数据集缺失（仅 README/example）；IR/条款/关键指标全部 None，无真实指标可宣称 |
| R2 | OCR 图像审阅 | CONDITIONAL | 环境 PASS、6 合成图召回 .833、DOCX SHA 绑定与门禁通过；无真实图像/CER/WER |
| R3 | PDF 最终策略 | ACCEPTED_LIMITATION | 稳定 400，PDF 仅 draft/preview；各通道一致；非 PDF final 实现 |
| R4 | 依赖/安全 | BLOCKED | 安全告警 API 403/404 不可见；11 个 open Dependabot PR 且部分 CI 失败；npm audit 0 漏洞不足以放行 |
| R5 | 独立复审 | OPEN | 无独立复审者/报告；自审不得冒充独立 |

逐项详见同目录 `R1_…`–`R5_…` 报告与 `RELEASE_RISK_REGISTER.md`。

## 3. A–E 维度评估

- **A 代码质量：PASS。** main CI 18/18 成功；相关目标测试通过（final delivery 7+3+6、OCR 环境 2、更广 64 passed/1 skipped 与 66 passed）；Alembic 单头且链完整；合并历史清晰。
- **B 产品质量：未完全可验证。** R1 真实语料缺失导致 IR/招标质量/关键条款指标无法测量；R2 仅有受控合成图像证据（中文人名已知误差），真实图像效果未覆盖。因此不能宣称产品质量已全面验证。
- **C 依赖 / 安全：BLOCKED。** Dependabot alerts 禁用（403）、code/secret scanning 无结果（404）；11 个待处理 major/补丁升级 PR 且部分检查失败。npm audit 0 漏洞与 main CI audit green 是正面信号，但不足以替代平台告警可见性。
- **D 独立复审：OPEN。** 无独立外部复审身份/报告；现有归档与验证报告均属实现/文档 lane 自审链路。
- **E 风险接受决策：待定。** R1/R4 BLOCKED、R5 OPEN 需负责人决策；R3 需确认是否接受“最终仅 DOCX”限制；当前无任何 ACCEPTED_RISK 记录。

## 4. 最终结论与理由

**BLOCKED — 不具备发布放行条件。** 明确不是 PASS，也不是 CONDITIONAL PASS。原因：

1. 真实客户招标语料不可用（R1），核心质量指标无法测量；
2. 安全告警 API 不可用且依赖升级未决/部分 CI 失败（R4），安全姿态不可完整验证；
3. 无独立复审者（R5），缺少独立背书。

R2 仅为 CONDITIONAL，R3 为 ACCEPTED_LIMITATION；二者均不改变整体 BLOCKED 结论。

## 5. 下一步负责人决策（按顺序）

1. **提供合法授权的真实招标语料**（tender / retrieval / expert 配对评分），统一路径并授权执行 `scripts/v0353_real_tender_acceptance.py --json`，取得真实指标后决定 R1 处置。
2. **启用 Dependabot alerts**（并视需要 code/secret scanning），或给出显式的“接受依赖风险”决策；逐 PR 决定 11 个 Dependabot 升级的合并/延后并修复失败检查；决定是否要求 SBOM。
3. **任命独立复审者**，基于 `R5_INDEPENDENT_REVIEW_REPORT.md` 清单产出签署报告。
4. **决定是否接受 R3 限制**（最终交付仅 DOCX、PDF 仅草稿/预览）。
5. 上述完成后重新评估准备度；**重新评估与 Tag/Release/部署授权必须分离、另行授权**。

## 6. 边界声明

- 本轮仅创建 7 份文档：`R1_REAL_TENDER_CORPUS_REPORT.md`、`R2_OCR_IMAGE_REVIEW_REPORT.md`、`R3_PDF_FINAL_POLICY_REPORT.md`、`R4_DEPENDENCY_SECURITY_REPORT.md`、`R5_INDEPENDENT_REVIEW_REPORT.md`、`RELEASE_RISK_REGISTER.md`、`RELEASE_READINESS_REPORT.md`。
- 未修改任何代码、测试或配置；未 commit、未 push；未创建 Tag/Release；未执行部署或生产数据库迁移。
- 所有指标与状态以同目录分项报告中的实测命令/输出为准；未发明任何结果。

## 7. 2026-12-23 更新（PR #27 合并后的当前安全状态）

> 本节追加当前事实；上文为 2026-12-22 初次审查历史记录，不覆盖。

- 当前 main：`3eb272035b4fedaaaa7cf4a290cb9b06f0331c10`（PR #27 merge commit）。
- PR #27 合并临时缓解：图片替换入口限制格式白名单/模式白名单/像素上限，拒绝 TIFF 与 mode I/F；代码无 ImageMath 调用路径；测试与独立复核见 `PILLOW_CVE_2026_137940_REMEDIATION_REPORT.md`。
- 当前 main CI `51357888971` @`3eb2720`：18 jobs 中 14 success；`security (dependency audit)` 仍因 `pillow 13.0.0 CVE-2026-137940` failure；`report` 级联 failure；release evidence/decision skipped。**完整 CI 尚未恢复绿色。**
- R4 仍为 **BLOCKED**；R1（BLOCKED）、R2（CONDITIONAL）、R3（ACCEPTED_LIMITATION）、R5（OPEN）状态不变。整体结论仍 **BLOCKED**，且无负责人接受临时风险的记录；正式发布准入仍未通过。
- 11 个 open Dependabot PR 仍保持 open（2026-12-23T15:00Z 复核）；Dependabot alerts API 仍 403 disabled。
