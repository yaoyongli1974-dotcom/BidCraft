# 变更记录

按版本倒序。对外口径以 `docs/release-notes/` 下对应文件为准；本文件是仓库内的简明索引。

## v0.35.4 (2026-12-24) · 大模型招标解析与规则解析确认

- **招标解析强制经过大模型**：新增 `bidcraft/parsing/llm_extract.py`，解析流程默认调用已配置的对话模型，分片提取并补全事实台账字段、资格/实质性要求、风险、评分项、参数与材料清单；模型输出必须能在原文中找到依据（含引文/字段值溯源校验），模型字段优先、规则抽取兜底；解析 notes 返回调用次数与补全/修正字段数。支持 `BIDCRAFT_PARSE_LLM`（默认开启）、分片字符数/最大片段数/输出 token 配置。
- **模型端点事务外传递**：重解析沿用「短读事务 → 纯解析 → 短写事务」结构，通过 `ContextVar` 传递对话模型端点，不在解析期间持有数据库连接。
- **无模型/规则解析明确确认**：上传、重解析、删除源文件重建在未配置大模型、离线模式、关闭大模型解析或运行时回退规则解析时，前端弹出明确提示并要求用户点击“确认并继续”后才执行；取消则中止操作。`/health` 增加 `parse_llm`，上传/重解析/删除响应增加 `parse_mode`、`llm_used`、`llm` 诊断信息。
- **PDF 安全修复**：修复 pypdf CVE-2026-150312，固定 `pypdf==7.2.0`，增加 PDF 大小/页数/解析超时边界与解析安全测试（详见 `docs/development/v0.35.3/release-readiness/PYPDF_CVE_2026_150312_REMEDIATION_REPORT.md`）。
- **发布门禁常量迁移**：`scripts/validate_release_evidence.py` 与对应测试 fixture 迁移至 v0.35.4（BASE_VERSION=0.35.3）。
- **验证**：ruff、相关后端回归（大模型解析、API、PDF 安全、重解析性能、删除源文件、发布证据校验）、前端 vitest（规则解析确认 6 用例）与 tsc/vite build 通过；版本一致性检查通过。

## v0.35.3 (2026-12-18) · P1 缺陷修复与最终交付证据链闭环

- **P1-01**：0031 迁移 SQLite/PostgreSQL 孤儿数据语义统一（逐外键检查、跳过有孤儿的外键不删数据、`anon_fk_migration_results` 结果可追溯、`PRAGMA foreign_key_check`、异常清理与 PRAGMA 恢复）；新增 SQLite 4 项 + 真实 PG 1 项测试。
- **P1-02**：新增 `bidcraft/final_delivery.py` + `final_deliveries`（迁移 `0032_final_deliveries`）：`purpose=final` 导出走候选→质检→门禁→原子发布，下载字节 == 已质检文件 SHA256，并与 `anonymization.sanitized_sha256` 绑定；`/deliveries` 列表/详情/下载/对账端点；并发唯一约束与失败清理；非 owner 强制 403。
- **P2-01**：HTTP/CLI/MCP 导出 `purpose` 语义统一（draft/preview/final，默认 draft）；CLI `--purpose`，MCP `export_document` 新增 `purpose`；final 共用 `deliver_final`。
- **P2-02**：`tests/test_v035_e2e_acceptance.py` 新增真实 `purpose=final` 成功链、7 类阻断场景与强制豁免审计。
- **附带修复**：人工图片替换后 `apply_sanitization` 必失败（media 短名被误判缺失部件）；`confirm_findings` JSON 快照回写与 apply 复扫 verdict 权威来源；0032 `forced` 列 `sa.false()` 兼容 PG。
- **可靠性**：新增 `scripts/v0353_ocr_environment_check.py`（本机无 Tesseract → BLOCKED 如实报告）、`scripts/v0353_production_soak.py`（实测 10–50MB / 2-4-8 并发 / 故障注入 13/13 通过）、`scripts/v0353_docx_security.py` 与 `tests/test_v0353_docx_security.py`（14 项）。
- **验证**：后端 3267 passed / 19 skipped；真实 PostgreSQL 集成全通过；前端 vitest 524 / tsc / eslint / build 通过；ruff、bandit gate 通过；Alembic 单 head `0032_final_deliveries`。

## v0.35.2 (2026-12-17) · 发布证据门禁迁移

- 发布证据门禁（`scripts/validate_release_evidence.py`）常量自 v0.34.9 迁移至 v0.35.2（BASE_VERSION=0.35.1），修复 main 与专项分支自 v0.34.9 之后所有推送上 `release evidence validation (fail-closed)` 因 `tag v0.34.9 SHA mismatch` 误报失败的既有问题（沿用 a0c2d17 同类迁移惯例）。
- 版本号统一切换 0.35.2：pyproject/`bidcraft.__version__`/web package.json+lock/uv.lock/docker-compose 镜像标签。
- 同步更新 `tests/test_v0344_release_evidence.py` fixture（49 用例通过）。

## v0.35.1 (2026-12-17) · RC1 专项硬化修复

v0.35.0 复审五项缺陷修复与一致性加固（详见 [docs/release-notes/v0.35.1.md](docs/release-notes/v0.35.1.md)）：

