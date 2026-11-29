# BidCraft v0.34.4 RC 主验收报告

- 版本：0.34.4（基线 0.34.3 / 任务书基线 `77188ad8302182dd7216e0a9ff4d67b613869a34` / 实际编码基线 `4bc2fd37076048a4ad026f5a3aa5e42cd02e4c4e`）
- 生成时间：2026-11-30
- 环境：Linux，Python 3.13.5，pytest 9.2.0，ruff 0.17.5，Alembic 1.20.1，SQLite（WAL，busy_timeout=30000）
- 判定：**FAIL（发布门禁未通过；代码层改造已完成）**

## 已完成改造

1. 对账调度失败状态落库（`reconciliation_schedule_state`）+ 有上限指数退避、抖动、错误分类、成功清除，保留 `_SCHEDULE_STATE` 兼容 shim。
2. 扫描游标新增租约字段（owner/token/expires/generation/acquired），原子条件 UPDATE + rowcount + Token/Generation fencing；PG `SKIP LOCKED` 保留。
3. 告警 durable outbox + 稳定 Event ID + HMAC-SHA256 签名头 + 有界重试 + Dead Letter + 管理员人工重放 + AuditLog。
4. 告警历史归档表、SHA256 校验、归档先于裁剪、幂等与失败保护。
5. 发布证据校验器 `scripts/validate_release_evidence.py`（fail-closed）与结构化清单 `release-evidence.json`，CI 新增 reliability/smoke/evidence 作业并进入必需门禁。
6. 运行时指标 vs 管理员只读诊断 API；故障注入与真实线程并发测试。

## Required Gate 真实状态

| Gate | 状态 | 证据 |
|---|---|---|
| ruff / lint | PASS | `ruff check bidcraft tests scripts` 0 错误 |
| 104 项本地新增测试 / SQLite 集成 | PASS（1 SKIP） | `tests/test_v0344_*.py` JUnit 见 `artifacts/`：103 PASS / 1 SKIP（本地 SQLite 环境的 PG 回归）；真实 PG 对应 6 项在同批 PG 执行中 PASS |
| 全量后端回归 | PASS | `pytest -q` exit 0：3975 collected / 2908 passed / 1067 skipped（环境 opt-in）/ 0 failed，日志见 `artifacts/full-backend-final.log` |
| PostgreSQL 真实执行 | PASS | 本地嵌入式 PG16.16/PG17.12：`tests/postgres` 各 1046 项（6 skip 有因），v0344 可靠性 6/6，四组合恢复矩阵 4/4；JUnit 见 `artifacts/pg*-junit.xml` |
| 云端 CI Required Jobs / CI Run / Tag SHA | PENDING | 本地无 GITHUB_RUN_ID / 无 v0.34.4 tag |
| Artifact 校验 / JUnit 门禁 | PENDING | 仅本地 JUnit，云端产物不存在 |
| Release Evidence | INCOMPLETE | `decision=PENDING`，校验器 exit 2 |

## 判定说明

按任务书第十六节，未验证的关键迁移（PG）、缺失的 CI 必需门禁与缺失的 Tag/Commit/CI 证据属于 FAIL 条件；不得将本地 PASS 外推为发布 PASS。
本版本**不得打 v0.34.4 tag、不得部署生产**；待云端 CI 14+ Job 全绿、PG 矩阵四组合与 artifact/JUnit 校验完成后可由 CI 自动推导 PASS。
