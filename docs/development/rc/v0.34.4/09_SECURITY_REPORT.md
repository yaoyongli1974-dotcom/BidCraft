# 专项九：安全与敏感数据

- 仅超级管理员可访问新增 `/admin/alerts/outbox*`、`/admin/reconciliation/health`、`/admin/reliability/summary`；重放需 RBAC 且写 AuditLog；诊断 API 只读。
- Event ID/租约 Token 不通过 API 暴露；诊断响应不含 lease_token、payload、Webhook Secret、Authorization Header。
- Webhook Secret 仅环境变量；签名 HMAC-SHA256；URL 凭证脱敏；失败摘要限长；payload 8192B 上限；错误响应限长。
- 指标不含订单号/用户 ID/Token/密钥；查询均分页（上限 200/1000）。
- `ruff check` 通过；`scripts/bandit_gate.py` 既有门禁未削弱；云端 gitleaks / npm audit / SAST 作业未本地执行，记 PENDING。
- 未连接生产数据库，未修改生产数据或 Tag。
