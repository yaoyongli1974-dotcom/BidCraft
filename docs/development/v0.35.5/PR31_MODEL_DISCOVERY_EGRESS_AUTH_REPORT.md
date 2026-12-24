# PR #31 模型发现统一外发授权报告

## 实现位置

- `bidcraft/config.py`
  - `Settings.model_discovery_authorization(provider, base_url)`
  - `Settings.model_discovery_external_allowed(provider, base_url)`
  - `authorize_model_discovery_request(provider, base_url, settings_obj=None)`
- `bidcraft/model_config.py::discover_models` 在创建任何客户端/发请求之前调用统一授权入口。

## Fail-closed 规则

1. `offline=true`：拒绝。
2. endpoint 经 `canonical_parse_llm_endpoint` 规范化；拒绝 userinfo、query、fragment、通配符、反斜杠、控制字符、路径穿越、非法端口和非法 scheme。
3. 真实 loopback（`localhost` / `127.0.0.0/8` / `::1`）按本地策略允许。
4. 已显式登记的 `model_discovery_trusted_private_endpoints` 允许（用于可信自建模型服务）。
5. 其他地址必须同时满足：
   - `BIDCRAFT_MODEL_DISCOVERY_ALLOW_EXTERNAL=true`；
   - 非空 `BIDCRAFT_MODEL_DISCOVERY_ALLOWED_PROVIDERS` 精确匹配；
   - 非空 `BIDCRAFT_MODEL_DISCOVERY_ALLOWED_ENDPOINTS` 规范化后精确匹配。
6. 任一项为空、缺失或不匹配均拒绝；provider 标签（local/ollama/self_hosted）不能使公网 endpoint 通过。
7. 解析外发白名单不会隐式扩大为模型目录发现授权；发现拥有独立开关与 provider/endpoint 白名单。
8. 授权拒绝时：不创建 HTTP 请求、不发送 API Key、不保存结果、不修改配置，审计记录拒绝分类。

## 配置项

- `BIDCRAFT_MODEL_DISCOVERY_ALLOW_EXTERNAL`（默认 `false`）
- `BIDCRAFT_MODEL_DISCOVERY_ALLOWED_PROVIDERS`
- `BIDCRAFT_MODEL_DISCOVERY_ALLOWED_ENDPOINTS`
- `BIDCRAFT_MODEL_DISCOVERY_TRUSTED_PRIVATE_ENDPOINTS`

## 验证结果

- `tests/test_admin_models_discover_security.py`：默认拒绝、空白名单拒绝、精确白名单允许、provider 冒充拒绝、解析白名单不自动授权发现、已登记私网允许、未登记私网拒绝、授权失败零请求、审计不含密钥。
