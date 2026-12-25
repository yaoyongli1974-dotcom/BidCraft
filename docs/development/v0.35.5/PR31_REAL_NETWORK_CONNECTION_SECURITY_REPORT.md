# PR #31 真实网络连接与 DNS/IP 绑定安全报告

## 实现机制

- `_PinnedNetworkBackend(httpcore.SyncBackend)` 覆盖 `connect_tcp`，只遍历经过 DNS 快照与地址分类校验的 IP 列表建立 TCP 连接。
- `_make_discovery_client` 构造 `httpx.HTTPTransport(verify=True, trust_env=False, retries=0, limits=max_connections=1/max_keepalive=0)`，把校验后的网络后端固定挂载到连接池 `_network_backend`，并创建 `follow_redirects=False` 的客户端。
- Host 头使用原始规范化 hostname；TLS SNI 与证书 hostname 验证仍由 httpcore/HTTPX 按原始 hostname 执行，不因固定 IP 关闭证书校验。
- 每次发现请求新建客户端，连接池 `max_keepalive=0`，不会跨授权上下文复用旧连接。
- 3xx 响应直接抛出安全错误，不跟随重定向、不向 Location 发送 API Key。
- 发现查询 API Key 仅经 `_discovery_headers` 放入 Authorization Header，且仅在统一授权、URL/DNS 校验通过后创建客户端。

## 真实本地网络测试证据

`tests/test_admin_models_discover_real_network.py` 在本地启动真实 TCP/HTTP/HTTPS 服务（不访问公网、不探测云元数据）：

- 真实 HTTP 请求成功到达本地 listener；使用不可公网解析的测试 hostname `pinned.test` 通过受控 resolver 指向 127.0.0.1，证明实际 TCP 目标为固定校验 IP，Host 头保留原 hostname。
- DNS rebinding：同一请求/后续请求 resolver 返回变化时，实际连接仍只使用授权快照 IP；新请求重新解析与授权。
- 真实 HTTPS：使用 cryptography 生成测试 CA/服务器证书，记录 TLS SNI hostname，验证正确证书成功、错误 hostname/不受信任 CA/过期证书失败；测试仅通过 monkeypatch HTTPX SSL context 注入测试 CA，生产 `verify=True` 未改动。
- 重定向：本地 302/307 响应不被跟随，重定向目标 listener 收不到连接或 API Key。
- 响应超时/超限：慢速响应在总 deadline 前终止；超过响应体大小上限被拒绝。

## HTTPX/httpcore 兼容性契约

`tests/test_admin_models_discover_resource_cleanup.py::test_httpx_httpcore_pinned_backend_contract` 验证当前锁定依赖仍具备：

- `httpcore.SyncBackend.connect_tcp(host, port, timeout, local_address, socket_options)` 签名；
- `httpx.HTTPTransport._pool._network_backend` 可挂载且 `_make_discovery_client` 实际使用 `_PinnedNetworkBackend`。

依赖升级若改变内部接口，该测试失败，不会静默回退普通 DNS 连接。

## 限制

固定后端依赖 HTTPX/httpcore 当前内部连接池结构；已在文档与契约测试中显式固定并记录升级风险。未引入新的 DNS/HTTP 依赖。
