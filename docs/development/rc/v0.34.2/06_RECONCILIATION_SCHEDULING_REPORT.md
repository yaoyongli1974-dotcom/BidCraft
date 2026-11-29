# BidCraft v0.34.2 对账扫描调度报告

## 改造

- `older_than_seconds` 真实生效：按 `clock.utc_now() - N` 对 `created_at` 做 UTC 截断（不再是无意义参数）。
- 有界 SQL 候选池（≤5000）后按优先级排序：到期重试/待查订单 > 最近扫描过的订单 > paid 一致性检查；排序键包含上次扫描时间、created_at、id，保证新订单不饿死、旧订单不永久占位。
- 失败退避：连续失败次数映射 30s→300s 上限的指数退避；成功后清零。状态存放于有界进程内 LRU（≤10000），无需新增 Migration；跨 worker 共享退避状态为已知限制（见 11 号报告）。
- Batch Limit 上限 1000；Provider 查询在事务外，避免长锁。

## 证据

```
.venv/bin/pytest -q tests/test_v0342_payment_reconciliation.py -k 'older or backoff or stats'
通过（含 older_than_seconds 生效、退避期跳过、统计字段完整）
```

未新增数据库字段；无重复调度字段。
