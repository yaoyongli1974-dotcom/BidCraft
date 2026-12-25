# v0.35.3 发布风险登记册（RELEASE RISK REGISTER）

日期：2026-12-22
基线：main @ `6ff65a03da130b55e83fef38de65611ffd62940a`

## 1. 状态取值

允许状态：`OPEN` / `BLOCKED` / `IN_PROGRESS` / `CONDITIONAL` / `ACCEPTED_LIMITATION` / `ACCEPTED_RISK` / `CLOSED`。
**规则：`BLOCKED` 不得标记为 `ACCEPTED_RISK`；接受风险须由负责人显式决策并单独记录。**

## 2. 风险项

| ID | 项 | 历史状态 | 当前状态 | 证据 | 验证方法 | 影响 | 处置 | 残余风险 | 责任角色 | 需负责人接受 | 发布影响 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| R1 | 真实招标语料验收 | PENDING/BLOCKED | **BLOCKED** | `--json` 报 BLOCKED：tender `dataset.json`、retrieval `dataset.json`、expert 语料缺失；仓库仅 README/example；IR/条款/关键指标均 None（阈值 recall@5 .75 / recall@10 .85 / precision@5 .4 / mrr .6 / ndcg .65；条款 recall .8 / 解析 .8 / verdict .85；critical 漏检 ≤.05 / 误 satisfied ≤.02） | 执行 `scripts/v0353_real_tender_acceptance.py --json`；列目录核对；路径核对（`expert_real` 报告路径 vs 实际 `expert_ratings_real`） | 真实语料效果无法验证，关键条款安全未量化 | 保持 BLOCKED，不宣称指标达标；不记 ACCEPTED_RISK | 合成集不外推；关键条款漏检/误判未知 | 产品负责人 + 算法/评测负责人 | 提供合法授权真实语料并授权完整验收 | 阻塞整体结论 |
| R2 | OCR 图像审阅 | PENDING | **CONDITIONAL** | 环境 PASS（5 pass/0/0，tesseract 5.5.0、chi_sim/eng/osd）；准确率 PASS（6 合成图/6 字段/5 识别/召回 .833/3.258s，person_name 林若川→林若咱 0）；DOCX 流程 SHA `0ca2d1e0…e7f2`、残留 []、源 SHA 不变；测试 2 passed、64 passed 1 skipped、66 passed | 执行 `--json` 两脚本；列目录/探针；测试运行；审阅 SHA 与测试文件核对 | 真实图像与 CER/WER 未覆盖；中文人名已知误差 | 记录 CONDITIONAL；保持人工审阅门禁；不记 PASS | 真实扫描件漏检风险，依赖人工复核 | 安全/脱敏负责人 + QA | 是否接受受控合成+人工门禁为临时条件 | 条件项纳入结论 |
| R3 | PDF 最终交付策略 | PENDING | **ACCEPTED_LIMITATION** | `FINAL_FORMATS=('docx',)`、`UNSUPPORTED_FINAL_FORMATS=('pdf',)`、稳定 400；PDF 仅 draft/preview；前端“仅草稿/预览”“最终交付（仅 Word …）”；测试 7+3+6 passed | 源码核对 `bidcraft/final_delivery.py`；前端 `ExportTab.tsx`；测试运行 | 用户期望 PDF final 无法满足 | 固化稳定限制，非 PDF final 实现 | 若业务需 PDF final，须补脱敏 SHA 绑定设计 | 产品负责人 + 交付链路负责人 | 是否正式接受“最终仅 DOCX” | 作为已接受限制记录 |
| R4 | 依赖 / 安全告警 | PENDING/BLOCKED | **BLOCKED** | 11 个 open Dependabot PR（#1,#2,#3,#4,#5,#10,#12,#14,#15,#20,#21）base main；npm audit 0 漏洞、main CI audit green；Dependabot alerts 403 disabled、code/secret scanning 404；#4/#12/#14 report/release-evidence 失败、#5/#10/#15/#21 有失败；uv.lock --check 0；无 SBOM | `npm audit --omit=dev --audit-level=high --json` / 完整；GitHub 安全 API；PR 检查；`uv.lock --check`；锁文件版本核对 | 安全姿态不可完整验证；major 升级未决/部分 CI 红 | 保持 BLOCKED；不合并不更新 PR；不记 ACCEPTED_RISK | 告警不可见可能隐藏漏洞；升级兼容性风险 | 安全/依赖负责人 + 维护负责人 | 启用告警或明确接受依赖风险；逐 PR 决策；是否要 SBOM | 阻塞整体结论 |
| R5 | 独立复审 | PENDING | **OPEN** | 无独立外部复审者身份/报告；作者为 owner/OpenCode 实现 lane；rc2 5 份归档报告为自审链路 | 查证文档作者与归档报告来源；无独立报告即判定 OPEN | 无独立背书，系统性缺陷可能遗漏 | 保持 OPEN（历史 PENDING），缺复审者即 BLOCKED；不把自审当独立 | 多租户/权限/并发/迁移等未独立审查 | 负责人 + 独立复审者 | 任命独立复审者并批准其报告 | 阻塞整体结论 |

## 3. 汇总

- BLOCKED：R1、R4
- CONDITIONAL：R2
- ACCEPTED_LIMITATION：R3
- OPEN：R5
- 无 ACCEPTED_RISK / CLOSED 项；BLOCKED 项均未以“接受风险”方式关闭。

## 4. 通用发布边界（所有报告一致）

- 基线：main `6ff65a03da130b55e83fef38de65611ffd62940a`；pyproject/bidcraft/web 版本均 `0.35.3`；Tag 仅有 `v0.35.0/1/2`（**无 v0.35.3**）。
- 最新 main CI：`50851507012`，push 成功 **18/18 jobs**，时间 `2026-12-21T17:23:43Z`。
- Alembic 单头 `0032_final_deliveries`，32 修订链（32）。
- 归档报告 5 份：`docs/development/v0.35.3/rc2-merge-verification/`（MERGE_VERIFICATION、POST_MERGE_INTEGRATION、PR_FINAL_REVIEW、PR23_ARCHIVE_REVIEW、PR23_FINAL_ARCHIVE）。
- 合并历史：PR22 `aaac2af`（`2026-12-19T15:41:30Z`）、PR23 `4a28e8b`（`2026-12-21T14:55:02Z`）、PR24 `6ff65a0`（`2026-12-21T16:54:44Z`）。
- 本轮仅产出 7 份文档，未改代码/测试/配置，未提交/推送，未创建 Tag/Release/部署。

## 5. 2026-12-23 更新（历史基线保留）

- 上文 §1–§4 为 2026-12-22 初次审查基线（main `6ff65a0`）的历史记录，不覆盖。
- 当前 main 已因 PR #27 合并移动到 `3eb272035b4fedaaaa7cf4a290cb9b06f0331c10`；PR #27 为 Pillow CVE-2026-137940 临时缓解，不改变依赖版本，也不清除 pip-audit 失败。
- 当前 main CI `51357888971` @`3eb2720`：14/18 success，`security (dependency audit)` failure（`pillow 13.0.0 CVE-2026-137940`）、`report` failure 级联、release evidence/decision skipped。
- R4 保持 **BLOCKED**；其余 R1 BLOCKED、R2 CONDITIONAL、R3 ACCEPTED_LIMITATION、R5 OPEN 状态不变；整体发布准入仍 **BLOCKED**。
- 2026-12-23T15:00Z 复核：11 个开放 Dependabot PR 仍 open，Dependabot alerts API 仍 403 disabled。