- **暗标图片闭环**：图片 OCR/Logo 命中未处理或未替换即阻断通过；新增人工图片替换（格式/大小/伪装校验、关系完整性）；OCR 状态显式化（unchecked/failed/ok/no_text/replaced），未检查不计为通过；扫描/复扫 OCR 口径一致。
- **SHA256 绑定**：交付质检仅关联 `applied` 且 `sanitized_sha256==artifact_sha256` 的暗标任务，取消最近任务兜底；无匹配返回未测量 + DQ-ANONYMIZATION-UNCHECKED；里程碑条件同步收紧。
- **交付语义**：导出 `purpose=draft|preview|final`（默认 draft 兼容历史），final 需交付质检+暗标绑定+里程碑，豁免须权限+理由+审计。
- **真实异步**：scan/scan-ref/apply 支持 `?async=true`（>8MB 强制），202 + jobqueue（租约/fencing/幂等/取消/409 互斥）。
- **模板权限**：平台模板普通用户仅可读 enabled+published（全路径一致）。
- **迁移**：0025 外键与 ORM 对齐，新增 `0031_anonymization_fk_integrity`（幂等补建，孤儿行跳过不删数据），单 head 0031。
- **质检可靠性**：PDF 无文本层 BLOCKING（未测量不虚假通过）；DOCX 补页眉页脚/文本框/嵌套表格。
- **验证**：后端 3229 passed / 19 skipped；PG 1052 passed / 3 skipped；前端 vitest 524、tsc、eslint、build 通过；压测实测 10–54MB 全链路秒级。

## v0.35.0 (2026-12-16) · 产品竞争力提升与差异化能力

对标小晓 AI 标书精灵，打通「解析 → 方案编制 → 商务 → 审核质检 → 暗标 → 交付」闭环；对外说明见 [docs/release-notes/v0.35.0.md](docs/release-notes/v0.35.0.md)。

- **P0-01 暗标智能脱敏**：新增 `bidcraft/documents/anonymize*.py` 与 `bidcraft/anonymization.py`，真实 DOCX 扫描（正文/表格/嵌套表格/页眉页脚/封面/文本框/超链接/图片线索/核心与自定义属性/批注/修订/隐藏文本/people.xml），支持替换/删除/保留复核三种处理、企业/项目自定义词、原文件只读 + 原子脱敏副本 + 二次残留扫描 + 格式校验；OCR 不可用登记为「未检查」；API `/projects/{ref}/anonymization/*`，Job kind `anonymize`。
- **P0-02 最终交付文件独立质检**：新增 `evaluation/delivery_quality.py`，解析真实 DOCX/PDF 字节流产出规则化 finding（rule_id/证据引文/文件 SHA256/页码未知不伪造），文件变更后旧报告与旧豁免失效；`export_gate.py` 接入交付质检门禁，owner/admin 强制导出与豁免写完整审计；API `/projects/{ref}/delivery-quality/*`，Job kind `delivery_qa`。
- **P0-03 质检多版本差异与整改闭环**：新增 `evaluation/version_diff.py`（稳定指纹/位置键匹配，区分新增/修复/持续/重开/升降级/无法对应，可复现 digest）与 `evaluation/remediation.py`（指派/期限/整改证据上传下载/历史/重开留痕/逾期），`quality_reports` 与 `quality_findings` 扩展列；API `/evaluation/reports/diff` 与 finding 整改接口。
- **P1-01 多模式编制**：新增 `quick/scoring-driven/custom/history` 四种入口与 `GET /projects/{ref}/authoring/modes`，复用事实台账、评分覆盖、知识检索、Reranker、章节规划与生成预算。
- **P1-02 企业模板中心**：个人/企业/受控平台模板、版本与比较、启用停用、审核发布、智能匹配与实例化；迁移 0027。
- **P1-03 知识资产复用**：10 类资产、生命周期（过期派生不落库）、按评分点/章节/设备/案例推荐（`reference_only`）与可追溯材料包。
- **P1-04 里程碑与任务**：10 个默认投标阶段、前置条件校验、回退原因审计、任务/附件/整改记录与乐观锁；迁移 0028。
- **P1-05 经营分析**：企业投标统计（未录入不推断）、行业/地区/类型/客户/时间分布、效率分析、项目投标结果登记；迁移 0029。
- **数据库迁移**：新增 Alembic `0025_anonymization`、`0026_delivery_quality`、`0027_template_center`、`0028_bid_workflow`、`0029_bid_outcomes`、`0030_quality_remediation`（单 head `0030_quality_remediation`）。
- **前端**：ExportTab 暗标入口、QualityTab 交付质检/版本比较/整改面板、OutlineTab 多模式入口、EnterpriseTab 模板中心、CollabTab 里程碑任务、OverviewTab 经营分析面板及 4 个新测试文件。
- **验证**：后端全量 pytest 3199 passed / 19 skipped（PostgreSQL opt-in 缺本地服务）；新增专项 20 文件 139 用例；ruff 通过；迁移单 head 与回环测试通过；前端 vitest 75 文件 521 用例、tsc、eslint、vite build 通过。详见 `docs/development/v0.35.0/FINAL_ACCEPTANCE_REPORT.md`。

## v0.34.9 — 修复 (2026-12-12)

大纲字数、静态缓存与上传上限收口（v0.34.9 发布后修复，不单独发版）：

