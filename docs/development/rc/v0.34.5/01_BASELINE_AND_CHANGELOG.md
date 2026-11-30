# v0.34.5 基线与变更（机器生成）

- 基线版本：v0.34.4
- 基线 Commit：`2d02268ffac77f2f7b83b76f7383d71e11196d44`
- 目标版本：v0.34.5
- 工作分支：`fix/v0.34.5-release-gate-hardening`

## 修改范围

- `scripts/validate_release_evidence.py`：不可降级门禁、真实 Artifact 校验、JUnit 复核。
- `scripts/generate_release_evidence.py` / `scripts/finalize_v0345_evidence.py`：证据自动生成。
- `bidcraft/services/alert_delivery.py`：fencing 原子回写、状态机注释。
- `tests/test_v0344_release_evidence.py`：新增绕过/路径安全/JUnit 篡改测试。
- `tests/test_v0345_outbox_atomic_fencing.py`：SQLite 真实并发与过期租约测试。
- `tests/postgres/test_v0345_outbox_fencing_pg.py`：真实 PostgreSQL 并发测试。
- `.github/workflows/ci.yml`：v0.34.5 证据门禁、PG 可靠性 JUnit、对齐必需套件。
- v0.34.4 报告：修正 SENDING 与 SQLite 租约计数不一致。

未重建调度持久化、SQLite 扫描租约、Alert Outbox、告警归档、HMAC/重试/Dead Letter/人工重放。
无新增数据库迁移，Alembic 保持单一 Head。
