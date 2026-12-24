# PR #31 Ollama 模型发现资源预算报告

## 配置与上下限

| 配置项 | 默认值 | 上下限 |
|---|---:|---|
| `BIDCRAFT_MODEL_DISCOVERY_BUDGET_SECONDS` | 20s | 1–60s |
| `BIDCRAFT_MODEL_DISCOVERY_REQUEST_TIMEOUT_SECONDS` | 4s | 0.5–10s |
| `BIDCRAFT_MODEL_DISCOVERY_MAX_MODELS` | 20 | 1–50 |
| `BIDCRAFT_MODEL_DISCOVERY_MAX_CONCURRENCY` | 3 | 1–5 |
| `BIDCRAFT_MODEL_DISCOVERY_MAX_RESPONSE_BYTES` | 2 MiB | 1 KiB–5 MiB |
| `BIDCRAFT_MODEL_DISCOVERY_MAX_METADATA_BYTES` | 256 KiB | 1 KiB–512 KiB |

`Settings.__post_init__` 对所有预算做 clamp。

## 时间预算与并发

- `discover_models` 以 `time.monotonic()` 计算全流程 deadline（覆盖 DNS、连接、TLS、`/api/tags`、`/api/show`、响应读取、JSON 解析）。
- 每个请求超时取 `min(remaining_deadline, request_timeout)`。
- Ollama `/api/show` 使用 `ThreadPoolExecutor(max_workers=max_concurrency)`；按完成队列滑动窗口提交，避免一次提交全部模型造成线程堆积；deadline 到达后停止提交新任务。
- 超时 future 执行 `cancel()`，并在 `finally` 中 `shutdown(wait=True, cancel_futures=True)`，避免后台长期残留任务。
- 单个 `/api/show` 失败或超时不影响已成功模型；失败模型 `context_length_status` / `max_output_tokens_status` 为 `UNKNOWN`，不伪造为 0。
- 部分失败返回 `ok=true, status=PARTIAL, failed_model_count=N`，消息说明失败数量和类型；全部失败返回 `ok=false, status=FAILED`，不清空前端现有配置。
- 模型数量超过上限时截断并标记 `status=PARTIAL, truncated=true`。

## 验证

- `tests/test_admin_models_discover_ollama_budget.py`：
  - 部分 `/api/show` 超时在总预算内返回 PARTIAL，`failed_model_count=1`，未知值不填 0；
  - 6 个模型并发探测峰值不超过 `max_concurrency=2`；
  - 5 个模型在 `max_models=2` 下返回 2 个且 `truncated=true`；
  - 超大响应体被拒绝并返回失败，不写入结果。
