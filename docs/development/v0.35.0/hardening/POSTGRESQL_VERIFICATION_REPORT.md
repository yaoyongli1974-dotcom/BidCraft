# PostgreSQL 验证报告（v0.35.0 RC1）

## 环境（本机真实 PostgreSQL）

- 镜像：`postgres:17`（Docker），`127.0.0.1:55432`，库 `bidcraft_test`
- 驱动：`psycopg 3.3.9`，连接串通过 `BIDCRAFT_TEST_PG_URL` 注入
- 执行：`BIDCRAFT_TEST_PG_URL=... .venv/bin/python -m pytest -q -o addopts="" tests/postgres`

## 结果

```
1052 passed, 3 skipped, 1 warning in 104.33s
```

- 覆盖：迁移矩阵（含 SQLite→PG 全链 upgrade/downgrade）、并发 Job、租约/fencing、reaper、里程碑/质检并发、跨企业权限隔离、事务回滚、迁移权限、可靠性 API 等既有 PG 专项。
- 新增 `tests/postgres/test_v0350_fk_integrity.py`（3 passed）：
  1. head 后 `anonymization_jobs/findings` 外键集合与 ORM 完全一致，`delete_rule=CASCADE` 真实存在于 information_schema；
  2. 删除 job 级联删除 findings；删除项目级联删除任务（无孤儿）；
  3. downgrade→upgrade 保留业务数据、迁移回环恢复外键与单 head。

## 说明

- 本机此前无 PostgreSQL 服务端，本轮通过 Docker 启动真实 PG 完成验证；CI 的 PostgreSQL job 仍是最终发布门禁。
- 3 个 skipped 为既有环境/可选依赖条件跳过（非本轮新增）。
