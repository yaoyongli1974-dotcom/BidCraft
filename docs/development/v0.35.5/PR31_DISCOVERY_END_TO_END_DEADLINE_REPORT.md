# PR #31 模型发现端到端总时间预算报告

## 统一 deadline

- 入口 `discover_models` 使用 `time.monotonic()` 创建唯一 deadline：默认 20 秒，配置上限 60 秒。
- DNS 预算（默认 3 秒、上限 5 秒）取 `min(全局 deadline, 当前 + DNS 预算)`，不是独立新增的完整预算。
- HTTP 每个请求 timeout 取 `min(剩余总预算, model_discovery_request_timeout_seconds)`；连接、TLS、首字节、慢速分块读取都在 stream 读取循环中检查 `time.monotonic() > deadline`。
- 响应读取后 JSON 解析及解析后再次检查 deadline；超限/超时返回脱敏错误，不返回伪造数据。
- Ollama `/api/tags` 与所有 `/api/show` 共用同一 deadline；提交 show 前检查 deadline，线程池等待使用剩余 deadline，排队与执行时间均计入总预算。
- 任意阶段耗尽预算后停止发起新请求；部分已完成 `/api/show` 结果保留，`status=PARTIAL` 并记录失败模型数。

## 测试证据

- `tests/test_admin_models_discover_deadline.py`：DNS 阻塞受 deadline/预算约束、TLS 握手阻塞真实 socket 超时、JSON 解析阶段超时控制。
- `tests/test_admin_models_discover_ollama_budget.py`：部分 `/api/show` 超时返回 PARTIAL、并发受上限约束、模型/响应截断。
- `tests/test_admin_models_discover_real_network.py`：真实本地慢速响应被总 deadline 中断（预算 1s 场景 elapsed < 2s 且仅发出 1 次请求）。

## 清理与取消

发现客户端使用上下文管理器确保成功/失败关闭；Ollama 线程池在 `finally` 中 `shutdown(wait=True, cancel_futures=True)` 收敛未完成任务；DNS pending 队列在超时/完成后减少并释放名额。

## 限制

系统 `getaddrinfo` 无法硬取消时，被阻塞的 DNS worker 可能占用至 OS 解析返回；有界池与 pending 上限防止无限线程/队列增长。
