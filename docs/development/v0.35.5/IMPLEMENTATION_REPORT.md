# v0.35.5 实施报告

基线 main SHA `b32caa3349c5fbc01938a3b3ea48eab210f907f9`，目标分支 `security/v0355-llm-production-reliability`，不合并 main、不打 tag/release、不部署迁移。

## Stage A
已核验本地/远程 main 一致；实际调用链与缺陷清单见上述设计文档。

## Stage B
重写 `bidcraft/parsing/llm_extract.py`：字段级证据校验、关键数值/评分/资格语义校验、风险分级、统一状态机与审计；`schemas.py` 新增兼容可选 evidence 与评分结构字段；`config.py` 加入默认安全外发授权配置。

## Stage C
`pipeline.py` 增加解析策略上下文、来源快照核对与持久化审计；`api/routes/projects.py` 上传/删除/重解析接收 `parse_policy`，`require_llm` 失败返回 409 且不写正式台账；`SourcesTab.tsx`/`project.ts` 调整为操作前确认与失败后确认再重试。

## Stage D
12 类业务覆盖矩阵、未处理片段/章节/类别覆盖统计、Prompt Injection 输入隔离与严格 JSON 输出边界、默认安全外发授权与错误脱敏。

## Stage E
新增 `tests/test_parse_llm_grounding.py`、`tests/test_tender_llm_evaluation.py` 与 `tests/fixtures/tender_llm/`；执行全量测试与 CI（结果见 TEST_EVIDENCE.md）。

## Stage F
推送独立分支并创建 OPEN PR，等待负责人独立审查与合并授权。
