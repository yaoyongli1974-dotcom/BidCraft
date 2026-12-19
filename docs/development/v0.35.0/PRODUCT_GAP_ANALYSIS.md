# v0.35.0 产品差距分析（对标小晓 AI 标书精灵）

本文件只记录**经源码核对**的差距，不以文件名推测功能是否存在。
每条给出：现状（真实代码位置）、差距、本轮策略（复用/扩展/新建）、结论。

## 1. 暗标智能处理（P0-01）

| 项 | 现状 | 差距 |
| --- | --- | --- |
| DOCX 结构校验 | `documents/validator.py`：标题层级、空段、表格、图片、占位符、核心属性 | 只校验格式，**不做身份信息识别与脱敏** |
| 导出门禁 | `export_gate.py` 拦阻断风险/过期引用/未确认章节 | 无暗标检查门禁 |
| 文档属性 | `export/docx.py` 写入核心属性；`validator._check_core_properties` 仅告警 | 无 author/lastModifiedBy/自定义属性/批注/修订作者清理 |
| 图片 | `ImageAsset` + 图片策略 | 无 Logo 识别/替换/OCR 未检查标记 |

**策略**：新建 `documents/anonymize.py`、`anonymize_rules.py`、`anonymize_report.py`，
在工作副本上流式改写 OOXML（正文/表格/嵌套表格/页眉页脚/文本框/超链接/批注/修订/
隐藏文本/docProps），新增 `anonymization_jobs`、`anonymization_findings`，导出前门禁
接入。**不修改** `validator.py`（职责分离：校验 ≠ 脱敏）。

## 2. 最终交付文件独立质检（P0-02）

| 项 | 现状 | 差距 |
| --- | --- | --- |
| 质量报告 | `evaluation/report.py`：六维评分、硬性风险、不可变快照、finding 结转 | 输入是**项目当前业务状态**，不读取实际交付文件 |
| 导出 | `POST /projects/{ref}/export` 渲染后仅做 DOCX 包完整性 | 无「文件级」复核，导出文件本身没有被检查 |
| 门禁 | `export_gate.py` 三种拦截 | 无最终交付质检状态 |

**策略**：新增交付物实体（artifact + sha256）与文件级规则检查，报告复用
`QualityReport/QualityFinding` 表并新增 artifact 关联列（历史行 NULL 兼容），
门禁扩展状态机 unchecked/checking/passed/needs_fix/blocked/waived。
**不新建**第二套评分引擎：文件级维度作为独立 `source='delivery'` 报告写入同一张表。

## 3. 质检版本差异与整改闭环（P0-03）

| 项 | 现状 | 差距 |
| --- | --- | --- |
| 版本 | `_next_version` 单调递增，历史不可变 | 版本之间无显式关联字段（`previous_report_id`） |
| 问题匹配 | `_finding_keys`（node_id+category+title/fingerprint）结转处置 | 无「新增/已修复/持续/复发/升级/降级」差异视图 |
| 整改 | `update_finding` 支持 handled/ignored/open | 无指派负责人/期限/整改证据上传/重开历史 |

**策略**：在 `evaluation/report.py` 增加版本差异计算（稳定指纹优先，禁止仅按标题），
finding 增加指派与整改字段（走 evidence JSON + 新列），复用 `update_finding` 状态机。

## 4. 多模式 AI 编制（P1-01）

| 项 | 现状 | 差距 |
| --- | --- | --- |
| 大纲模式 | `build_outline(mode=auto|package|scoring|tender-format)` | 缺「快速编制」「定制编制」「历史方案辅助」三类入口 |
| 章节规划 | `chapter_plan.py` 状态机 + 确认门禁 | 无模式说明/需求完整度提示/历史素材引用预览 |
| 前端 | `OutlineTab` 已有 `OUTLINE_MODES` 四模式卡片 | 无模式引导与就绪度提示 |

