# v0.34.3 安全测试报告

## 已执行

| 项目 | 结果 |
|---|---|
| `ruff check bidcraft tests scripts` | All checks passed |
| bandit SAST（v0.34.2 已修复 B608，本轮未引入新的 `text(f"...")` SQL） | 由 CI `security-sast` job 覆盖 |
| ZIP 路径穿越 / Symlink / 资源限制 / Manifest 安全（v0.34.2 资产回归） | 定向回归通过 |
| 恢复目标保护（phase 5 新测试） | 定向回归通过 |
| 日志脱敏（`_safe_error_summary`） | 15 例分类测试含凭据脱敏断言 |
| 告警接口 RBAC | 新增 4 接口全部 `require_super`，回归批次通过 |
| Webhook SSRF | 沿用既有 Webhook URL 配置，未新增任意 URL 输入 |

## 资金安全

- 唯一索引 `uq_recharge_orders_transaction_id_nonempty` 保留。
- `billing.mark_paid()` 未被重实现或绕过；对账仅调用既有原子入账。
- dry-run 无余额/流水/订单状态修改。
- 未提交交易不作为成功统计，提交后校验流水。
- 并发同交易号测试：5 轮真实 SQLite 线程竞争，最多一次入账，余额与流水一致。

## 未验证

- 云 CI 安全扫描结果待 `11_CI_AND_TEST_MATRIX_REPORT.md` 回填。
- 未使用真实生产支付或生产数据库。
