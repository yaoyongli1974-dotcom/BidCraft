# v0.34.3 剩余风险清单

以下风险均为**已明确限定范围**的非阻断事项；每条记录现状、影响与后续计划。

## R-01 Webhook 投递为 at-least-once（非 exactly-once）

- 现状：告警事件持久化 + 数据库租约抢占 + 稳定事件 ID；Worker 在“已发送、尚未回写”阶段崩溃时，另一 Worker 可在租约过期后重发。
- 影响：接收端可能收到重复通知；不会造成资金数据错误。
- 保护：接收端应依据事件 ID 做幂等；重复事件有 `REPEAT` 类型标识。
- 计划：v0.34.4 评估接收端幂等键强制校验与投递状态回执。

## R-02 扫描租约在 PG 上依赖 `SKIP LOCKED`，SQLite 无行锁语义

- 现状：游标持久化于 `reconciliation_scan_cursors`；PG 采用 `FOR UPDATE SKIP LOCKED`，SQLite 用短事务推进。
- 影响：SQLite 多 Worker 可能偶发重复扫描同一页；dry-run/幂等入账保证不会重复入账。
- 计划：如需 SQLite 严格单扫，v0.34.4 增加条件更新租约列（需新迁移）。

## R-03 支付重试状态仍部分保存在进程内

- 现状：`_SCHEDULE_STATE` 仅用于退避/近期扫描降权；游标与统计已持久化。
- 影响：Worker 重启后退避记忆丢失，可能立即重试一次失败订单；不会造成重复入账。
- 计划：v0.34.4 评估将失败次数与下次可扫时间并入 `0020` 表（兼容迁移）。

## R-04 PostgreSQL 16 相关兼容组合（已关闭）

- 现状：本地仅有 PG 17.12 与 pg_dump 17.12；PG16 涉及的三组由云端 CI matrix 覆盖。
- 证据：云端 main run `46290147168`（commit `77188ad`）四个 leg 各 1 测试、0 跳过、0 失败；CI_REPORT（artifact `15321943597`）总体 PASS。
- 影响：无阻断影响；本地环境限制仍存在，但云端证据已满足验收。
- 计划：后续版本扩展 PG15/18 组合时沿用同一 matrix 模式。

## R-05 告警事件裁剪可能丢失极早期历史事件

- 现状：每 fingerprint 最多 50 条、全局 2000 条；状态最多 1000 条。
- 影响：超量后旧事件被清理，审计需依赖既有 `AuditLog`。
- 计划：如需长期审计，v0.34.4 接入独立归档存储。

## R-06 全量回归受 /tmp tmpfs 容量影响

- 现状：曾因 `/tmp/pytest-of-yao` 累积 2.5G 导致 `database or disk is full`；已重定向 `PYTEST_DEBUG_TEMPROOT` 至 `/home/yao/.cache/pytest-tmp`。
- 影响：仅影响本地测试环境，不影响生产。
- 计划：CI 使用独立 runner 临时目录，无需额外处理。

## R-07 容器运行时本地不可验证

- 现状：本机无系统 Docker；rootless podman/buildah 受 cgroup/devpts/libsubid 命名空间限制。v0.34.3 云端 main run `46290147168` 的 docker job（生产镜像 + compose hardening + readiness probe）已成功。
- 影响：本地不能替代云端容器证据；放行以云端为准且已满足。
- 计划：后续如需本地容器验证，需具备真实 Docker daemon 或可运行的 rootless runtime。