**策略**：扩展 `build_outline` 与 `OutlineRequest`（**保留**四种既有模式），新增
`GET /projects/{ref}/authoring/modes` 返回模式说明与就绪度；历史素材走既有
RAG + reranker + 可信度分级，引用可追溯，不写入未经核实的当前事实。

## 5. 企业智能模板中心（P1-02）

| 项 | 现状 | 差距 |
| --- | --- | --- |
| 模板 | `Project.is_template` + `/projects/templates` + `duplicate_project` | 无个人/企业范围、元数据、审核发布、版本、使用次数 |
| DOCX 模板 | `documents/template_parser.py` 解析版式/页眉页脚/样式 | 无模板资产管理 |
| 导出模板 | `export/templates.py` 预设 | 与本需求无关，保持不动 |

**策略**：新增 `BidTemplate` / `BidTemplateVersion` 表与 `enterprise/templates.py`；
个人/企业范围严格隔离；平台公共范围只做受控扩展位；实例化复用 `duplicate_project`
并记录来源版本（**不自动改动**已有项目）。

## 6. 企业知识资产复用（P1-03）

| 项 | 现状 | 差距 |
| --- | --- | --- |
| 资产状态 | `knowledge_assets.py`：draft/review/approved/published/rejected/archived + 转移表 | 缺「待审核/已过期」显式口径与过期判定 |
| 资产类型 | `KbDocument.kind` + `structured` 字段 | 未覆盖 10 类投标资产分类 |
| 推荐 | `knowledge.search_local` / `rerank_hybrid`、`enterprise/matching.py` | 无「按评分点/章节/设备参数/项目类型」推荐与引用位置展示 |

**策略**：在既有状态机上扩展（保留原转移），过期由 `valid_to` 与当前时间**实时计算**，
不落库伪造状态；推荐复用 RAG/reranker，输出来源/适用范围/可信度/有效期/引用位置。

## 7. 投标任务协作（P1-04）

| 项 | 现状 | 差距 |
| --- | --- | --- |
| 章节分工 | `ChapterAssignment`（assignee/status/deadline/note） | 无项目级里程碑与阶段门禁 |
| 审批 | `WorkflowRun/Task/Approval` + `routes/approvals.py` | 阶段推进不校验审批/质检/暗标完成情况 |
| 附件 | `SourceFile` 仅招标文件；图片走 `ImageAsset` | 无任务附件与整改记录 |

**策略**：新增 `BidMilestone`、`BidTask`；阶段推进读取**真实业务状态**（审批、质检、
暗标、阻断问题）作为前置条件；附件走项目目录安全存储，删除文件与行一致。

## 8. 经营数据分析（P1-05）

| 项 | 现状 | 差距 |
| --- | --- | --- |
| 指标 | `health.global_metrics`：进程/队列/项目/问题计数 | 无投标结果口径 |
| 结果 | **无任何中标结果表/字段**（已核对 models.py） | 无法计算中标率 |
| 项目画像 | `Project.buyer`、`package`、`meta` | 无行业/地区结构化字段，需从 profile/meta 派生 |

**策略**：新增 `BidOutcome`（中标/未中标/流标/废标 + 失标原因），未录入一律**不推断**；
指标空分母返回 `null` 而非 0%；企业隔离在 SQL 层完成。

## 9. 结论

| 优先级 | 结论 |
| --- | --- |
| P0-01 / P0-02 | 真实缺口，需新建模块（复用校验/导出/门禁骨架） |
| P0-03 | 扩展既有不可变报告与 finding 状态机 |
| P1-01 / P1-02 / P1-03 | 扩展既有生成、模板、知识资产能力 |
| P1-04 / P1-05 | 新建里程碑/任务/结果表，指标读取真实数据 |

本轮**不重复建设**：不新增大纲生成引擎、不新增评分引擎、不新增通知/审批引擎、
不新增知识库存储、不修改既有查重与计费链路。