- `OutlineRequest.words` 改为可选（`int | None`）：缺省沿用规则包默认篇幅，显式传值按总字数等比缩放各章目标字数（保留相对权重，单章夹在 100–50000）；`build_outline` 的 `total_words` 同步改为可空，`scoring` 模式缺省 30000，其余模式仅在显式给定字数时缩放。
- 生成完成消息按当前大纲中实际有正文的章节统计章数，`result["written"]` 取回填后的真实章节列表，修正续跑场景下只统计本次写入章节的偏差。
- `index.html` 以 `Cache-Control: no-cache` 回源，避免重新部署后浏览器继续加载旧 bundle（例如旧版「源文件只读」界面）。
- 默认注册赠送积分 5 → 20（`schemas.BillingSettingsPayload` 与 `config.signup_credits` 同步）。
- `deploy/nginx.conf.example` 增加 `client_max_body_size 60m`，确保应用层 50MB 招标文件上限生效，而不是反代先返回 HTML 413。
- 新增 `tests/test_fix_outline_words.py`。

## v0.34.9 (2026-12-03) · 资质证书 OCR 与共享证据

资质证书 OCR 自动填表、证书重复硬拦截与企业共享证书证据写权限调整，对外说明见 [docs/release-notes/v0.34.9.md](docs/release-notes/v0.34.9.md)。

- 新增 `POST /my/certificates/recognize`（multipart `file` + `target=qualification|personnel`），图片 OCR / PDF 文本（含扫描页 OCR）→ 规则抽取 →（可选）LLM 校正，只返回草稿不写库。
- 人员证书新增结构化字段与扫描件（`cert_name`/`issuer`/`valid_from`/`valid_to`/`evidence`）与 `/my/personnel/{id}/evidence` 上传/下载/删除。
- 资质/人员创建或更新判重，命中 409（附 `duplicate_id` 与原因）；证据文件按 SHA-256 判重。
- 企业共享证书证据允许企业成员上传/查看/删除（私有记录仍仅本人可见，共享资产元数据修改仍限创建者）。
- 新增迁移 `0024_personnel_cert_fields`，Alembic 单 head 上移；OCR 依赖沿用镜像内 tesseract 与 poppler。

## v0.34.8 (2026-11-30)

Reranker 真实推理闭环与异常分数安全隔离：新增专用推理探针 `POST /admin/models/{id}/rerank-probe`（真实 query + 两篇文档，校验结构/候选数/index/分数区间/排序方向，不含凭据或文档正文）；严格拒绝 NaN/Inf/非数值/越界或重复 index/缺失候选/非法响应，任何异常整批回退算法排序并保留算法分与模型分；长文本按 Unicode 字符与请求字节预算截断、分批、限并发、分离连接/读取超时；诊断固定九字段与稳定回退原因；新增可重复的 A/B/C 三模式对比脚本，缺真实语料/独立重排端点时明确 `NOT VERIFIED`。详见 `docs/release-notes/v0.34.8.md` 与 `docs/development/BIDCRAFT_V0348_RERANK_INFERENCE_HARDENING_REPORT.md`。

## v0.34.7 (2026-11-30)

知识库检索新增可选的模型级重排（rerank）作为第二级：管理端可配置/测试 `rerank` 模型，检索先在原有算法级重排（混合召回 + RRF + 新鲜度/就绪度）之上扩大候选集，再调用 `POST {Base URL}/rerank` 按 query 相关性精排并截断；模型分记为 `rerank_score`，算法分保留在 `score_components.algo_rerank`。未配置、离线、调用失败或响应异常一律回退算法排序，不阻断生成。`BIDCRAFT_KB_RERANK` / `_CANDIDATES` / `_TOP_N` 控制开关、候选数与保留条数；新增 11 个测试，知识库/管理端回归、Ruff、前端 lint/test/build 均通过。详见 `docs/release-notes/v0.34.7.md`。

## v0.34.6 (2026-11-30)

发布门禁真实性与最终决策原子性专项：真实 GitHub Actions Run / Workflow / Job / Artifact 身份闭环（只读 API，失败即 Fail-closed）；Manifest、决策文档与验证报告通过单一权威指针与版本化证据目录原子提交，崩溃/中断可恢复；补齐云端与故障注入验收。验证结果见 `docs/development/rc/v0.34.5/`，权威 CI Run 见发布证据。

## v0.34.5 (2026-11-30)

发布门禁专项加固：发布决策改为两阶段原子提交（临时文件 + fsync + `os.replace`），二次校验或提交失败一律 FAIL / INCOMPLETE，绝不遗留旧 PASS；新增 GitHub Actions Run / Job / Artifact / Commit 真实身份校验，API 不可用或证据缺失时 fail-closed；新增故障注入测试证明失败不误放行。验证结果见 `docs/development/rc/v0.34.5/`。本版本发布门禁已通过真实云端 CI 验证。

## v0.34.4 (2026-11-30)

第五轮持久化可靠性专项改造：对账失败退避状态落库并支持重启/多 Worker 恢复；SQLite 扫描租约原子抢占、Token/Generation fencing 与过期回收；告警 durable Outbox、稳定 Event ID、HMAC 签名与人工重放审计；告警历史安全归档；发布证据自动一致性校验（fail-closed）；长时运行故障注入与管理员诊断 API。验证结果见 `docs/development/rc/v0.34.4/`。本版本发布门禁未通过（PG/云端 CI 证据缺失），不得打 tag 或部署。

## v0.34.3 (2026-11-29)

