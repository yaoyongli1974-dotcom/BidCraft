# 专项五：告警历史归档与长期审计

## 实现

- 新表 `alert_archive`（迁移 0023）：event_id 唯一、fingerprint、event_type、severity/message/metric/value/threshold/labels、notification_status、created_at、archived_at、archive_batch_id、archive_checksum SHA256。
- `alert_archive.py`：`archive_alerts()` 按保留期（默认 365 天，`BIDCRAFT_ALERT_ARCHIVE_DAYS`）与上限筛选；先按 event_id upsert 归档并校验 checksum，再仅裁剪已成功归档的 event id；失败不删原事件；重复执行幂等。
- `verify_archive()` 可重算 SHA256；`query_archive()` 提供分页查询；`archive_stats()` 输出归档统计。AuditLog 保留既有 actor/时间/详情能力，不重复建立审计系统。

## 验证

`tests/test_v0344_alert_archive.py` 9 项通过：幂等、checksum、先归档后裁剪、归档失败阻断裁剪、批次恢复、查询、保留策略、迁移。归档期限以可配置策略表达，实际数据保护政策需运维确认（见 12 号报告）。
