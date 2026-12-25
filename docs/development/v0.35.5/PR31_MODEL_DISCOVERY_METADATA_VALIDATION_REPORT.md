# PR #31 模型参数元数据校验与前端填充边界报告

## 模型 ID 与名称

- `_clean_model_id`：必须是字符串，trim 后 1..200 字符，拒绝控制字符（含 NUL）、拒绝包含 `http://` / `https://` 的值；无效记录计为 invalid 并不进入结果。
- `_clean_model_name`：仅作展示，trim 后最多 200 字符，控制字符拒绝并回落到模型 ID。
- 模型名称不得影响 provider、endpoint、API Key、类型、租户或安全配置；后端仅将其作为 `name` 返回。
- 模型 ID 只作为配置项展示/保存，不直接拼接为发现请求 URL 或路径。

## 上下文长度与最大输出 tokens

- 分别由 `_extract_context_length` / `_extract_max_output` 读取，不会把 context window 复制为 max output。
- `_positive_int`：拒绝 bool、NaN/Inf、负数、0、非整数、科学计数异常和超过 10,000,000 的值；字符串仅接受普通数字或 `k/m` 后缀。
- 同字段多来源值冲突时返回 `AMBIGUOUS` 且值为 `null`，不取最大值猜测；没有值时返回 `UNKNOWN`。
- 每个模型返回：
  - `context_length` + `context_length_status`
  - `max_output_tokens` + `max_output_tokens_status`
  - `metadata_source`: `endpoint_metadata` / `ollama_metadata` / `ollama_show`
  - `confidence`: `reported` / `unknown`
- 元数据经过白名单清洗：长度上限、控制字符过滤、剥离 URL/Bearer/Basic/Authorization/api_key/password/secret/token 等敏感键；字段扁平化 Ollama `details` 的 family/parameter_size/quantization_level；单模型 metadata 按 `max_metadata_bytes` 裁剪。

## 前端填充边界（AdminModelModal）

- 发现结果只显示为“配置建议”，提示不代表模型真实推理能力已验证。
- 只在 `context_length_status === 'REPORTED'` 且值为正数时自动填充上下文长度；未知/冲突显示“未获取到，需人工填写”/“端点返回冲突值，需人工确认”。
- 只在 `max_output_tokens_status === 'REPORTED'` 且用户未手工修改（编辑既有人工值视为人工配置）时填充最大输出 tokens。
- 未知/冲突不会清空人工填写的上下文长度或最大输出 tokens；连接失败也不清空模型 ID、名称或已有人工值。
- 多模型下拉继续支持选择并刷新参数；上下文长度写入 `options.context_length`，最大输出写入 `max_tokens`。
- 页面不展示 API Key；发现失败仅显示脱敏业务消息。

## 验证

- 后端：`tests/test_admin_models_discover_metadata.py`
  - 冲突上下文标记 AMBIGUOUS 不猜测；
  - 上下文不推导最大输出；
  - bool/0/负值/非整数/溢出被拒绝并标记 UNKNOWN；
  - 恶意 ID/控制字符/敏感 metadata 清洗；
  - source/confidence 明确。
- 前端：`web/src/pages/admin/AdminModelModal.discover.test.tsx`
  - REPORTED 自动填充与多模型切换；
  - PARTIAL 提示；
  - AMBIGUOUS/UNKNOWN 不覆盖人工配置；
  - 失败不清空配置且不展示密钥。
