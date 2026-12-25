# PR #31 模型发现资源清理报告

## 资源边界

- DNS：固定 4 worker 线程池，pending 上限 16；超时/完成后释放 pending 名额，避免无限线程增长。
- HTTP：每次发现通过 `with DiscoveryNetworkAdapter.client(...)` 创建并关闭 HTTPX Client；连接池 `max_connections=1`、`max_keepalive_connections=0`，不跨请求复用。
- Ollama `/api/show`：有界并发（默认 3，最大 5），`finally` 中 `ThreadPoolExecutor.shutdown(wait=True, cancel_futures=True)` 取消未提交任务。
- 响应：流式读取并在超限或超时立即终止关闭响应；JSON 深度/字段数/数组长度受限。
- DNS/网络失败不会写入配置；部分失败保留已成功模型，其余标记 UNKNOWN。

## 测试证据

`tests/test_admin_models_discover_resource_cleanup.py` 3 项通过：

- DNS pending 队列满时拒绝且释放后归零，线程名计数不超过池 worker 上限。
- 发现客户端成功与失败路径均关闭（`__exit__` 调用）。
- HTTPX/httpcore 固定后端契约检查。

另 `test_admin_models_discover_deadline.py` 验证阻塞 DNS 不导致 pending 泄漏；`test_admin_models_discover_ollama_budget.py` 验证部分超时收敛与并发上限。
