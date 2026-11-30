# v0.34.5 RC 主验收报告（机器生成）

- Overall Status: **INCOMPLETE**
- Release Commit: `3ca882e1122772427c907d2e9cc940aedf447b80`（HEAD `3ca882e1122772427c907d2e9cc940aedf447b80`）
- Git Tag: `v0.34.5`（Tag SHA `未提供`）
- CI Run ID: `未提供`
- 校验结论：Errors 0 / Incomplete 30
- JUnit 汇总：5339 collected / 4249 passed /
  0 failed / 1090 skipped

## 本轮完成项

1. 发布门禁不可降级：Required Jobs / Required Suites 由校验器代码强制，Manifest 只能追加。
2. Artifact 真实校验：流式 SHA256 + 文件大小 + 来源 Commit + 路径穿越/符号链接防护。
3. Outbox 回写原子性：成功/失败/释放统一 fencing 条件 + `rowcount == 1` + 指标后置。
4. 状态机与文档一致性：明确 `SENDING`/`CANCELLED` 未持久化，`CLAIMED` 覆盖完整发送过程。
5. 测试证据一致性：JUnit 为测试数字唯一来源，Manifest 由脚本生成。
6. 证据闭环：Git → Tag → CI Commit → Jobs → JUnit → Artifact → SHA256 → Decision。

## 决策说明

证据尚未形成完整云端闭环，不能据此宣称生产放行。
最终结论以 `09_RELEASE_DECISION.md` 为准。
