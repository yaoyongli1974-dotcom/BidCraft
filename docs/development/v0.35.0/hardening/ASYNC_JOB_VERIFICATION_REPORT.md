# 暗标异步任务真实闭环验证（P1-01）

## 修复前问题

- 路由始终同步执行 `run_scan/apply_sanitization`，`_SYNC_SCAN_LIMIT_BYTES` 未使用；Worker `_run_anonymize_job` 仅注册、无调用入口。
- 并发检查 `active_job()` 是普通查询，两个请求可同时通过。

## 修复内容

- **扫描**：`POST /projects/{ref}/anonymization/scan`（multipart）与 `/scan-ref`（JSON）支持 `?async=true` 或文件 >8MB 时：持久化文件 → 创建 `AnonymizationJob` → 创建 `Job(kind='anonymize', payload={anonymization_job_id, phase:'scan'})` → `jobqueue.submit` → 返回 `202 {job_id, anonymization_job_id, status, phase}`；小文件仍同步 201（兼容原客户端）。
- **脱敏**：`POST /apply?async=true` 先用条件 UPDATE 把状态 CAS 为 `applying`（并发只有一个成功），再入队 `phase='apply'`，返回 202。
- **原子槽位**：`anonymization.claim_scan_slot()`：PostgreSQL 用按 project_id 的 `pg_advisory_xact_lock`，SQLite 依赖写事务串行；检查 active + 插入在同一事务内，消除“同时通过检查”的竞态。`ACTIVE_STATUSES` 增加 `applying`。
- **Worker**：`_run_anonymize_job` 支持 scan/apply；fenced job + 租约；scan 已完成 / apply 已 applied 时直接回报（重试不重复生成副本；副本存在且哈希存在才认幂等）；`cancelled` 任务不再执行；失败写 Job failed 且不留下半成品。
- **取消**：`DELETE /anonymization/{job_id}` 同时把对应队列 Job 置 cancelled，worker 认领前即跳过。
- **前端**：`AnonymizationPanel` 支持同步/异步返回（`isAsyncAck`）、1.5s 轮询恢复（刷新页面回来看列表即可续看）、进度文案、取消按钮、错误提示；图片未检查/替换入口与 SHA256 展示。

## 验证证据

- `tests/test_anonymization_async.py`（6 个用例，全部通过）
  - 202 队列指针 + worker 完成扫描（Job done、AnonymizationJob scanned）；
  - apply phase 生成副本并 passed；同一 Job 重跑幂等（sanitized_sha256 不变）；
  - 并发提交第二个扫描 409；扫描完成未确认仍占槽；
  - 取消后 Job cancelled、claim_next 取不到、任务不通过；
  - worker 失败落 Job failed（不产生副本）；
  - 人为把同步阈值降到 16 字节验证大文件自动 202。
- 既有 `test_anonymization_api/security` 全部通过。

## 限制

- 同步阈值 8MB 是代码常量；真实 50MB 走异步已在压测中确认（见 PERFORMANCE_STRESS_REPORT），但本机 tesseract 缺失，OCR 图片处理耗时未测。
- 多 worker 下的 PG 并发正确性由 advisory lock 保证，专项 PG 用例在 `tests/postgres`（1052 passed）中覆盖通用并发/迁移场景。
