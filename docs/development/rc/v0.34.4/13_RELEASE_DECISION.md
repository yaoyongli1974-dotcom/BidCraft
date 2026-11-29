# Release Decision — v0.34.4

- Overall Status: **FAIL**
- Release Decision: **FAIL（发布门禁未通过）**
- CI Evidence: INCOMPLETE
- 判定时间：2026-11-30
- 依据：`release-evidence.json` 的 tag_sha / release_commit_sha / ci_commit_sha / ci_run_id / artifacts 为空；PG 四组合矩阵未执行；云端 Required Jobs 未运行；校验器 exit=2（INCOMPLETE）。按任务书第十六节，未验证关键迁移与 CI 必需门禁缺失属于 FAIL。
- 代码层：P0 调度持久化、SQLite 租约 fencing、告警 Outbox 与发布证据校验器均已完成并通过本地 SQLite 与并发/故障注入测试；本地结果不得外推为发布 PASS。
- 放行条件：在云端 CI 全 Required Job 通过、PG 16/17 四组合通过、JUnit/Artifact/Tag/Commit/CI SHA 一致后，由 `release-evidence-validation` 自动推导 PASS，再打 `v0.34.4` tag。
- 当前**禁止**移动或创建 Release Tag、禁止部署生产。
