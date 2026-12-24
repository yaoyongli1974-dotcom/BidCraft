# 模型外发授权 Fail-Closed 修复报告

日期：2026-12-24
基线 main：`b32caa3349c5fbc01938a3b3ea48eab210f907f9`
PR #30 原始 HEAD：`cb47e3d82265433546238d3fbe134f9735379543`
修复分支：`security/v0355-pr30-premerge-hardening`

## 1. 修复前缺陷

1. `Settings.parse_llm_external_authorized()` 为 fail-open：
   - `provider in {"ollama", "local", "self_hosted"}` 直接返回 True，公网地址可伪造本地标签绕过；
   - `host.endswith(".local")` 被无条件信任；
   - `allowed_providers/models/endpoints` 使用 `if allowed_xxx and ...`，总开关打开但白名单为空时直接放行；
   - endpoint 使用 `startswith` 前缀匹配，未校验 scheme/userinfo/query/fragment/端口/路径规范化。
2. 授权入口分散在 `pipeline.parse_documents()` 与 `llm_extract.extract_with_llm()`，注入式 client 可绕过，
   且授权后替换 `client.endpoint` 未复核。

## 2. 修复内容

- `bidcraft/config.py` 新增严格统一判定：
  - `canonical_parse_llm_endpoint()`：仅允许 http/https；拒绝空白、通配符、反斜杠、控制字符、
    userinfo/password、query/fragment、非法 host/port、路径穿越（`.`/`..`、`%2e`/`%2f`）；
    规范化大小写、默认端口（80/443）、重复斜杠与末尾斜杠。
  - `_is_loopback_host()`：仅 `localhost` 或 `ipaddress.is_loopback`（127.0.0.0/8、::1）视为本地；
    `0.0.0.0`、`*.local` 与其他私网/公网地址不自动视为本地。
  - `Settings.parse_llm_authorization(endpoint) -> (allowed, reason)`：
    1. 总开关：offline/parse_llm 关闭 → 拒绝；endpoint 未配置或非法 URL → 拒绝；
    2. 真实 loopback endpoint 允许本地模型；
    3. 非 loopback endpoint 即使 provider 标签为 `local`/`ollama`/`self_hosted` 也拒绝；
    4. 必须 `parse_llm_allow_external=True`；
    5. provider/model/endpoint 三个白名单必须全部非空且逐项严格匹配（model/provider 小写精确，
       endpoint 规范化后精确集合匹配）。
  - `parse_llm_external_authorized()` 保留为布尔兼容包装；模块级
    `authorize_parse_llm_request(endpoint, settings_obj=None)` 为唯一统一授权入口。
- `bidcraft/parsing/llm_extract.py`：
  - 删除注入 client 无 endpoint 绕过分支；
  - 在客户端初始化/网络请求前统一调用 `authorize_parse_llm_request`；
  - 每个 chunk 调用 `client.complete` 前重新解析并复核最终 endpoint，防止授权后替换端点；
  - 授权失败不构造/调用客户端，错误信息脱敏，不记录 API Key/认证头/完整招标正文；
  - `require_llm` 抛 `LlmParsePolicyError`，`allow_rules_fallback` 按原状态机回退规则并记录原因。
- `bidcraft/pipeline.py`：移除分散的旧预检查，由 `extract_with_llm` 统一判定。

## 3. 验证

新增 `tests/test_parse_llm_external_auth.py`（9 项全部通过），覆盖：

- 非法 scheme、userinfo、query/fragment、通配符、路径穿越、非法端口拒绝；URL 规范化正确；
- 总开关关闭、三个白名单分别/同时为空均拒绝；
- provider/model/endpoint 三项精确匹配才允许，任一不匹配拒绝；
- provider=local/ollama/self_hosted/self-hosted + 公网 URL 拒绝；
- localhost/127.0.0.1/127.8.9.10/::1 允许；box.local、0.0.0.0、公网域名拒绝；
- 授权失败不构造/调用模型、不泄露 `sk-*` 密钥；`require_llm` 返回安全错误；
- 第一段调用后替换 endpoint，第二次调用前重检拒绝；
- 本地文档统一授权路径正常通过。

既有回归：`tests/test_parse_llm.py`、`test_parse_llm_grounding.py`、`test_tender_llm_evaluation.py`
全部通过；目标回归共 98 项通过。

## 4. 已知限制

- 本修复不声称完成 SSRF/DNS rebinding 的彻底防护：HTTP 客户端未实现连接目标固定，域名解析结果在
  授权检查与实际连接之间仍可能变化；DNS rebinding 风险继续登记在 `RISK_REGISTER.md`。
- 完整租户级外发授权与变更审计系统仍为 v0.35.5 独立遗留项，本专项只关闭 PR #30 指出的
  fail-closed 与白名单绕过问题。
