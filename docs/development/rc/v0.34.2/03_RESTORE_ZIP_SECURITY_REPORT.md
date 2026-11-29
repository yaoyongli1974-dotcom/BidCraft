# BidCraft v0.34.2 备份恢复 ZIP 安全报告

## 改造

新增 `bidcraft/services/restore_zip.py::safe_extract_backup()`，删除演练中的 `bundle.extractall()` 与无界 `bundle.read()`：

- 成员路径：拒绝 NUL、空、反斜杠、Unix/Windows 绝对路径、UNC、`..` 段、超长路径/文件名；NFKC 规范化后必须与原始一致。
- 类型：读取 ZIP `external_attr >> 16`，仅允许普通文件/目录；拒绝 S_IFLNK 与字符/块/FIFO/Socket 特殊文件。
- 冲突：重复成员（含 NFKC+casefold 等价）、文件/目录路径冲突、文件作为目录前缀均拒绝。
- 资源：`RestoreLimits`（归档 2 GiB、成员 5000、单成员 512 MiB、总解压 2 GiB、压缩比 200、manifest 5 MiB、路径 512、文件名 255），流式 1 MiB 读取并累计字节。
- 写入：`os.open(O_WRONLY|O_CREAT|O_EXCL|O_NOFOLLOW, 0o600)`，拒绝覆盖与符号链接跟随；父目录逐级 `lstat` 拒绝 symlink；实际字节数与 SHA256 双重校验。
- Manifest：逐条复核路径、sha256 格式、bytes、重复项、ZIP 成员一致性、关键文件存在、无未授权额外文件；同时校验 `db_sha256` 与 `secret_key_sha256`。
- 清理：任何异常立即 `shutil.rmtree(restore_home)`，不进入数据库恢复/Migration/API Smoke。
- 演练修正：`settings.secret_key` 清空置于 secret 探测之前，避免探测原密钥。

## 证据

```
.venv/bin/pytest -q tests/test_v0342_restore_zip_security.py
43 passed（含 2 项 pg_dump 兼容 shim 用例）
.venv/bin/pytest -q tests/test_v0341_restore_drill.py tests/test_fix3_backup_drill.py
全部通过
```

另含 PG17→PG16 dump 兼容处理（流式剔除 SET transaction_timeout，SHA256 先行校验）。
覆盖 10 类路径攻击、symlink、4 类特殊文件、重复/大小写/Unicode 冲突、7 类 Manifest 攻击、7 类资源限制、损坏 ZIP、非空目标目录、恶意 ZIP 不改变源库。

结论：ZIP Slip / 路径穿越 / 符号链接 / 文件覆盖 / 资源耗尽 / 恶意 Manifest 均已封堵。
