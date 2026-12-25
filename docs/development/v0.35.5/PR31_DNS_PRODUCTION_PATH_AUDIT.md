# PR #31 DNS 生产路径审计（模型参数自动发现）

## 基线

- 原始 main SHA：`b32caa3349c5fbc01938a3b3ea48eab210f907f9`
- 开始时 PR #31 HEAD：`a1913d36609f8c9f6ca46ed7537c55d921b8364c`
- 开发分支：`security/v0355-pr30-premerge-hardening`
- PR #31 目标分支：`security/v0355-llm-production-reliability`（OPEN）
- 锁定版本：httpx 0.28.1、httpcore 1.0.7；未新增 DNS 依赖。

## 真实调用链

```text
POST /admin/models/discover
  -> require_super + validate_kind/provider + saved-key reuse checks
  -> bidcraft.model_config.discover_models(base_url, provider, kind, api_key)
       -> Settings.model_discovery_authorization / authorize_model_discovery_request
       -> canonical_parse_llm_endpoint / api_base
       -> _validated_discovery_url
            -> _validate_discovery_addresses
                 -> _resolve_addresses
                      -> DiscoveryNetworkAdapter.resolve
                           -> _discover_dns -> _resolve_addresses
       -> DiscoveryNetworkAdapter.client(addresses, request_timeout)
            -> _make_discovery_client
                 -> httpx.HTTPTransport(verify=True, trust_env=False, retries=0, limits)
                 -> private pool._network_backend = _PinnedNetworkBackend(addresses)
                 -> httpx.Client(follow_redirects=False, timeout=request_timeout)
       -> _read_limited_json
            -> client.stream -> bounded response read -> _parse_checked_json
            -> JSON depth/size checks
       -> OpenAI: _model_record / metadata sanitization
       -> Ollama: GET /api/tags + ThreadPoolExecutor POST /api/show
            -> _bounded_ollama_show -> _read_limited_json -> _bounded_metadata
  -> audit model.discover (masked endpoint, no key)
```

## 审计问题与结论

1. **生产 DNS 递归缺陷（P1）**：`_discover_dns()` 调用 `_resolve_addresses()`，而 `_resolve_addresses()` 默认又通过 `DiscoveryNetworkAdapter.resolve` 回调 `_discover_dns()`，生产路径会无限递归。现有测试通过 monkeypatch adapter 绕开了该路径，不能代表真实行为。
2. **CNAME 链未显式闭环（P1）**：当前仅单次 `socket.getaddrinfo()` 返回最终 A/AAAA，未建立不可变 DNS 快照，未显式记录/校验 CNAME 链、循环、深度、地址数量与 DNS 总预算。系统解析器可能已完成递归，但代码没有验证或证明这一点。
3. **全量地址校验（部分满足）**：`_resolve_addresses()` 会收集全部 A/AAAA 并去重，`_validate_discovery_addresses()` 会检查全部地址类别并拒绝混合类；但没有 CNAME 最终目标绑定，且生产入口存在递归 bug。
4. **固定 IP 后端（待真实验证）**：`_PinnedNetworkBackend(httpcore.SyncBackend)` 用已校验地址调用 `super().connect_tcp(address, port, ...)`，理论上避免连接阶段重新 DNS；但它依赖 `httpx.HTTPTransport._pool._network_backend` 私有字段，需要真实 TCP/TLS 集成测试和依赖升级契约测试。
5. **TLS SNI/证书（待真实验证）**：固定 backend 只替换 TCP 目标；httpcore/httpx 仍应以原始 hostname 建立 TLS SNI/证书校验。当前无本地 HTTPS 服务证据证明，不能由 mock 测试替代。
6. **连接池（部分满足）**：每次发现创建独立 `httpx.Client`，`max_connections=1`、`max_keepalive_connections=0`，理论上不跨授权上下文复用；需要真实重复请求测试证明无连接/线程泄漏。
7. **总预算（部分满足）**：`discover_models()` 创建单调时钟 deadline，`_read_limited_json` 和 Ollama `wait`/`ThreadPoolExecutor` 使用同一 deadline；但 DNS 解析无独立硬超时，`socket.getaddrinfo` 阻塞可能超出总预算，且没有真实慢响应测试。
8. **取消/资源清理（部分满足）**：Ollama 使用有界 `ThreadPoolExecutor(max_workers=max_concurrency)`、future cancel 和 `shutdown(wait=True, cancel_futures=True)`；HTTPX client 使用 with context。缺少取消后残留任务、重复请求后线程/连接数的真实验证。
9. **重定向（部分满足）**：`follow_redirects=False` 且 3xx 返回脱敏错误；需要本地 302/307/HTTPS 降级和 API Key 不跨主机测试。
10. **依赖兼容（待补测试）**：当前锁定 httpx 0.28.1/httpcore 1.0.7；固定 backend 依赖私有 `_pool._network_backend`，升级后必须契约测试，禁止静默回退普通 DNS。

## 整改计划

- 修复 `_discover_dns` 递归，引入有界 DNS 快照：hostname/port/scheme、CNAME chain、最终 A/AAAA、地址分类、时间戳、DNS deadline、状态，禁止记录 API Key。
- 新增 DNS 配置：最大 CNAME 深度 8（最大 16）、单次 DNS 查询超时 3 秒（最大 5 秒）、地址上限 32（最大 64）、DNS 总预算 3 秒（最大 5 秒），与统一 discovery deadline 取最小值。
- 保留全量地址校验；CNAME 循环、超深、空集合、超时、混合危险类别均 fail-closed。
- 新增本地真实 TCP/HTTP/HTTPS 集成测试：验证实际 TCP 目标、Host/SNI/证书 hostname、DNS rebinding、重定向、慢响应、响应体超限和连接池不跨上下文复用。
- 新增统一 deadline/资源清理测试：DNS 阻塞、TCP/TLS/HTTP 延迟、JSON 解析、Ollama `/api/tags` 与 `/api/show` 共用 deadline、线程池关闭、无后台残留网络请求。
- 新增 httpx/httpcore 接口契约测试；接口变化即失败，不允许普通 DNS 回退。
- 不新增数据库迁移，不改变已有模型配置持久化行为。