第四轮资金统计真实性、数据库异常精确分类、无饥饿扫描、告警分布式状态与 PostgreSQL 16/17 恢复矩阵专项整改：对账统计严格来自已提交账变（dry-run 只计 would_reconcile）；IntegrityError 仅在交易号归属证据确凿时分类为冲突；持久化 keyset 扫描游标替代固定候选池；告警状态与通知租约落库并支持多 Worker；新增 PG16/17 四组兼容矩阵与 CI 必需 Job。验证结果见 `docs/development/rc/v0.34.3/`。

## v0.34.2 (2026-11-29)

第三轮可靠性边界专项整改：CI 质量门禁改为 fail-closed（PASS/FAIL/INCOMPLETE，required Job 与 JUnit 数据完整性参与最终判定）；备份恢复 ZIP 安全解压（路径穿越/符号链接/特殊文件/重复与冲突/资源限制/Manifest 与 SHA256 双重校验）；支付主动对账交易号冲突隔离与单笔 SAVEPOINT 异常隔离；Metrics 固定内存 Histogram 与动态标签基数防护；告警指纹、去重、恢复通知与 Webhook 故障隔离；对账公平扫描与退避；真实 PostgreSQL 恢复演练。验证结果见 `docs/development/rc/v0.34.2/`。

## v0.34.1 (2026-11-29)

第二轮生产商业化最终质量门禁专项收口，对外说明见 [docs/release-notes/v0.34.1.md](docs/release-notes/v0.34.1.md)。

- 支付回调重复交易号返回业务 409，资金故障注入覆盖入账/退款失败回滚。
- 新增微信支付主动对账（A–F 状态、dry-run、admin RBAC、CLI）与只读账务对账报告（JSON + Markdown）。
- 补迁移兼容矩阵（SQLite/PG、空库/历史数据/往返/重复交易号 fail-closed）。
- 真实恢复演练纳入 CI 强制门禁；安全审计完整性加固；AI 用量以 append-only JobEvent 持久化且失败隔离。
- 新增 Prometheus 文本指标端点与可配置告警通道；CI 自动生成 `CI_REPORT.md`。
- 验证结果以 `docs/development/rc/v0.34.1/` 各阶段报告与最终验收报告为准。

## v0.34.0 (2026-11-28)

商业化安全、账务一致性与生产可靠性专项收口，对外说明见 [docs/release-notes/v0.34.0.md](docs/release-notes/v0.34.0.md)。

- 微信支付回调强校验、1 MiB 限流、非 SUCCESS 安全 ACK、mock-pay 防误用。
- `mark_paid` / `redeem` 条件 UPDATE 原子抢占；迁移 0017 交易号部分唯一索引。
- 任务失败先抢状态再退款、requeue 租约恢复、退款加锁顺序统一与有界补偿。
- 审批链并发条件快照、同步生成逐章围栏。
- 上传原子落盘、magic byte + sha256（迁移 0018）、证据移交/注销清理、资金与配置审计补齐。
- 备份一致性哈希、前端终态轮询闭环、CI 新增 PG 并发与 readiness 门禁。
- 验证结果以发版说明与 `docs/development/rc/v0.34.0/` 最终验收报告为准。

## v0.33.2 (2026-11-28)

本地工作流实战收口，对外说明见 [docs/release-notes/v0.33.2.md](docs/release-notes/v0.33.2.md)。

- 章节规划批量生成/确认、auto 模式失效规划重建、评分项 UUID 重建不再误判废。
- 新增迁移 0016：事实来源类型与用户补充依据；招标原文仍强制真实来源证据，来源变化向下游留痕并判废旧规划。
- 含报价清单识别单价/合价并落库；正文页新增单章与全书一键复核流转；新增章节编辑锁 GET 路由。
- 评分/材料台账噪声过滤与去重；SVG 结构化提示词、真实栅格化 DOCX 配图与标题层级钳制；Bandit 精确收口。
- 本地测试环境持久化、pg-start 自动安装、pg-test 参数隔离、model-on/model-off 与品牌口径更新。
- 本地全量回归 2426 passed / 1008 skipped / 1 warning；Web 67 files / 487 tests；最终代码 CI Run 46041126406 9/9 success。

## v0.33.1 (2026-11-26)

基于最新 main 的专项审查、质量修复、实战验证与产品升级收口，对外说明见 [docs/release-notes/v0.33.1.md](docs/release-notes/v0.33.1.md)。

- Phase 0–2：建立基线与架构/文件映射；所有审批链补 `approval_explain`，`vector_ready` 只统计可发布 chunk；真实件/qrels/专家评分固化为 CI 非门禁 DATA BLOCKED。
- Phase 3–4：长文档跨章索引保真、合成 DOCX 大文档验证；工具结果嵌套 JSON 脱敏、企业 KB 显式授权、KB 与 experience-policy 审计增强。
- Phase 5–7：隔离 PostgreSQL 1022 passed / 17 PG migration passed；275 routes / 94 schemas 契约闭环；Web 58 files / 454 tests。
- 本地全量回归 2379 passed / 1008 skipped / 1 warning；最终代码 CI Run 45857536123 9/9 success；无新增迁移、无测试删除、历史迁移零改动。
- 真实模型、真实招标件/标注/评分、生产 PG/PgBouncer 与生产部署仍 NOT VERIFIED；结论为 CONDITIONAL PASS / CONDITIONAL GO。

## v0.33.0 (2026-11-26)

AI 可靠性与实战效果专项改造 RC-01～RC-13 收口，对外说明见 [docs/release-notes/v0.33.0.md](docs/release-notes/v0.33.0.md)。

