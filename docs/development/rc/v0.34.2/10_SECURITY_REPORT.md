# BidCraft v0.34.2 安全报告

- ZIP 恢复：详见 03 号报告；41 个安全测试覆盖路径穿越、symlink、特殊文件、重复/冲突、资源耗尽、Manifest 篡改、SHA256 不符。
- 支付：交易号唯一索引保留；冲突隔离；无绕过 `billing.mark_paid()`、无直接改余额/账本；异常不入账；结构化日志无支付密钥/凭据。
- Metrics/告警：标签基数防护；Webhook 失败与超时不影响资金业务与 Worker；无敏感 Label。
- CI：无 `continue-on-error: true`；JUnit 缺失即失败；报告 fail-closed。
- 依赖审计/SAST/Secret Scan：CI 中原有 3 个作业保持不变（本地未运行云端作业，不虚构结果）。
- 未提交任何 Secret、测试凭据或生产数据。
