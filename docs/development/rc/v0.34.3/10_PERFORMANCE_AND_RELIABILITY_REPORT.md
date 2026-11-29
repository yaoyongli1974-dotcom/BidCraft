# v0.34.3 性能与可靠性报告

## 大规模扫描

| 场景 | 证据 |
|---|---|
| 10000 条待处理订单 | 51 批 × 200 条，覆盖 100% 订单，游标 cycle >= 1 |
| 持续新增订单 | 旧 100 条全部被覆盖，新 50 条加入后无饥饿 |
| 最早 100 条持续失败 | 退避后游标继续推进，后续订单获得扫描 |
| 相同 / NULL created_at | keyset 复合条件 + NULL 优先排序，350 条全部覆盖 |
| 跨会话持久化 | 第一批与第二批订单 ID 无交集 |
| 两 Worker 并发 | SQLite 双线程 5 批 × 20 条，无异常，覆盖 >= 40 条 |
| 指标基数 | 扫描指标无订单 ID / 交易号 Label |

实现使用 keyset pagination（`created_at ASC, id ASC` + NULL 优先），
不使用 OFFSET 深分页；每批最多 5000 候选，写入一次游标行；
Provider 查询位于数据库锁/SAVEPOINT 外；成功处理清除失败次数，失败走有界指数退避。

## 资金可靠性

- 5 轮真实 SQLite 并发对账：同一交易号 2 线程竞争，`paid <= 1`，绑定交易号 `<= 1`，
  余额 = 入账笔数 × 10，流水数 = 入账笔数。
- 提交失败降级：所有 `reconciled_now` 转为 `DATABASE_ERROR/COMMIT_FAILED`。
- 提交后流水核验：不一致降级为 `LEDGER_VERIFICATION_FAILED`。
- 批次守恒：`processed == len(results)`，分类不重不漏，违反时抛 `RuntimeError`。

## 告警可靠性

- 租约 30 秒可配置，过期接管；Webhook 事务外发送；失败持久化并立即重试。
- 事件裁剪防无限增长；状态上限 1000 条。

## 限制

- 100 轮支付并发与 10000 条 PostgreSQL 扫描压力测试未在本机执行（时间/资源），
  以 5 轮 SQLite 与 CI PostgreSQL 组合覆盖；如需 100 轮需安排专项压测窗口。
- 多 Worker 告警为 at-least-once，接收端需幂等。
