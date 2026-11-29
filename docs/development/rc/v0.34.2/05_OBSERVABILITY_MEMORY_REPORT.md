# BidCraft v0.34.2 Metrics 长期运行可靠性报告

## 改造

`bidcraft/observability.py`：

- `_HISTOGRAMS` 由 `dict[str, list[float]]` 改为固定结构 `HistogramState(count, total, minimum, maximum, buckets)`；9 个固定 Bucket（0.01/0.05/0.1/0.25/0.5/1/2/5/10）+ `+Inf`，内存复杂度与样本数无关。
- `observe()` 直接更新累计 Bucket 与 count/sum/min/max；`snapshot()` 不改内部状态并新增 `buckets`。
- `render_prometheus()` 输出标准 `_bucket{...,le="X"}` 累计行与 `+Inf`，保留 `_count/_sum/_min/_max` 兼容既有断言。
- 基数防护 `_safe_series()`：Metric 名/标签键正则、标签数 ≤8、键/值长度限制、禁止 user_id/order_id/uuid 等高基数键、总序列 ≤2000；超限写 `bidcraft_metric_dropped_total` 而不会静默扩张。
- Counter 负值钳零；Gauge 行为保持；锁保护所有状态。

## 证据

```
.venv/bin/pytest -q tests/test_v0342_observability.py tests/test_v0341_observability.py
23 passed
```

含 100 万次 observe 后内部仍为固定 10 桶、100k 长跑、8 线程并发 observe/increment/counter、非法名/标签超限/序列上限、Prometheus 规范校验。
