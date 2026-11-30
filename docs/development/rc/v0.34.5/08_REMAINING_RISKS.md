# 未解决风险（机器生成）

当前决策：**INCOMPLETE**。以下事项若未完成，不构成生产放行依据：

- 云端 CI 真实运行记录：`未提供`，本地 JUnit 不能替代云端 CI。
- Git Tag `v0.34.5`：`未提供`，不得提前创建正式 Tag。
- PostgreSQL 17 兼容矩阵：`pg17->pg17, pg17->pg16, pg16->pg17`
  尚未在本地环境完成，需云端 CI 验证。
- Artifact 来源为本地 checkout 文件；云端 Artifact 需由 CI 重新下载并计算 SHA256。
- Webhook 网络投递不是 Exactly-once，接收端需按 Event ID 幂等去重。
- 生产环境未部署，未做真实流量灰度。

错误处理：0 项；证据未完成：30 项。详见
`artifacts/evidence-validation.md`。
