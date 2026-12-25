# PR #31 模型参数自动发现安全审计（Stage A）

## 基线

- 仓库：`/mnt/data/project/BidCraft`
- 分支：`security/v0355-pr30-premerge-hardening`
- 开工 HEAD：`447c552a75d096f48a56fb8d750478162897390f`
- PR #31 目标分支：`security/v0355-llm-production-reliability`
- 原始 main 基线：`b32caa3349c5fbc01938a3b3ea48eab210f907f9`

## 调用链

```text
AdminModelModal
  -> discoverModels()
  -> POST /admin/models/discover (admin.py::discover_model_parameters)
  -> require_super + validate_kind
  -> model_config.discover_models(base_url, provider, kind, api_key)
  -> authorize_model_discovery_request(provider, base_url)  [统一授权入口]
  -> canonical_parse_llm_endpoint / _validated_discovery_url
  -> DiscoveryNetworkAdapter.resolve(host, port) -> 全部 A/AAAA 分类校验
  -> DiscoveryNetworkAdapter.client(addresses, timeout)
  -> GET {base}/models  (OpenAI 兼容)
     或 GET {base}/api/tags + 并发 POST {base}/api/show (Ollama)
```

## 审计确认的原始风险

1. **MD-SEC-01 授权缺失**：模型发现未经过统一模型外发授权，公网 endpoint 可直接请求，provider 标签可能被当作本地服务。
2. **MD-SEC-02 SSRF / DNS / 重定向**：发现使用普通 `httpx.get/post`，未做 URL 严格校验、DNS/IP 分类、连接地址固定和重定向禁用，可能访问 link-local、元数据地址或私网地址。
3. **MD-SEC-03 API Key 边界**：密钥直接放入 Authorization header；缺少目标授权后再发送的闭环；编辑时复用保存密钥仅检查了 kind/provider/base_url 字符串，仍需要针对 path 变化、清除密钥和并发变化补测。
4. **MD-SEC-04 Ollama 资源预算**：`GET /api/tags` 后串行逐模型调用 `/api/show`，没有总 deadline、并发上限，模型数量可导致请求长期占用。
5. **MD-SEC-05 响应限制**：响应体、嵌套深度、字段长度、模型数量缺少统一上限，异常 Model ID / 名称 / 元数据未清洗。
6. **MD-SEC-06 参数可信度**：上下文长度与最大输出混用字段，冲突值可能取最大值或未知值填 0；前端缺少来源和可信度提示。
7. **MD-SEC-07 测试覆盖**：原有测试只验证正常读取，缺少授权矩阵、SSRF、重定向、资源预算和元数据冲突测试。

## 整改方案与映射

| 风险 | 整改文件 | 核心机制 |
|---|---|---|
| MD-SEC-01 | `config.py`, `model_config.py`, `admin.py` | 新增 discovery 专用开关/白名单与统一授权入口；loopback/已登记可信私网/公网分层判定 |
| MD-SEC-02 | `model_config.py` | 规范 URL；DNS 全量分类；固定连接地址；禁止重定向；HTTPS 约束 |
| MD-SEC-03 | `admin.py`, `model_config.py` | API Key 只在授权+地址校验后发送；不记录密钥；响应/异常脱敏；复用密钥严格匹配配置身份 |
| MD-SEC-04 | `config.py`, `model_config.py` | 单调时钟总 deadline；有界线程池；逐请求超时；滑动窗口提交；部分结果 PARTIAL |
| MD-SEC-05 | `model_config.py` | 响应体字节上限、JSON 深度/对象/数组/字段名限制、模型数量上限 |
| MD-SEC-06 | `model_config.py`, `AdminModelModal.tsx`, `types.ts` | REPORTED/AMBIGUOUS/UNKNOWN；来源/可信度；未知/冲突不覆盖人工值 |
| MD-SEC-07 | `tests/test_admin_models_discover*.py`, modal test | 授权、SSRF、凭据、预算、元数据、前端交互矩阵 |

## 代码边界

- 保留原有 `POST /admin/models/discover` 接口和参数；响应新增非敏感字段：`status`、`reason`、`failed_model_count`、`truncated`，以及每个模型的 `context_length_status`、`max_output_tokens_status`、`metadata_source`、`confidence`。
- 未新增数据库迁移；未修改解析模型授权白名单逻辑。