- 工具结果严格验证、Agent 工具脱敏/预算/审计关联；章节规划依赖失效判废、知识资产生命周期收紧。
- 生成退款单一归属、失败 fencing、心跳三振与 PG SKIP LOCKED；真实 PostgreSQL 迁移往返与并发 119 passed。
- 检索基准、专家校准、经验治理、审批规则解释、真实件 E2E 数据门禁与过程指标“未测量”口径。
- 新增 1 条经验撤销路由与 1 个请求模型；路由 275、Pydantic 模型 94；历史迁移与 Alembic head 不变。
- 本地全量回归 2364 passed / 1008 skipped / 1 warning；Web 58 files / 451 tests；ruff/diff-check/版本一致性通过。
- 真实招标件、qrels/专家评分、真实模型与生产 PG/部署仍未验证，按 PARTIAL / NOT VERIFIED 处理。

## v0.32.2 (2026-11-26)

首个 v0.32.x 正式版本，合并 v0.32.0 AI 技术标引擎三段工作与 v0.32.1 审批规则、v0.32.2 质量概览前端。对外说明见 [docs/release-notes/v0.32.2.md](docs/release-notes/v0.32.2.md)。

- 章节规划、知识资产、RRF 混合检索、Agent 工具、经验/事实治理、质量评估全链路闭环；新增 Alembic 0013–0015，API 路由 274、Pydantic 请求模型 93。
- 报价审批链支持字符串/数值 AND 规则、报价摘要字段、前端配置与真实 DB 集成验证；项目 PATCH 回显规则，未知上下文保守命中。
- 质量评估中心接入跨版本评估概览，真实展示分数/等级/结论，未测量项不伪造 0 分。
- 最终本地全量回归 2270 passed / 888 skipped / 1 warning；Web 57 files / 434 tests，typecheck/lint/build 通过；CI Run 45760674741 9/9 success。
- 版本 0.32.2 同步后端/pyproject/uv.lock/Web/package-lock/部署清单；未推送 main、tag 或 Release 前本条目仅为待发版口径。

## v0.32.1 (2026-11-26)

报价审批链补充可选规则命中条件，对外说明见 [docs/release-notes/v0.32.1.md](docs/release-notes/v0.32.1.md)，实施与验证证据见 `docs/development/v0.32.1/01_APPROVAL_RULES_REPORT.md`。

- 审批阶段可附加最多 20 条 AND 规则，字段覆盖金额、包件、币种以及报价摘要的清单行数/已报价数/未报价数/匹配率；非法规则丢弃，未知上下文保守命中。
- 规则真实参与 `version_payload`、`review_version`、`pending_for_user` 的生效级计算；审批记录仍写原链索引，商务标审批沿用旧三字段上下文。
- 管理端审批链弹窗支持规则配置与生效级预览；前端与后端白名单/归一化口径一致。
- 无新表、新列或历史迁移改动；API 路由与 Pydantic 模型数量不变。
- 定点验证：后端 65 passed / 1 warning，Web 57 files / 433 tests；最终全量 2270 passed / 888 skipped / 1 warning，CI Run 45745752192 9/9 success。

## v0.32.0 (2026-11-26)

AI 技术标编制引擎升级：章节规划、知识资产、混合检索、Agent 工具、经验/事实治理与质量评估闭环。对外说明见 [docs/release-notes/v0.32.0.md](docs/release-notes/v0.32.0.md)，逐阶段证据见 `docs/development/ai-engine/v0.32.0/`。

- 新增可版本化、可确认、可追溯的章节规划（Alembic `0013_chapter_planning`）；评分点/需求/事实/知识/章节 ID 一律真实校验，规划状态进入生成门禁与 prompt；新增 7 条规划路由。
- 知识资产结构化提炼、审核发布状态机、块级溯源与同库重复候选（Alembic `0014_kb_asset_metadata`）；管理端与企业端各 5 条资产路由，legacy NULL 保持既有检索行为。
- RRF 混合重排与 Passage 块级溯源，可信分级/降级与未知信号保留 null；项目侧新增只读检索预览。
- Agent 工具循环复用唯一 MCP/registry 工具系统，服务端工具策略、权限校验、真实执行与审计；`AgentOutput.tool_calls` 固定 8 键轨迹；新增工具目录路由。
- 经验只读回流（ADVISORY 建议，不自动入库）与事实确认治理（Alembic `0015_fact_confirmation`）：服务端盖章确认人/时间、来源回写、覆盖保护与失效联动。
- 质量评估改用真实引擎证据，零分母 `measured=false`；新增报告导出与跨项目汇总；风险否决与导出门禁未削弱。
- 版本 0.32.0 同步后端/pyproject/uv.lock/Web/package-lock/部署清单；API 路由 252→274、Pydantic 请求模型 91→93；Alembic 单 head `0015_fact_confirmation`，0001-0012 零改动。
- 本地 SQLite 全量 2257 passed / 886 skipped / 1 warning；Web 57 files / 431 tests，typecheck/lint/build 通过；真实 PG 迁移往返通过，远端 CI Run 45732364770 9/9 success。

## v0.31.3 (2026-11-25)

生产上线前最后验收与风险收口，对外说明见 [docs/release-notes/v0.31.3.md](docs/release-notes/v0.31.3.md)，逐阶段证据与四类结论见 `docs/development/BIDCRAFT_V0313_*.md`。

