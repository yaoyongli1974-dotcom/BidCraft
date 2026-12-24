# 多源文件证据归属真实性修复报告

日期：2026-12-24
基线 main：`b32caa3349c5fbc01938a3b3ea48eab210f907f9`
PR #30 原始 HEAD：`cb47e3d82265433546238d3fbe134f9735379543`
修复分支：`security/v0355-pr30-premerge-hardening`

## 1. 修复前缺陷与复现

- `pipeline.parse_documents()` 将多份源文件文本与页码合并成单一 `raw_text/pages`，
  仅使用单一 `_PARSE_SOURCE_IDENTITY` ContextVar（上传仅设置新文件，重解析/删除未设置）；
- `llm_extract` 基于合并后的 `compact_text` 验证引文，chunk 可跨文件，证据的
  `source_document_id/source_file_hash` 只能记录单一身份或为空；
- `ExtractedField` / `FactItemV032` 未携带 evidence，`save_ledger` 以前按引文匹配任意源文件，
  多源相同引文或跨文件引文会错配来源；
- 复现（修复前）：A 文件“A 项目/100 万”，B 文件“B 项目/200 万”，模型在 A 上下文返回
  B 引文后通过校验，事实值被写成 B，`fact.source_file_id=None`，审计却记为 A 来源。

## 2. 修复内容

### 2.1 每份源文件独立来源上下文与分片边界

- `parse_documents()` 为每份成功加载的源文件构造独立 `documents` 项：
  `source_document_id`、`source_file_hash`（DB checksum；缺失时对实际文件字节 SHA-256）、
  `source_filename`、解析后 `text`、该文件 `pages`、`source_index`。
- `extract_with_llm(..., documents=...)` 保持兼容旧的单文件参数，但多源路径按文件分别建立
  Chunk 与选取片段；Chunk 携带文件身份、源内 chunk 序号与稳定 `chunk_id`
  （`<source_document_id>:chunk-N`）。
- 引文校验仅使用当前 chunk 文本（`_match_key(chunk.text)`），不扩大到合并后的项目全文；
  页码使用所属文件 pages；禁止跨文件相同文字互相替代。
- 任意非空文档缺少 `source_document_id` 或 `source_file_hash` 时 fail-closed：
  不构造/调用模型，返回 `RULES_ONLY` 并记录“源文件身份信息缺失”，`require_llm` 抛策略错误。

### 2.2 证据结构、多来源合并与冲突

每条证据包含：
`source_document_id / source_file_hash / source_filename / source_chunk_id / page_number /
source_quote / field_path / extracted_value / evidence_status / validation_reason /
model_name / prompt_version`。

- 同一字段/清单项来自多个源文件且取值一致：保留主证据，将其他来源追加到
  `supporting_evidence`，不丢失任一文件身份。
- 跨文件同字段不同取值：不静默覆盖，移出正式台账并标记 `manual_review`，审计中该字段原有
  accepted 证据同步改为 `manual_review`。
- 跨文件同名评分项不同分值：移除并转人工复核，不取最大值猜测；同一文件多标段/分阶段
  不同分值允许保留。
- `require_llm` 下跨文件关键冲突返回人工复核状态，不把规则回退字段重新写回正式台账。

### 2.3 持久化与来源校验

- 新增迁移 `0033_parse_evidence_columns`：为 `facts / materials / parameters / scoring_items /
  requirements / risks` 增加 nullable JSON `evidence` 列（SQLite/PostgreSQL 兼容，幂等）。
- `build_ledger()` 复制字段 evidence 并据此设置 source 文件 ID/名称/页码/引文；
  `save_ledger/load_ledger/update_fact` 持久化和读取 evidence；规则事实无 evidence 时保留旧兼容逻辑。
- `_resolve_source_file()` 对带 evidence 的条目严格要求：非空 `source_document_id`、
  精确匹配源文件 `checksum`、引文存在于该源文件文本，否则返回空，不再跨文件按引文兜底。
- 上传、重解析、删除重建统一使用源文件快照（id/checksum/path）；解析后变更或源文件集合变化时
  `persist_parse(expected_sources=...)` 拒绝覆盖（HTTP 409 或 ValueError）。

## 3. 验证

新增 `tests/test_parse_llm_multi_source_evidence.py`（12 项全部通过）覆盖：

- 单文件与多文件证据归属（source id/hash 各自正确）；
- 两文件相同引文保留多来源 supporting evidence 且哈希各自正确；
- 仅在 B 存在的引文在 A 上下文被拒绝，不产生跨文件误匹配；
- 跨文件字段值冲突转人工复核且 accepted 审计清零；
- 跨文件评分项分值冲突移除并转人工复核；
- 缺失 source_document_id / source_file_hash fail-closed，且不调用模型；
- 三文件上传→重解析→删除重建全流程来源一致；删除后旧来源不再出现在台账；
- 解析期间源文件替换、源文件删除、源文件集合变化拒绝旧结果覆盖；
- 文件内容替换后重新解析证据哈希更新，新证据不沿用旧哈希。

新增 `tests/postgres/test_parse_llm_multi_source_evidence_pg.py` 使用真实 PostgreSQL 验证
多源 evidence JSON 持久化与来源一致性（缺 `BIDCRAFT_TEST_PG_URL` 时按既有约定跳过，由 CI
真实 PostgreSQL 作业执行）。

既有回归 98 项目标测试全部通过。

## 4. 数据库兼容性

- 无破坏性迁移；旧记录 `evidence` 为 NULL 时按空 dict 读取，API 兼容旧解析记录；
- 迁移 0033 同时支持 SQLite 与 PostgreSQL，downgrade 删除列；CI 在真实 PostgreSQL 与
  pg-compat 矩阵中验证。
