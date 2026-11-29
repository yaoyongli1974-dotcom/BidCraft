# 专项三：SQLite 多 Worker 扫描租约

## 实现

- 游标表新增 `lease_owner/lease_token/lease_expires_at/lease_generation/lease_acquired_at`（迁移 0021）。
- `acquire_scan_lease()`：先 upsert 保证 scope 行存在，再执行单条原子条件 UPDATE（空租约/已过期/本人所有）并自增 generation，仅 `rowcount == 1` 判成功；锁冲突使用有界重试（不无限等待）。
- `ScanLease.matches()` 同时校验 owner、不可预测 token、generation 与未过期；`_advance_cursor()` 与批次推进前均 `verify_scan_lease()`；`refresh_scan_lease()` / `release_scan_lease()` 均带 token+generation 条件，旧 Worker 不能释放新租约。
- 超时参数 `BIDCRAFT_RECONCILE_LEASE_TTL`（默认 60s，下限 0.01s）；心跳 `BIDCRAFT_RECONCILE_LEASE_REFRESH_EVERY`（默认每 16 笔或 TTL/3 之一先到时续租，续租失败立即停机）；Worker ID 来自 `BIDCRAFT_WORKER_ID`。PostgreSQL 保留原有 `with_for_update(skip_locked=True)`，并同样执行 fencing。

## 验证

`tests/test_v0344_sqlite_lease.py` 14 项（13 PASS / 1 SKIP）：单 owner、双/四 Worker 竞争、过期替换、token 必需、失效 Worker 不能推进/释放、generation 单调、刷新失败停机、崩溃恢复、busy 有限重试、scope 独立、PG 回归（SKIP）。使用真实 SQLite 文件库与真实线程，未用 Mock UPDATE 结果。
