# BidCraft v0.34.1 阶段 5：备份恢复与演练门禁报告

> 对应基线报告遗留问题 **V0341-GAP-02（P0，恢复演练 CI 假绿色）**。
> 本阶段把「opt-in / NOT VERIFIED 退出 0」改为**强制真实恢复演练**，新增 restore-check CLI 与临时目录恢复服务。

## 1. 范围与问题回顾

基线状态：

- `tests/test_fix3_backup_drill.py` 通过 `skipif` 默认跳过（仅 `BIDCRAFT_RESTORE_DRILL=1` 才运行）。
- CI step（`.github/workflows/ci.yml`）在未配置 `vars.BIDCRAFT_RESTORE_DRILL` / `secrets.BIDCRAFT_RESTORE_DRILL_CREDENTIAL` 时打印 `NOT VERIFIED` 并 **exit 0**，被任务书明确列为禁止的假绿色。
- `cli.py` 仅有 `backup` / `backup-prune` / `backup-verify`，缺少 `restore` / `restore-check`。

## 2. 实际改动

### 2.1 新增 `bidcraft/services/restore_drill.py`（~165 行）

`run_restore_drill(archive, *, check_api=True) -> dict`：

1. 解压备份 zip 到临时目录，断言 `bidcraft.db` / `secret.key` / `manifest.json` 存在。
2. 按 manifest 校验 `data_files` 的 SHA256（防止备份后文件被篡改）。
3. 读取 `alembic_version` 并断言等于 `EXPECTED_HEAD = "0018_file_checksums"`。
4. `PRAGMA integrity_check == ok`。
5. 用 `security.encrypt_secret` / `decrypt_secret` 做密钥往返校验（校验 secret.key 可用）。
6. 临时切换 `settings.home` 到恢复目录、`settings.secret_key=""`，`reset_engine_for_tests` 指向恢复出的 DB，`init_db()` 后读取 `User.username` 样本，确认业务数据真的落库。
7. 可选：`TestClient(app).get("/health/live")` 返回 200（API smoke）。
8. `finally` 无条件恢复全局 `settings.home` / `settings.secret_key` 并重置引擎回源库，避免污染后续测试。

失败统一抛 `DrillError`。

### 2.2 `bidcraft/cli.py` 新增 `restore-check` 命令

- 位置：`backup-verify` 之后。
- 参数：archive（位置）、`--no-api`（跳过 API smoke）。
- 成功输出「恢复演练通过：迁移 {head}，数据文件 {n} 个，API smoke OK/SKIP」。
- `DrillError` → 红色报错 + `typer.Exit(1)`。

### 2.3 `.github/workflows/ci.yml` 强制门禁

旧 step（opt-in，`NOT VERIFIED` exit 0）替换为：

```yaml
- name: Restore drill (forced, real temporary-home restore)
  run: |
    set -euo pipefail
    uv run --frozen pytest -q -o addopts="" tests/test_v0341_restore_drill.py
    echo "RESTORE DRILL: VERIFIED"
```

演练失败即 step 失败 → CI 红，不再存在「未执行也通过」的路径。YAML 已通过 `yaml.safe_load` 语法校验。

### 2.4 新增 `tests/test_v0341_restore_drill.py`（3 用例）

- `test_restore_drill_verifies_everything`：真实恢复后 head / 完整性 / data_files SHA256 / 密钥 / API smoke / 用户样本全部验证；返回后全局状态复原。
- `test_restore_check_cli_succeeds`：`CliRunner` 调用 `restore-check --no-api`，exit 0。
- `test_restore_drill_fails_on_bad_manifest_sha256`：篡改 manifest 中某 data_file 的 SHA256 → `DrillError` 匹配 "SHA256"（证明演练 fail-closed）。

## 3. 验证结果

- 新增恢复演练用例：**3 passed**（1 warning 为 TestClient 弃用提示）。
- 关联回归（`test_backup.py` / `test_fix2_runtime_backup.py` / `test_fix3_backup_drill.py` / 新增用例）：**14 passed, 1 skipped**。该 1 skipped 为旧 opt-in 用例，已被新的强制用例取代。
- 全量回归：后端 **2614 passed / 1051 skipped / 2 warnings**，EXIT=0；真实 PostgreSQL **1064 passed / 1 skipped**，EXIT=0；前端 68 files / 499 tests passed、build 通过。

输出：`/home/yao/v0341_phase5_{full,pg,web}.out`。

## 4. 恢复门禁核对

| 门禁项 | 结论 |
|---|---|
| 演练必须真实执行 | CI step 无条件运行 `tests/test_v0341_restore_drill.py`，无 skip 分支 |
| 演练失败即失败 | `DrillError` → CLI exit 1 / pytest 失败 → CI 红 |
| 业务数据 | 恢复后读取 `User.username` 样本验证 |
| 迁移 head | 断言 `0018_file_checksums` |
| 文件 SHA256 | 校验 manifest.data_files；篡改测试证明 fail-closed |
| 密钥 | encrypt/decrypt 往返校验 |
| API smoke | `/health/live` 返回 200 |

## 5. 风险与后续

- 强制演练覆盖 SQLite（生产单机默认部署路径）。PostgreSQL 的真实 `pg_dump` → `psql` 恢复到独立实例的演练**尚未实现**，作为剩余风险登记（生产 PG 仍为 v0.34.0 的 NOT VERIFIED 项）。
- 演练使用临时目录与合成业务数据，不触碰生产数据或真实密钥。
- V0341-GAP-02 的 CI 假绿色问题已关闭；PG 恢复演练留待 `10_REMAINING_RISKS.md`。

## 6. 阶段结论

**Phase 5 完成。** 恢复演练从 opt-in 假绿色改为强制真实门禁，新增 restore-check CLI 与 verify 服务；全量回归三绿。
