# PR #30 合并前专项审计（Stage A）

日期：2026-12-24
原始 main 基线：`b32caa3349c5fbc01938a3b3ea48eab210f907f9`
PR #30 原始 HEAD：`cb47e3d82265433546238d3fbe134f9735379543`
修复分支：`security/v0355-pr30-premerge-hardening`

## 1. 模型外发授权调用链

```text
HTTP upload / delete_source / reparse
  or CLI / parse_project
        |
        v
pipeline.parse_documents()
        |
        +-- 授权检查（pipeline.py）：仅当存在 client.endpoint 时检查
        |
        v
parsing.llm_extract.extract_with_llm()
        |
        +-- settings.parse_llm_external_authorized(endpoint)
        |
        v
ModelClient(endpoint).complete() -> 外部 HTTP 请求
```

审计发现：

1. `bidcraft/config.py` 的 `parse_llm_external_authorized()` 为 fail-open：
   - `provider in {"ollama", "local", "self_hosted"}` 或 host 为 `localhost/127.0.0.1/::1` 或
     `host.endswith(".local")` 时直接返回 True；公网 URL 只要伪造 provider 标签即可绕过。
   - 三个白名单使用 `if allowed_xxx and ...`，总开关打开但白名单为空时直接放行。
   - endpoint 使用 `base_url.startswith(item)` 前缀匹配，且未拒绝 userinfo/query/fragment，
     也未规范化 scheme/host/port/path，存在授权扩大风险。
2. 授权入口分散在 `pipeline.parse_documents()` 与 `llm_extract.extract_with_llm()`，且
   `client.endpoint` 与显式 endpoint 的最终使用值可能不一致，授权后替换端点未复核。
3. 既有测试复现（修复前）：
   - `allow_external=True` + 三个白名单全空 + `https://api.openai.com/v1` →
     `AUTH_EMPTY_AFTER_SWITCH=True`（应拒绝）。
   - `provider="local"` + `https://evil.example.com/v1` →
     `AUTH_SPOOF_LOCAL=True`（应拒绝）。

## 2. 多源文件证据数据流

修复前：

```text
SourceFile A + SourceFile B
   -> pipeline.parse_documents 读取 texts/pages/tables
   -> raw_text = "\n\n".join(texts)          # 文件边界丢失
   -> parse_source_identity_context 只含单一 source id/hash
   -> extract_with_llm(raw_text)             # 单份合并文本
        -> _build_chunks(合并文本)            # chunk 可跨文件
        -> _quote_in_source(_match_key(raw_text), quote)  # 跨文件匹配
        -> _make_evidence(source_document_id=单一身份, source_file_hash=单一哈希)
   -> ledger / fact.source_file_id 由解析结果推断
```

审计发现：

1. 多份招标文件被拼接为一个 `raw_text`，chunk、页码与证据仅有单一 `source_document_id` /
   `source_file_hash`；reparse/delete 路径未传入身份上下文，证据归属为空。
2. `_quote_in_source()` 在合并后的 `compact_text` 上匹配，A 文件的引文可被 B 文件的状态
   冒充通过；`save_ledger` 也会按 quote 匹配文件，可能关联错误源文件。
3. 契约缺口：`ExtractedField` 不携带 evidence，`build_ledger` 未把 evidence 传入事实项；
   跨文件共同支持的事实无法保存多条独立证据。
4. 既有测试复现（修复前）：A 文件写“A 项目/100 万”，B 文件写“B 项目/200 万”，模型在
   A 的解析上下文返回 `project.name=B 项目` 且引文来自 B，结果 `fact.value=B 项目`、
   `fact.source_file_id=None`，audit 却记录 `source_document_id=src-a`（跨文件误匹配 +
   来源错配）。

## 3. 前端解析策略调用链

```text
用户点击上传/重解析/删除
  -> confirmRuleParseBefore（无模型预检）
  -> 继续调用 runWithFallbackPolicy()
       -> 第一次请求永远 require_llm
       -> 后端返回 409 LLM_REQUIRED_FAILED
       -> 再弹“本次解析未使用大模型”确认
       -> 用户确认后第二次请求 allow_rules_fallback
```

问题：用户事前已确认允许规则解析后，仍重复触发 require_llm 与第二次回退确认，且第一次
请求可能造成用户感知的策略与确认状态不一致；上传/删除/重解析均受影响。

## 4. 整改计划

- B：严格四层授权（总开关、provider、model、endpoint 均非空且逐项匹配）；严格 URL 解析与
  规范化；仅 loopback 视为本地；保留 DNS rebinding 限制说明；所有模型调用前统一授权并复核
  最终端点。
- C：每份源文件独立 `SourceDocumentContext`，分片携带来源上下文；引文仅在所属文件与
  相邻分片内验证；逐源页码/哈希/chunk 证据；跨文件事实保留多证据；上传/重解析/删除
  统一快照与来源校验；缺失身份拒绝写入。
- D：前端按预检策略直接执行 allow_rules_fallback 或 require_llm；只有无预检且后端 409
  时才询问规则回退；上传/删除/重解析时序一致，取消不写入。
