# v0.34.3 API 与前端兼容性报告

## API 变更

### 保持兼容

- `POST /admin/payment/reconcile`：URL、method、`require_super`、原有参数（`dry_run`、`limit`）
  与原有响应字段保持不变；新增可选字段：`reconciled_now`、`already_reconciled`、
  `would_reconcile`、`commit_verified`、`outcome_counts`、`batch_aborted`、`duration_ms`。
- `GET /admin/billing/reconcile`、`GET /admin/metrics`、CLI `reconcile-payments` 未改动契约。
- 备份/恢复 CLI、Restore Check、告警 Webhook 载荷（`alert.firing/repeat/resolved`）保持不变。

### 新增（仅管理员，均 `require_super`）

- `GET /admin/alerts`
- `GET /admin/alerts/{fingerprint}`
- `GET /admin/alerts/{fingerprint}/events`（分页）
- `POST /admin/alerts/{fingerprint}/acknowledge`（写操作人 + AuditLog）

未降低既有权限，未新增面向普通用户的管理接口。

## 前端

- 本轮无 UI 重构；仅版本号文件更新（`web/package.json`、`web/package-lock.json`）。
- 前端 typecheck / lint / test / build 的实际结果见 `11_CI_AND_TEST_MATRIX_REPORT.md`。

## 安全边界

- 所有新增错误分类仅返回受控 `reason_code`，不返回原始异常、密钥、数据库 URL、支付凭据。
- dry-run 统计不会显示为真实入账。
