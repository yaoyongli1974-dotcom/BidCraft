# CI 与安全门禁报告（机器生成）

- CI Run ID: `未提供（本地生成）`
- CI Overall Status: `PENDING`
- CI Verified Commit: `3ca882e1122772427c907d2e9cc940aedf447b80`

## CI Jobs

- python-lint: PENDING
- python-tests: PENDING
- docker-image: PENDING
- web: PENDING
- postgres: PENDING
- postgres-compat-matrix: PENDING
- docx-render: PENDING
- security-dependency-audit: PENDING
- security-sast: PENDING
- security-secret-scan: PENDING
- reliability-tests: PENDING
- long-running-reliability-smoke: PENDING
- release-evidence-validation: PENDING

## 安全门禁

依赖安全审计、Bandit SAST、Secret Scan 均为 Required Job，不允许 continue-on-error、
`|| true` 掩盖失败、删除测试或 Mock 替代真实数据库。发布证据校验纳入正式 CI。
本地安全扫描与云 CI 结果差异在 `08_REMAINING_RISKS.md` 说明。