- 真实 PostgreSQL 16.2 复现并修复 `refund_claimed == 0` 在 BOOLEAN 列上的退款失败；100 轮 Reaper/心跳与终态竞争、50 轮退款/对账竞争全部通过。
- 8 类 Worker 真实 PG 运行时矩阵、导出归档失败清理、图片/知识副作用边界与迁移/权限/IDOR 验证完成。
- CI 纳入全部 `tests/postgres/**`（tests≥900、skipped=0），安全门禁改为强制，容器健康检查与 compose 环境变量透传补齐。
- 本地 SQLite 2125 passed / 18 skipped；真实 PG 901 passed / 1 skipped；历史迁移零改动，无测试删除。

## v0.31.2 (2026-11-25)

并发可靠性验证与残余风险专项收官，对外说明见 [docs/release-notes/v0.31.2.md](docs/release-notes/v0.31.2.md)，逐阶段证据与最终验收矩阵见 `docs/development/BIDCRAFT_V0312_*.md`。

- `commit_fenced_result` 禁止 NULL / 过期租约提交终态；Reaper 与章节写入升级为真实多线程 / 独立 Session / 条件 UPDATE 证据（100 轮 × 多场景）。
- GenerationLease + Job claim 双重 fencing 在单一短事务内提交章节，重复写入幂等；8 类 Worker 补状态守卫，取消任务不再被复活。
- 账务 6 场景 × 50 轮真实并发验证金额守恒；并发失败唯一终态、退款领取失败可重试。
- 质量指标新增 coverage / samples / mismatches 明细，旧比率口径不变；真实件样本仍保持「未测量」。
- 后端全量 2125 passed / 18 skipped，前端 39 files / 320 tests；历史迁移零改动，无测试删除。

## v0.31.1 (2026-11-24)

并发可靠性热修复，对外说明见 [docs/release-notes/v0.31.1.md](docs/release-notes/v0.31.1.md)，逐阶段证据见 `docs/development/BIDCRAFT_V0311_*.md`。

- 修复生成租约心跳调用缺陷，续租走独立事务并在失效/连续失败时中止 worker 与同步生成。
- Reaper 重试上限处使用扫描时点租约判定，100 轮竞争不误杀活跃任务；过期生成租约统一清理。
- 章节级 fencing 短事务写入：旧 worker 不能写正文或记完成账；动态矩阵覆盖全部 8 类 runner。
- 账务终态幂等修复与四类竞争场景回归；判定一致率支持真实应答文本，未标注时明示未测量。

## v0.31.0 (2026-11-24)

并发可靠性、账务一致性与真实投标质量治理专项收官，对外说明见 [docs/release-notes/v0.31.0.md](docs/release-notes/v0.31.0.md)，逐阶段证据与最终验收矩阵见 `docs/development/BIDCRAFT_V031_*.md`。

- Worker 终态写入全部改为事务级 fencing（`commit_fenced_result` / `finalize_job_result`），Reaper 条件迁移与中止检查点覆盖 8 类任务。
- 账务新增异步生成 marker、done_steps 退款归因、付款账号兜底与同项目生成互斥租约（Alembic `0012_generation_lease`）；冲突返回 409，历史迁移未改。
- 真实招标文件数据集契约框架与未测量口径落地；质量报告摘要与前端统一展示过程/真实件六项指标。
- 备份恢复手册与演练检查补齐；本地后端 1669 passed / 18 skipped，前端 39 files / 320 tests。

## v0.30.0 (2026-11-24)

十阶段质量治理收官，对外说明见 [docs/release-notes/v0.30.0.md](docs/release-notes/v0.30.0.md)，逐阶段证据与最终验收矩阵见 `docs/development/BIDCRAFT_V030_*.md`。

- CI 拆分为 lint/tests/web/PG/DOCX/Docker/安全共 9 个 job，真实 PG 数据边界与并发压测、CJK 严格渲染门禁、JUnit 报告与失败摘要；字体与 gitleaks 误报按精确方式修复，不放宽门禁。
- 依赖安全：Vite 8 / Vitest 5 / Router 7 等已评估升级，npm audit 14→0；Bandit 全树扫描 + 按文件行号的精确豁免。
- 账务与任务队列：新增 Alembic `0011_stage3_accounting`；同步生成心跳、按已写章节差额退款、DB 条件认领、fence 清除与 worker 幂等/中止检查点。
- DOCX 表格分类与资源上限；4 个合成回归 fixture + 值/表格/材料基线门禁；质量指标入库、`judge_for_project` N+1 消除。
- 前端查重契约与统计口径修复、跨项目工作流审批入口、KB 文档/检索预览；统一任务日志字段与 10 项全局指标，新增 `/health/live`、`/health/ready`。
- 容器内置 pg_dump、健康检查与 CPU/PID/cap 加固（不加 env_file），CI 增加镜像构建与 Alembic preflight。
- 后端 1620 passed / 16 skipped；前端 39 files / 319 tests；远端 CI 9/9 成功。

## v0.29.0 (2026-11-24)

对标易标专项改造（八批）收官，对外说明见 [docs/release-notes/v0.29.0.md](docs/release-notes/v0.29.0.md)，逐批证据见 [docs/development/BIDCRAFT_YIBIAO_REFACTOR_REPORT.md](docs/development/BIDCRAFT_YIBIAO_REFACTOR_REPORT.md)。

