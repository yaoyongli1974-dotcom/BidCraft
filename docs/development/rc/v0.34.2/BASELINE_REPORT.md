# BidCraft v0.34.2 Phase 0：基线确认报告

- 仓库：`/home/yao/project`，分支 `main`（跟踪 `origin/main`）
- 实际基线 Commit：`a173e4755c03e3c9fc5f70ff54dbe8cefff055e8`（与任务书指定基线一致）
- 上一专项基线：`6f8c803`（v0.34.0）
- 工作区：改造开始前 `git status` 干净；全过程未回退用户已有提交
- 测试基线：v0.34.1 最终报告 258 个测试文件 / 3684 个测试（2633 passed + 1051 skipped）
- 版本源：`bidcraft/__init__.py`、`pyproject.toml`、`web/package.json`、`web/package-lock.json`、`CHANGELOG.md`、`docs/release-notes/v0.34.2.md`（CI 强制 6 文件一致）；历史 bump 还同步 `uv.lock`、`deploy/docker-compose.yml`、`deploy/README.md`、`docs/release-notes/README.md`
- 环境：Python 3.13.5 / uv 0.13.10；无系统 Docker、无系统 psql；以 `/tmp/opencode/pgsetup` 中解包的 PostgreSQL 17.12（端口 55432，用户 bidcraft_test）完成真实 PG 验证

## GAP-01～GAP-10 核验结论

| GAP | 基线状态 | 本轮处理 |
|---|---|---|
| 01 CI PASS 未考虑 Job 状态 | 未解决：build_report 仅统计 failures | 已修复：required Job 参与最终判定 |
| 02 缺失/损坏 JUnit 被转成 0 失败 | 未解决：fail-open | 已修复：INCOMPLETE/FAIL，严格模型 |
| 03 ZIP 解压缺安全验证 | 未解决：直接 extractall | 已修复：safe_extract_backup |
| 04 交易号冲突缺业务隔离 | 部分：回调路由有 409，无对账路径 | 已修复：对账预检 + 唯一约束兜底 |
| 05 单笔异常影响批次 | 未解决：无 try/except | 已修复：SAVEPOINT + 单笔分类 |
| 06 Histogram 永久保存观测值 | 未解决：list 无限增长 | 已修复：固定 Bucket 结构 |
| 07 扫描策略旧订单占用额度 | 未解决：older_than_seconds 死参数 | 已修复：UTC 截断 + 公平调度 |
| 08 告警缺去重/恢复闭环 | 未解决：evaluate+emit 无状态 | 已修复：指纹、去重、恢复通知 |
| 09 真实 PG 恢复演练不足 | 未解决 | 已修复：独立库 pg_dump→psql 演练 |
| 10 安全/可靠性边界测试不足 | 部分 | 已新增 4 个专项测试文件，共 97+ 用例 |

## 禁止重复开发核验

微信回调、支付订单模型、RechargeOrder 状态、原子入账、退款幂等、A–F 状态机、账务核对、备份 CLI、Restore Drill 框架、RBAC、Admin API、Metrics 接口、AlertRule、Webhook、JobEvent、迁移体系、SQLite/PG 测试框架均复用 v0.34.1 实现，仅修边界，未复制实现。
