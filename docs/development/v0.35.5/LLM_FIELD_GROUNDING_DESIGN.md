# 字段级证据校验设计（v0.35.5）

## 实际调用链
`POST /projects/{ref}/sources` → `pipeline.add_source` → `pipeline.parse_project` → `pipeline.parse_documents` → `extract()`（规则）+ `llm_extract.extract_with_llm()` → `merge_extraction()` → `ledger.build_ledger()` → `pipeline.persist_parse()`；`DELETE /projects/{ref}/sources/{id}`、`POST /projects/{ref}/parse` 同链路重建。

## 证据结构
Schemas 增加可选 `evidence: dict[str, Any]`（默认空，兼容旧记录/API），统一键：
`source_document_id`、`source_file_hash`、`source_chunk_id`、`page_number`、`source_quote`、`field_path`、`extracted_value`、`evidence_status`、`validation_reason`、`model_name`、`prompt_version`（`tender_parse_llm_v2`）。
审计信息记录于 `pipeline.info["llm_audit"]` 与 `Project.meta["last_parse"]`，不新增数据库迁移、不复制整份招标正文。

## 校验逻辑
1. 引文必须独立存在于原文折叠文本（NFKC/小写/仅字母数字汉字）。
2. 字段值必须能由引文独立支持；关键数值（金额、日期、评分、工期、数量）逐个核对数值集合，拒绝“引文真、取值假”。
3. 评分项要求分值出现在同一引文子句中并与评分名称关联；分项、区间、加分、扣分均需数值依据；不做 sum=100 的粗暴假设。
4. 资格/实质性/风险/参数/材料检查否定、例外、适用主体和标段范围，拒绝丢失否定或主体错位项。
5. 风险分级：critical（金额/日期/资格/实质性/废标/评分）、high（技术参数/规模/工期/人员/材料）、normal；critical 证据不足记录人工复核，绝不静默写入正式事实台账。
