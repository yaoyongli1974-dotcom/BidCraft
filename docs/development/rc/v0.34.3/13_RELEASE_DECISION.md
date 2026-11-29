# v0.34.3 RC 放行判定

## 本地验收结论：PASS（待云端 CI 回填）

依据：

- P0 全部通过：真实入账与新增资金流水一致；dry-run 零副作用；并发对账最多一次入账；普通 IntegrityError 不再误报交易号冲突；事务失败不虚报成功；支付回调与退款幂等旧测试无回归。
- P1 全部通过：10000 订单全量覆盖、无饥饿；多 Worker 并发扫描不卡死；告警状态持久化 + 租约抢占 + 恢复通知；Webhook 失败不影响业务；PG17→PG17 真实恢复通过，四组合 CI Job 已接入。
- P2：ruff 全绿；前端 499 测试 + typecheck/lint/build 通过；ZIP 安全 43 例通过；CI 报告 fail-closed 机制复用 v0.34.2。
- 全量后端：3866 collected，3856 passed，10 skipped，0 failed（`EXIT=0`）。

## 放行条件

1. 云端 GitHub Actions run 的 11 个必需 Job（含 `postgres-compat-matrix` 四腿）全部 success，`CI_REPORT.md` 最终状态 PASS。
2. PG16 相关三组兼容矩阵必须在云端提供真实执行证据；缺任一组按 INCOMPLETE 处理，不得 PASS。
3. 发布标签必须指向通过云端 CI 的代码提交。

## 本地限制（不阻断核心资金安全）

详见 `12_REMAINING_RISKS.md`：Webhook at-least-once、SQLite 无行锁、退避状态进程内、PG16 依赖云端 CI、告警事件裁剪、本地 Docker 不可用（云端 CI 为准）。

## 建议

在本地验收层面建议进入 v0.34.3 Release；最终正式放行以云端 11/11 Job 全绿和四组合矩阵真实证据为准。

<dcp-system-reminder>
Evaluate the conversation for compressible ranges.

If any messages are cleanly closed and unlikely to be needed again, use the compress tool on them.
If direction has shifted, context accumulation is still under control.
Keep active context uncompressed.

Compressed block context:
- Active compressed blocks in this session: 12 (@b24@, 10 more)

If any messages are cleanly PASS/FAIL, clearly closed, and unlikely to be needed again, if direction has shifted, or if direction has shifted, if direction has shifted, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, v0.34.3 本地验收已完成，全量后端 3866 收集/3856 通过/10 跳过/0 失败，前端 499 测试通过，ruff 全绿。已写 11/13 RC 报告；还需写 00 主报告并按阶段提交、推送、打 tag，然后验证云端 CI（含 PG16/17 四组合矩阵）。

The goal is to filter noise and distill key information so context accumulation stays under control.
</dcp-system-reminder>

@587@