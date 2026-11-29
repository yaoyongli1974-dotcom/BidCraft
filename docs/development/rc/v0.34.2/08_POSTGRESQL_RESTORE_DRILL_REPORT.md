# BidCraft v0.34.2 真实 PostgreSQL 恢复演练报告

## 环境与隔离

- PostgreSQL 17.12（本地独立实例，端口 55432，用户 bidcraft_test，trust 认证），非生产库。
- 客户端 `pg_dump/psql` v17.12 来自 `/tmp/opencode/pgsetup/root/usr/lib/postgresql/17/bin/`；无需 Docker。
- 每次测试通过 AUTOCOMMIT 管理连接创建两个一次性库 `bidcraft_restore_src_<uuid>` / `bidcraft_restore_dst_<uuid>`，结束时 `DROP DATABASE ... WITH (FORCE)` 强制清理。

## 流程与验收

```
创建源库 → init_db（Alembic 0001→0018）→ 写入 User/Project/RechargeOrder(paid)/CreditTransaction/JobEvent/ImageAsset/secret.key/数据文件
→ CLI backup（pg_dump）→ run_postgres_restore_drill(目标库)
→ psql -v ON_ERROR_STOP=1 导入 → 校验方言/版本、alembic_version=0018_file_checksums
→ 校验 users/projects/recharge_orders/credit_transactions/job_events/image_assets 行数
→ 校验 paid 订单与用户关联、非空业务数据 → 校验 dump/secret SHA256
→ 切换 settings 后验证 secret 加解密往返 → API /health/live smoke → ORM 读回真实数据 → 清理
```

兼容性：pg_dump 17 输出的 `SET transaction_timeout` 由 `_compat_dump_for_server()` 在临时目录流式剔除（PG16 服务可识别）；原始 dump SHA256 在转换前已校验。

显式拒绝目标库等于当前运行库、拒绝非 PG 目标、拒绝非测试命名库。

## 证据

```
BIDCRAFT_TEST_PG_URL='postgresql+psycopg://bidcraft_test@127.0.0.1:55432/bidcraft_test' \
BIDCRAFT_PG_BIN_DIR='/tmp/opencode/pgsetup/root/usr/lib/postgresql/17/bin' \
LD_LIBRARY_PATH='/tmp/opencode/pgsetup/root/usr/lib/x86_64-linux-gnu' \
.venv/bin/pytest -q tests/postgres/test_v0342_pg_restore_drill.py
2 passed
```

结论：真实 PostgreSQL 备份→恢复→数据/密钥/API 验证完成，不是仅验证连接成功；SQLite 演练结果未被当作 PG 证明。
