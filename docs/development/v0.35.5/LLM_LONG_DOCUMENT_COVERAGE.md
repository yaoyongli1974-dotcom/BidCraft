# 长文档与 12 类业务覆盖（v0.35.5）

`llm_extract._build_chunks` 按章节/换行边界切分并记录章节标题、重复片段哈希；`_select_chunks` 按 12 类业务覆盖矩阵（项目基本信息、投标人资格、企业/人员、实质性条款、废标、评分、技术参数、商务、工期交付验收、材料清单、付款结算、标段范围）优先选择关键类别代表片段，再按类别数与标签命中补齐，不再只按字段别名打分。

`coverage` 返回 `chunks_total/chunks_used/unprocessed_chunks/unprocessed/duplicate_chunks/chunk_coverage/char_coverage/chapters_total/chapters_used/categories_covered/categories_missing/critical_categories_missing/complete`；超预算明确告警并降级为 `LLM_PARTIAL` 或 `LLM_REVIEW_REQUIRED`，禁止静默截断。单片段短文档不因未出现某些章节关键词被误判关键类别缺失。

测试：`tests/test_parse_llm_grounding.py` 覆盖 >12 片段、末尾评分、跨章节资格、多标段、重复片段与超预算未处理记录。