- 新增 Alembic `0010_batch1_billing_reliability`：失败终态幂等退款、条件占claim、TTL 活跃性、付款账号与历史 owner 回填；历史迁移未改。
- 判定引擎修复业绩时间窗继承、`和/与/及` 拆分与参数数值比较；API verdict 与 /check 同口径，证据节点化与可追溯字段补齐。
- 生成链路：台账比例截断、prompt token 预算、评分点段级绑定、失败/短章恢复、大纲 upsert 与评分去重。
- DOCX 专业渲染器接入导出；包完整性校验、确定性字节、字体/超链接、商务标模板与强制门禁；CLI/MCP 渠道对齐。
- 商务标多包件与共享资产、报价删除保护/冻结币种、多包件评估；知识库生命周期过滤与页码来源追踪、异步相似度；Agent 活跃时钟预算与评估幂等；前端代理与契约测试。
- 后端 1499 passed / 14 skipped；前端 35 files / 288 tests；ruff 全绿。

## v0.28.1 (2026-11-23)

v0.28.0 之后的第二轮质量加固与运维补齐，对外说明见 [docs/release-notes/v0.28.1.md](docs/release-notes/v0.28.1.md)。

- 新增 Alembic `0009_v028_schema_parity`，补齐插件/需求列与 `jobs.owner_id` 索引回填、pending_charges 表；PG 旧 schema 升级路径有 opt-in 测试。
- 扣费对账闭环：TTL 配置、周期扫描与 `bidcraft reconcile-charges` CLI；VIP 非整除退款精度修正。
- 审批通过真正续跑工作流、同步评估返回完整 findings；限流 TTL+LRU、CSRF 代理配置、备份哈希清单与恢复演练、nginx 限流示例。
- 前端 6 个真实全局指标键与状态中文映射、插件 scope 往返、导出模板 UI；新 CLI/环境变量与文档同步。
- 后端 1361 passed / 13 skipped；前端 33 files / 282 tests；ruff 全绿。

## v0.28.0 (2026-11-23)

v0.27.0 之后的能力收口与质量加固，对外说明见 [docs/release-notes/v0.28.0.md](docs/release-notes/v0.28.0.md)。

- 真实件基线工具（指纹核对/基线目录/CLI）与实质性条款同义/财务大写数字容错。
- 插件出站地址防护、scope 归属隔离、审计归属与可选 Ed25519 签名验签。
- 评估异步 `run-async`、商务完整性联动与可选送审硬门禁；历史报告 findings 按需加载。
- 可选 LLM 语义匹配器（`BIDCRAFT_VERDICT_LLM=1`），带缓存、预算与自动回退。
- 三方分析的全量遗留问题修复（性能/安全/产品文档）；新增 Alembic `0008_job_queue_indexes`。
- 后端 1323 passed / 11 skipped；前端 30 files / 262 tests；ruff 全绿。

## v0.27.0 (2026-11-23)

对标易标第四批（收官）：投标质量评估中心（evaluation 模块：六维评分/硬性风险一票否决/四类覆盖聚合/风险摘要/不可变报告快照 + finding 人工处置）。新增 Alembic `0007_yibiao_batch4`（2 表，downgrade 可执行）。前端新增质量评估 tab。

本版同时收口三批已落地能力的文档口径与前端可用性：企业知识库 2.0（企业/成员、增量索引、共享资质与业绩）、商务标自动编制（approved 报价汇编 + 可选完整性硬门禁）、多维查重（文本/结构/语义/图片，含可选 LLM 语义匹配器）、Agent 编排（标准/全流程/投标三种类型、审批四眼原则：提交人不得自审、超管可代审）、章节协作（锁/修订/分工）与质量评估中心（同步与 `run-async` 双入口、历史报告按需加载 findings、处置意见与处置人留痕、可重新打开）。`.bidplugin` 支持 Ed25519 签名验签；管理端新增「运行状态」页读取完整 `/admin/health` 并展示运营指标口径，计费页可在界面开具/驳回发票。API 路由模块现为 18 个，`uv.lock` 锁定 80 个包。

验证：后端 1300+ passed / 前端 262 tests（typecheck 通过）；新增 `tests/test_ux_fix_approval.py` 锁定审批四眼原则。

## v0.26.0 (2026-11-22)

对标易标第三批：AI Agent 编排（注册表/DAG 工作流/编排器/人工审批闸门，复用任务队列与 fencing，审批不占 Job 租约；ModelClient.complete_with_tools）+ 项目协作与版本管理（章节编辑锁、修订历史与 diff/恢复、章节分工）。新增 Alembic `0006_yibiao_batch3`（6 表，downgrade 可执行）。前端新增 Agent 编排 tab 与章节协作入口。后端 1209 passed / 前端 232 tests。

## v0.25.0 (2026-11-22)

对标易标第二批：企业知识库 2.0（企业/成员、KbDocument 增量索引、企业共享资质/人员/业绩）、商务标自动编制（确定性汇编、approved 报价口径、复用审批链、XLSX/DOCX 导出）、多维查重（文本/结构/语义/图片四维、报告命中落库与复核）。新增 Alembic `0005_yibiao_batch2`（6 表 + 可空列，downgrade 可执行）。前端新增企业/商务/查重三 tab。后端 1178 passed / 前端 224 tests。

## v0.24.0 (2026-11-22)

