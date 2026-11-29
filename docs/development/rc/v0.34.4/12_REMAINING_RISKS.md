# 剩余风险（v0.34.4）

| ID | 风险 | 状态 | 影响 |
|---|---|---|---|
| R-01 | 本地嵌入式 PG16/PG17 真实并发、迁移与四组合恢复已验证；云端 PG 服务尚未执行 | CLOSED（本地）/ OPEN（云端） | 本地证据完整；云端 CI 仍需独立验证 |
| R-02 | 云端 CI Required Jobs / CI Run / Artifact / Tag SHA 证据缺失 | OPEN | 阻断发布；Evidence INCOMPLETE |
| R-03 | 1/6/24 小时稳定性测试未执行 | OPEN（可选） | 不记 PASS；仅完成短时 smoke |
| R-04 | OS 级 SIGKILL 进程故障未演练（以租约过期等价验证） | OPEN | 低概率残留风险 |
| R-05 | Webhook 接收端幂等需接收方配合实现 Event ID 去重 | OPEN | 单方面不保证 Exactly-once |
| R-06 | 归档保留期默认 365 天需与数据保护政策对齐 | OPEN | 配置可覆盖 |
| R-07 | 0022 降级丢失 event_id 列 | DOCUMENTED | 需先备份，见发版说明 |

不得将上述 OPEN 项改写为 CLOSED/PASS。
