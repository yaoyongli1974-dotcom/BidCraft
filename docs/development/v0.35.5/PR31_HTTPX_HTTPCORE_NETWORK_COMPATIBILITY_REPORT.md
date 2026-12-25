# PR #31 HTTPX/httpcore 网络实现兼容性报告

## 依赖现状

- 当前环境：`httpx 0.28.1`、`httpcore 1.0.7`（由 `uv.lock` 锁定，未新增或升级依赖）。
- 生产发现客户端通过 `httpx.HTTPTransport` 创建并替换连接池网络后端为 `_PinnedNetworkBackend(httpcore.SyncBackend)`。
- TLS 设置：`verify=True`、`trust_env=False`、`retries=0`、`follow_redirects=False`、`max_keepalive_connections=0`。

## 契约保护

新增测试 `test_httpx_httpcore_pinned_backend_contract` 检查：

1. `HTTPTransport._pool` 与 `_pool._network_backend` 存在。
2. `httpcore.SyncBackend.connect_tcp` 仍包含 `host/port/timeout/local_address/socket_options` 参数。
3. `_make_discovery_client` 创建后 transport 网络后端确为 `_PinnedNetworkBackend`。

如果升级后接口变化导致固定 IP 机制失效，测试会失败；生产代码不会捕获兼容错误后回退普通 DNS 连接。

## 依赖纪律

- 未修改 `pyproject.toml`/`uv.lock`，未引入 DNS resolver 等新依赖。
- DNS 使用标准库 getaddrinfo 结果并通过受控 TLS/测试 resolver 做真实网络验证。
- 升级 HTTPX/httpcore 时必须先运行契约测试与真实网络集成测试，失败则不得发布。
