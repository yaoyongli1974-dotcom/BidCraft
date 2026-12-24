# 大模型解析状态机（v0.35.5）

## 统一状态
- `RULES_ONLY`：未配置、离线、关闭、未获外发授权；绝不标记为模型成功。
- `LLM_SUCCEEDED`：模型有有效响应、结果全部通过证据校验且覆盖完整。
- `LLM_PARTIAL`：部分结果通过，或存在拒绝/覆盖不完整。
- `LLM_FALLBACK`：模型超时/限流/服务不可用/空响应/非法 JSON/全部被拒绝后回退规则。
- `LLM_REJECTED`：无模型响应或结构无效的内部状态，最终归入 `LLM_FALLBACK`。
- `LLM_REVIEW_REQUIRED`：关键字段证据不足或关键业务类别覆盖不完整。

## 语义标志与审计
`llm_attempted`、`llm_response_valid`、`llm_result_accepted`、`llm_partial`、`llm_failed`、`llm_fallback`、`rules_used`、`manual_review_required` 与 `calls/success/failure/chunks/accepted/rejected/manual_review/fallback_reason/started_at/ended_at/duration` 由 `LlmExtraction.audit` 与 `pipeline.info["llm_audit"]` 输出。日志/审计不含 API Key、令牌、认证头或全文。

## 解析策略
`compat` 保持既有兼容行为；`require_llm` 在模型未配置/失败/不合格时抛 `ParsePolicyError`（HTTP 409, code `LLM_REQUIRED_FAILED`），不写规则回退结果；`allow_rules_fallback` 记录用户选择后允许回退。