对标易标专项改造第一批：修复 PDF 导出漏传模板、needs 死字段、全局知识库被排除三个确定性缺陷；新增只读评分覆盖矩阵（后端端点 + 前端区块）；新增 DOCX 专业文档引擎（Document IR / 模板解析 / 渲染 / 导出后校验）。无数据库结构变更。验证 1110 pytest / 195 web。

## v0.23.0 (2026-11-22)

判定引擎边界加固（R16–R21，任务书驱动）。

- R16 复合条款拆分后携带完整原始要求做项目类型过滤，无关项目不计有效业绩。
- R17 年份精度起始/截止边界转人工复核，月精度不臆造日期，日精度按真实日历比较。
- R18 正文修改使确认失效时，用 append-only 审计保留完整判定与人工确认快照（含正文 revision/哈希/操作人），同事务回滚。
- R19 业绩证据增加项目身份（合同编号/归一化名/客户）与来源状态，冲突转人工、缺失不伪造。
- R20 判定回归集 16→26 条（含时间窗/类型样本），新增 FAR/FRR/四态准确率/复核率/关联错误数指标。
- R21 单位与主体关联边界测试（元/万元、主备链路、多主体无标点、source_span 定位）。
- 无 DB 变更、无 API 结构变化。后端 1076 passed / 8 skipped，web 191 tests，PG 8/8，Docker 0。

## v0.22.0 (2026-11-22)

判定引擎可靠性、日期精度、证据关联与质量回归（R08–R15，任务书驱动）。

- R08 复合条款不再绕过业绩截止日期校验：统一判定逻辑下沉到每个原子。
- R09 拆分歧义识别：连接词出现≠歧义，转折词才转人工；共享主体不机械拆分。
- R10 业绩证据归属：PerformanceEvidence 结构、项目名/类型匹配、同项目去重、日期类型区分。
- R11 约束主体局部定位：标点+连接词双边界，主备链路归因。
- R12 日期精度与日历边界：year/month/day 不臆造、日历月回退、闰年/月末/边界转人工。
- R13 单位规则回归：补单位登记、中文「两」、浮点容差、注册表自检。
- R14 判定质量回归体系：16 条样本 + 混淆矩阵 + FAR=0.0，纳入 CI。
- R15 导出审计闭环：正文修改使已确认条款失效，全导出路径统一门禁。
- 验证：1028 passed / 8 skipped；前端 191 tests；PG 集成 8/8；Docker build 通过。

## v0.21.0 (2026-11-22)

判定引擎深度改造（R01–R07，任务书驱动）。

- R01 复合条款原子拆分闭环：连接词拆分 + 原子独立判定 + 歧义进入 judge 最终判定，杜绝「一个原子满足即整条满足」。
- R02 多约束主体关联：每条约束按局部子句独立推断 family，禁止不同指标相互替代。
- R03 业绩时间窗按招标截止日期（事实台账 + meta）实际校验，逐项计算、过期不计、缺日期转人工复核。
- R04 单位提取完整性：方向正则复用完整单位表 + 二进制容量单位，禁止跨量纲比较。
- R05 requirements API 消除 N+1：ProjectRequirementContext 单请求共享大纲与 node_map。
- R06 CI 严格 npm ci + 真实 PostgreSQL service container 集成 job（禁止静默跳过）。
- R07 export.force 审计移到门禁之后（失败不留成功审计）；★ 最终确认权限收紧到 owner/admin。

验证：979 passed / 8 skipped，web lint/test/build 全绿，PG 集成 8/8，docker build exit 0。

## v0.20.1 (2026-11-22)

T01–T08 任务书改造（可靠性 / 可重复性收尾）。

- T01 导出门禁验收：★ 未确认阻止导出、强制导出独立权限（editor 403）+ 原因必填 + 完整审计，人工确认后 SUB 阻断消失。
- T02 单位判断改三态 `unit_relation()`（compatible/incompatible/unknown），新增存储容量量纲，禁止跨量纲比较，单位缺失转人工复核。
- T03 `split_atoms()` 保留原文/编号/归属映射，连接词歧义标记，支持转人工复核。
- T04 `_evaluate_one()` 多候选按主体关联归因，冲突转 `unclear`，不再取第一个/最大值。
- T05 时间窗与业绩对象/完成日期关联，缺日期转人工复核，一处短窗不否定全部业绩。
- T06 `/requirements` 单请求内大纲预加载共享，消除 N+1，请求间隔离、更新后失效。
- T07 PG 迁移咨询锁获取失败改为阻止迁移（fail-closed），不再降级文件锁。
- T08 Dockerfile 改严格 `npm ci`；对齐 package-lock 版本；Docker 构建通过。

验证：946 passed / 8 skipped，web lint/test/build 全绿，docker build exit 0。

## v0.20.0 (2026-11-22)

两个 P0：复核按重要性分级（★ 未确认不得交付、独立授权 + 审计）；单位量纲比较（禁止跨量纲）。931 passed。

## v0.19.0 (2026-11-22)

实质性条款五层判定引擎：四态结论 + 逐层证据 + 可插拔语义层。924 passed。

## v0.18.0

实质性条款约束比较：数值/等级/否定逐条判定，约束否决优先于语义相似。908 passed。

## v0.17.0

PostgreSQL 双后端支持：方言分派、咨询锁、pg_dump 备份、外键删除收口。879 passed。

更早版本见 `docs/release-notes/`（v0.4.8 – v0.16.0）。
