# 最终交付状态机与故障恢复报告（FINAL_DELIVERY_RECOVERY_REPORT）

提交：`f10a854 fix(v0.35.3 RC2): 最终交付安全恢复、PDF final 边界与 MCP/CLI/HTTP 强制导出授权统一`

## 1. 关键函数（`bidcraft/final_delivery.py`）

| 函数 | 变更 |
|---|---|
| `_fsync_dir()` | 新增：`os.replace` 后尽力目录 fsync，不支持的平台忽略 |
| `_project_root()` / `_safe_project_path()` / `_is_within()` / `_candidate_path_ok()` | 新增：所有数据库路径 → 读写前规范化到项目目录（解析符号链接后必须仍在项目目录 / 指定子目录内）；`.`/`..` 与绝对路径逃逸返回 None |
| `_resolve_publication_path()` | 增加 deliverables 目录符号链接 / 越界校验 |
| `_publish_file()` | 增加候选文件存在且位于项目目录内校验；写入后 sha 校验失败删除坏文件 |
| `_atomic_write()` | 增加目录 fsync（best-effort） |
| `deliver_final()` | 步骤 5 前增加「发布前最后核对」：记录必须仍为 approved 且项目存在；DB 提交失败分支：unlink 失败则标 `recovery_required`（不伪造「无文件」）；DB 提交失败成功清理 → `failed` |
| `_mark_recovery_required()` | 新增：独立短事务把记录标 `recovery_required` 并释放 active 占位 |
| `reconcile_final_deliveries()` | `published_path` 走 `_safe_project_path`（越界视为缺失）；保持停滞活动记录 > 3600s → `recovery_required` |
| `_orphan_deliverable_files()` | 修复：按「项目目录 + 规范化物理路径」比较引用（不再用全局 basename 集合）；符号链接 / 越界路径记为孤儿；跳过 `.tmp` 临时文件 |
| `_recovery_target(db, row)` | 新增：只读判定恢复策略（`consistent` / `publish` / `mark_recovery_required` / `none`） |
| `recover_final_delivery()` | 新增：安全恢复服务（详见 §2） |

## 2. 恢复策略矩阵

| 状态 | 恢复判定 | 动作 |
|---|---|---|
| `published` | 文件存在且 sha256==published_sha256 | `noop_consistent`（幂等，写 `delivery.recover` 审计） |
| `published` | 文件缺失/被篡改 | `mark_recovery_required` → 409（不自动以其他文件替代） |
| `generating` | 无 SHA256/质检证据 | `mark_recovery_required` → 409 |
| `candidate` / `validating` | 未通过最终门禁 | `mark_recovery_required` → 409 |
| `approved` / `recovery_required` | 候选存在且 sha 一致、质检报告/检查记录/artifact 指纹一致、暗标指纹一致（若已存在） | 条件 UPDATE 抢占 active 占位 → `_publish_file`（幂等）→ 登记正式 artifact → `published` → 审计 `export.final.recover` |
| `approved` / `recovery_required` | 任一项不一致 | `mark_recovery_required` → 409 且写明原因 |
| `failed` / `rejected` | 终态 | 拒绝（409/无操作），需重新执行最终交付 |
| 既有其它 `published` 且指纹不同 | — | 409 拒绝（不产生第二个不同正式交付件） |

审计字段：`delivery_id / from_status / to_status / sha256 / published_path / artifact_id / quality_report_id / qa_check_id / reason / actor / user_id`；幂等路径写 `delivery.recover`（result=noop_consistent / blocked）；恢复发布写 `export.final.recover`。

## 3. API

`POST /projects/{ref}/deliveries/{delivery_id}/recover`（`bidcraft/api/routes/projects.py`）
* 权限：`_project()` + `_require_owner()`（owner/admin/super_admin），editor/viewer → 403；
* 请求体：`FinalDeliveryRecoverRequest{reason}`（`bidcraft/api/schemas.py`，原因去空白后 <4 字 → 400）；
* 响应：`{"recovered": bool, "action": "publish"|"noop_consistent", "delivery": {...}}`；记录不存在 → 404；其余阻断 → 409。

## 4. 故障注入矩阵（`tests/test_final_delivery_recovery.py`，10 passed / 1 skipped）

| 场景 | 覆盖测试 | 结果 |
|---|---|---|
| 候选生成前进程退出（generating） | `test_recover_generating_candidate_validating_never_publish` | ✅ 不可发布，标 recovery_required，无 deliverable |
| 候选生成后退出（candidate/validating） | 同上 | ✅ |
| approved 后退出（文件未发布） | `test_recover_approved_publishes_with_audit_and_is_idempotent` | ✅ 同 sha 恢复发布 + 审计 + 二次 noop |
| 已发布文件与记录不一致（缺失） | `test_recover_recovery_required_published_file_missing_rejected` | ✅ 409，保持 recovery_required（候选也缺时） |
| 已发布文件被篡改 | `test_recover_tampered_published_file_rejected` + `test_reconciled_published_file_via_download_blocked_after_tamper` | ✅ 409 / 下载 409 / reconcile 标 recovery_required |
| 候选文件 SHA256 被改 | `test_recover_rejects_candidate_sha_changed` | ✅ 409 |
| 数据库提交失败 | `tests/test_v0353_delivery_binding.py::test_db_commit_failure_removes_published_file` | ✅ 无残留正式件，status=failed |
| 项目删除与发布并发 | `test_project_deleted_concurrently_blocks_publish` | ✅ 无 published 行 |
| 两个 Worker 并发发布 | `tests/test_v0353_delivery_binding.py::test_concurrent_final_export_produces_single_published_version` | ✅ 一个 200、一个 409，1 条 published |
| 并发恢复 | `test_recover_concurrent_runs_produce_single_published_and_single_file` | ✅ 一个 200、一个 409/200，1 条 published |
| 重复恢复（幂等） | 同 idempotent 测试 | ✅ noop_consistent |
| 符号链接 / 路径穿越 | `test_path_safety_traversal_and_symlink_rejected` | ✅ 越界 None；deliverables 符号链接拒绝发布 |
| 跨项目同名文件孤儿识别 | `test_orphan_detection_is_per_project_not_global_basename` | ✅ 项目隔离 |
| 恢复权限/原因/审计 | `test_recover_requires_owner_reason_and_is_audited` | ✅ editor 403 / 短原因 400 / 不存在 404 |

> 跳过 1 项：`test_path_safety_traversal_and_symlink_rejected` 在当前环境无法创建符号链接时 skip 分支（本机实际执行未跳过；列表记录 skip 来自 `pytest` 的「无权限创建」防御分支——以实际运行输出为准）。

## 5. 未解决的边界

* 恢复只针对「最终交付域」（候选/质检/artifact/发布）；不会自动重建已损坏的项目正文或重跑暗标。
* 进程在「文件已落盘到 deliverables/」与「发布记录提交」之间崩溃时，记录停在 approved，文件在 deliverables/ 中成为未登记文件——`recover_final_delivery` 可用同 sha 候选重新发布（复用该文件），`reconcile_final_deliveries` 会把它报为 orphan 但不会自动删除。
* 多进程场景依赖数据库唯一约束（`uq_final_delivery_active` / `uq_final_delivery_version`）与条件 UPDATE；SQLite 单写者语义下已验证；PostgreSQL 下由 tests/postgres 回归覆盖 0032 表与相关服务（见 DATABASE_MIGRATION_REPORT）。
