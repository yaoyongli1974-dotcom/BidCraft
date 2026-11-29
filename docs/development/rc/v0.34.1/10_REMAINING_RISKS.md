# BidCraft v0.34.1 遗留风险清单

> 本清单记录本轮专项**未关闭**或**仅部分验证**的风险，供生产上线决策参考。已关闭的 GAP-01～GAP-09 见各阶段报告。

| 编号 | 等级 | 风险 | 现状 | 缓解 / 后续 |
|---|---|---|---|---|
| R-01 | P1 | 真实 PostgreSQL `pg_dump` → `psql` 备份恢复演练未实现 | 备份恢复演练在 SQLite 临时目录上真实执行（迁移 head、SHA256、密钥往返、数据、API 探活），CI 强制运行；真实 PG 恢复仍未演练 | 上线前在预发环境用生产同构 PG 执行一次 `pg_dump`/`psql` 恢复演练，核对迁移 head 与行数 |
| R-02 | P1 | 微信支付主动对账未做真实网络联调 | `query_order()` 走真实 `_authorization` 签名路径，但测试以注入 `query_fn`/monkeypatch 覆盖；无商户真实密钥与线上订单 | 上线后用 sandbox/小流量订单做一次 A/B/E 状态实盘验证，确认商户证书与 mchid 配置 |
| R-03 | P1 | `BIDCRAFT_ALERT_WEBHOOK` 未配置时告警只写日志 | 告警规则、webhook POST（2s 超时、失败隔离）已实现，但默认不外发 | 生产配置 webhook（企业 IM/告警平台）并验证一次触发链路 |
| R-04 | P2 | AI 成本金额依赖定价表配置 | `TOKEN_PRICING_PER_MILLION` 为空时 `cost_estimate=None`，只记录 token | 按实际模型合同价配置定价表；否则只用 token 做成本分析，不使用金额字段 |
| R-05 | P2 | 审计字段窄于任务 §8.5 | 未补 `request_id/event_type/target_id/result/ip/metadata`（任务禁止重写审计系统，既有测试精确断言 `detail` 字典）；`request_id` 已由结构化日志承载 | 若合规要求强制字段，作为独立迁移专题排期，不混入本版本 |
| R-06 | P2 | 进程内指标在多实例下非全局 | `/admin/metrics` 计数器为每实例本地视图；`/admin/health.global_metrics` 才是跨进程 DB 聚合 | 生产接入 Prometheus 多实例抓取 + 聚合规则；告警以 DB 聚合指标为准 |
| R-07 | P2 | CI 远程运行结果未在本机验证 | 本地全量后端 / PG / Web 三绿；新增 `ci-report` 作业尚未在 GitHub Actions 实跑 | 推送后确认 10 个作业（原 9 + ci-report）全绿、`CI_REPORT.md` 工件生成 |
| R-08 | P2 | 部分条件跳过用例仍在（1051 skipped） | 均为既有环境/平台条件跳过（WebDriver、外部工具、可选集成），恢复演练的 opt-in 跳过已改为默认强制 | 定期审查跳过清单，禁止新增无理由 skip；PG CI 门禁 `skipped==0` 保持不变 |
| R-09 | P2 | 对账 C 状态（本地已支付但微信未支付 / 本地终态但微信 SUCCESS）只告警不自动冲正 | 设计上避免误退款/重复入账，需人工核实 | 运维流程明确 C 状态人工处置 SLA，并保留审计记录 |

## 结论

上述风险均不构成资金重复扣费/退款、账实不符、Mock 绕过、PG 并发失败、恢复失败、迁移丢数据、IDOR 或 P0 安全缺陷；按任务 FAIL 判据不触发 FAIL。生产上线建议为 **CONDITIONAL PASS**，上线前优先处理 R-01/R-02/R-03。
