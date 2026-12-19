# 数据库迁移报告（v0.35.0）

## Alembic 版本链

基线：`0024_personnel_cert_fields`（main dcb3ad0）。本轮新增 6 个 revision，单 head：

```
0024_personnel_cert_fields
  └─ 0025_anonymization          暗标任务与发现（2 张新表）
       └─ 0026_delivery_quality  交付质检（3 张新表 + quality_reports 4 列）
            └─ 0027_template_center 模板中心（2 张新表）
                 └─ 0028_bid_workflow 里程碑/任务（2 张新表）
                      └─ 0029_bid_outcomes 投标结果（1 张新表）
                           └─ 0030_quality_remediation 质量整改（quality_findings 6 列 + 1 索引）
```

## 新增表与列

| Revision | 表 / 列 | 说明 |
| --- | --- | --- |
| 0025 | `anonymization_jobs`、`anonymization_findings` | 暗标任务/发现；唯一约束 `(job_id, finding_id)`；SHA256、JSON 报告字段 |
| 0026 | `delivery_artifacts`、`delivery_qa_checks`、`delivery_qa_waivers`；`quality_reports.source/artifact_id/artifact_sha256/previous_report_id` | 交付文件指纹与质检状态机；旧列全部可空保持历史兼容 |
| 0027 | `bid_templates`、`bid_template_versions` | 个人/企业/平台受控模板与版本；唯一约束 `(template_id, version)` |
| 0028 | `bid_milestones`、`bid_tasks` | 里程碑与任务；项目内唯一 `(project_id, key)` |
| 0029 | `bid_outcomes` | 项目投标结果（won/lost/failed/cancelled），每项目至多一条 |
| 0030 | `quality_findings.assignee_id / due_at / evidence_files / history / reopened_at / reopened_by` + `ix_quality_findings_assignee_id` | 整改闭环；历史行为 NULL/空列表 |

## 兼容性与幂等

- 所有新增表沿用项目约定：String(36) UUID 主键、naive UTC 时间戳、JSON 列；新表外键带显式 `ondelete`（CASCADE 或 SET NULL）。
- 每个 revision 的 upgrade/downgrade 均通过 `inspect()` 判存，重复执行幂等；SQLite 与 PostgreSQL 通用（`env.py` 开启 `render_as_batch=True`）。
- 0030 的 `assignee_id` 因 SQLite 不支持 `ALTER TABLE ADD COLUMN` 内联外键，按普通列添加（应用层校验用户存在），downgrade 在 SQLite 走 `batch_alter_table(recreate="always")` 重建表以移除带外键的列。
- 未在迁移中清空任何业务表；空库安装、旧库升级、历史行兼容均由 `tests/test_alembic.py`（含 downgrade→upgrade 往返与多版本可逆性）与 `tests/test_v0344_migration_compat.py` 覆盖。
- 测试辅助修复：`test_v0344_migration_compat.py` 改为动态读取 Alembic 单 head（保留单 head 断言），不再硬编码 `0024`；`test_v0344_reliability_api.py`、`test_v030_stage8_observability.py`、`test_v0330_retrieval_metrics.py`、`test_api_package.py` 的硬编码计数/键集合已按新增字段与路由适配。

## 验证结果

- `.venv/bin/python -m pytest -q tests/test_alembic.py` 通过（含全链 downgrade/upgrade）。
- `tests/test_v0344_migration_compat.py` 通过。
- 本地无 PostgreSQL 服务（仅安装客户端），`tests/postgres/` 集成用例在本地为 skip（需要 `BIDCRAFT_TEST_PG_URL`）；CI 的 PostgreSQL job 负责真实 PG 迁移验证。该缺口已在 FINAL_ACCEPTANCE_REPORT 标注为条件项。
