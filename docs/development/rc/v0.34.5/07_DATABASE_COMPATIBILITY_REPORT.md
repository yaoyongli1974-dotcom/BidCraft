# 数据库兼容性报告（机器生成）

本轮无新增业务数据库迁移，Alembic 单一 Head 保持不变；v0.34.4 历史数据与 Outbox 结构兼容。

- pg16->pg16: PENDING
- pg17->pg17: PENDING
- pg17->pg16: PENDING
- pg16->pg17: PENDING

SQLite 与真实 PostgreSQL 均执行并发回写 fencing 测试；缺失的版本/环境在
`08_REMAINING_RISKS.md` 中如实标注为未完成，不伪造 PASS。
