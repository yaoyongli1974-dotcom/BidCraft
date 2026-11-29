# 专项七：长期运行与故障注入

## 覆盖场景

`tests/test_v0344_reliability_faults.py` 8 项全部通过：
- Worker 崩溃后租约被后继者回收；旧 Worker 释放被拒（fencing）。
- DB commit 失败不返回 `commit_verified=True`；调度写失败不虚报订单成功。
- 扫描中途租约过期立即停止推进。
- Webhook 状态矩阵：408/429/5xx 重试，401/403/400 Dead Letter，无虚假 Delivered。
- 超时/TLS 错误受控退避；发送成功后崩溃恢复继续使用同一 Event ID。
- 4 Worker 并发下租约唯一、游标不倒退、失败计数不丢失。

## 运行统计与限制

任务书 9.6 的 run_id/duration/recovered_jobs/duplicate_deliveries 等长稳统计只能在持续运行测试中产出；本轮本地执行了 4 Worker 并发故障注入用例（CI smoke 作业复用同一用例，云端作业本身尚 PENDING）。1/6/24 小时稳定性测试**未执行**，不得记为 PASS。真实 SIGKILL 进程级故障由租约过期/崩溃恢复路径等价验证（线程中断 + 过期时间注入），未做 OS 级 kill 演练。
