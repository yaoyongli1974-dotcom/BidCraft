# 外部模型授权与隐私边界（v0.35.5）

## 审计结果
`ModelClient` 通过 `model_config.resolve_chat_endpoint` 获取端点；系统没有租户级外发授权表，管理员配置模型仅代表系统可用，不等于所有租户同意外发招标文本。

## 默认安全实现
`config.Settings.parse_llm_external_authorized(endpoint)` 默认拒绝第三方云端外发；仅本地/自建端点（localhost/127.0.0.1/::1/*.local 或 provider=ollama/local/self_hosted）默认允许。云端需显式设置 `BIDCRAFT_PARSE_LLM_ALLOW_EXTERNAL=true`，可选 `BIDCRAFT_PARSE_LLM_ALLOWED_PROVIDERS`、`_ALLOWED_MODELS`、`_ALLOWED_ENDPOINTS` 白名单；未授权时不发起调用、不写入正式台账。`_safe_error` 脱敏异常中的密钥/Bearer/凭据 URL；审计只记 provider/model/host/prompt_version，不记全文或密钥；无解析缓存，不存在跨租户缓存污染。

## 生产阻断项（未完成）
租户级授权记录（授权人、生效时间、撤销审计）尚未建立，属于后续独立任务；生产使用第三方云端模型前必须完成。
