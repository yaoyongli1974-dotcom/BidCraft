# BidCraft v0.34.1 阶段 3：支付对账与账务对账报告

> 对应基线报告遗留问题 **V0341-GAP-01（P0 主动支付对账缺失）** 与 **V0341-GAP-03（P0/P1 账务对账工具缺失）**。

## 1. 范围

本轮新增两个独立能力，严格限定改动文件：

| 能力 | 生产文件 | 测试/接口 |
|---|---|---|
| 主动微信支付对账 | `bidcraft/wechatpay.py`、`bidcraft/services/payment_reconciliation.py`、`bidcraft/api/routes/admin.py`、`bidcraft/cli.py` | `tests/test_v0341_payment_reconciliation.py` |
| 只读账务对账 | `bidcraft/services/billing_reconciliation.py`、`bidcraft/api/routes/admin.py`、`bidcraft/cli.py` | 同上 |

未改动 v0.34.0 既有支付回调、mark_paid、账务原子化实现。

## 2. 主动支付对账（GAP-01）

### 2.1 微信查单 API

`bidcraft/wechatpay.py::query_order(out_trade_no)`：

- APIv3 `GET /v3/pay/transactions/out-trade-no/{out_trade_no}?mchid={mchid}`，复用 `_authorization("GET", path, "")` 生成签名（path 含查询串，符合微信签名规范）。
- HTTP 404 → 返回 `{"trade_state": "NOTFOUND"}`（微信侧查无此单）；其它 4xx/5xx / 连接失败 / JSON 解析失败 → `PaymentError`。
- 返回值严格校验：`trade_state ∈ KNOWN_TRADE_STATES`、`amount.total` 为严格非负 int（bool 被拒）、`currency == "CNY"`、SUCCESS 必须有非空 `transaction_id`。
- 归一化输出：`trade_state`/`transaction_id`/`amount`/`currency`/`trade_type`。

### 2.2 A–F 状态机

`bidcraft/services/payment_reconciliation.py`：

| 状态 | 本地 | 微信 | 动作 |
|---|---|---|---|
| A | pending | SUCCESS | 校验金额一致；非 dry-run 调用 `billing.mark_paid(...)`（其条件 UPDATE `WHERE status='pending'` 即 claim/lock，rowcount 仲裁保证恰好一次入账），写审计 `billing.payment.reconcile_marked_paid` |
| B | paid | SUCCESS | 一致 → noop；`transaction_id` 或金额不一致 → alert |
| C | paid（或本地终态） | 未支付/REFUND | alert，**不自动退款**（需人工介入） |
| D | pending | USERPAYING/ACCEPTPAY/NOTPAY/... | noop（仍在支付流程） |
| E | pending | NOTFOUND | alert（本地孤儿单，需人工核对） |
| F | 任意 | 查询失败（PaymentError） | retry（记录 error，下一轮再试） |

`reconcile_one(...)` 支持注入 `wechat`（测试用）或 `query_fn`（默认 `wechatpay.query_order`）、`dry_run`、`actor`。`reconcile_all(...)` 扫描 `status ∈ {pending, paid}` 的微信订单（limit 上限 1000），返回 `{"dry_run", "scanned", "counts": {A..F}, "results": [...]}`，并对 alert/error 记日志。

**关键设计**：claim/lock 复用 `mark_paid` 的原子条件更新，不引入新锁机制；dry-run 默认开启，绝不误入账；重复执行时已入账订单落入 B（幂等）。

### 2.3 管理接口与 CLI

- `POST /admin/payment/reconcile?dry_run=true&limit=200`：`require_super(request)`，返回对账报告，写 `admin.payment.reconcile` 审计。
- `bidcraft reconcile-payments --dry-run/--apply --limit N`：默认 dry-run，打印各状态计数。

## 3. 账务对账（GAP-03）

`bidcraft/services/billing_reconciliation.py`（**完全只读**，不写任何账本）：

| 检查项 | finding code | 级别 |
|---|---|---|
| User.credits ≠ Σ CreditTransaction.amount | `BALANCE_MISMATCH` | ERROR |
| paid RechargeOrder 无 `kind='recharge', ref_type='order'` 流水 | `PAID_ORDER_NO_CREDIT` | ERROR |
| paid 订单入账金额与订单 credits 不符 | `PAID_ORDER_AMOUNT_MISMATCH` | ERROR |
| 非空 transaction_id 重复 | `DUPLICATE_TRANSACTION_ID` | CRITICAL |
| 项目退款流水 > 扣费流水 | `REFUND_EXCEEDS_CHARGE` | CRITICAL |
| PendingCharge 滞留超 TTL | `STALE_PENDING_CHARGE` | WARN |

输出 `{"generated_at", "dry_run": True, "summary": {...}, "findings": [...]}`，含严重级别计数；`render_markdown(report)` 生成 Markdown 表格。所有时间戳序列化统一走 `clock.iso_utc()`（带 +00:00，符合项目时区护栏 `tests/test_clock.py`）。

- `GET /admin/billing/reconcile`：`require_super(request)`。
- `bidcraft billing-reconcile --json PATH --markdown PATH --fail-on LEVEL`：写文件 + 打印 Markdown；命中阈值退出 1，非法级别退出 2。

## 4. 测试与验证

### 4.1 新增用例

`tests/test_v0341_payment_reconciliation.py`：19 passed。覆盖 A–F 六态、dry-run 无写入、apply 幂等、金额/交易号错配 alert、RBAC（匿名 401 / 非 super 403）、clean DB 无 finding、各类账务异常 finding、报告只读、Markdown 渲染。

### 4.2 首轮红灯与修复（TEST FIRST 证据）

首次全量回归暴露 3 处回归，均修复：

1. `tests/test_api_package.py` / `tests/test_v030_stage8_observability.py`：路由总数 276 → 因新增 2 条 admin 路由变为 278，更新期望值并加注释。
2. `tests/test_clock.py::test_no_naive_timestamp_serialization_left`：`billing_reconciliation.py` 用 `updated_at.isoformat()` 违反时区护栏 → 改用 `clock.iso_utc()`；`generated_at` 同步改用 `iso_utc(utc_now())`。

修复后定向验证 37 passed；全量回归三绿。

### 4.3 全量回归（最终）

| 套件 | 结果 |
|---|---|
| 后端全量 | **2608 passed / 1050 skipped / 2 warnings**，0 failures（基线 2583 + Phase1 6 + Phase3 19） |
| 真实 PostgreSQL | **1063 passed / 1 skipped / 1 warning**，0 failures |
| 前端 | 68 files / 499 passed；typecheck/lint/build 通过 |

输出：`/home/yao/v0341_phase3_full2.out`、`/home/yao/v0341_phase3_pg2.out`、`/home/yao/v0341_phase3_web2.out`。

## 5. 门禁核对

| 门禁 | 结论 |
|---|---|
| 支付对账 | A–F 状态完整覆盖；dry-run 默认；入账复用 mark_paid 原子仲裁；C 态不自动退款；查询失败可重试。 |
| 账务一致 | 只读报告覆盖余额/流水/订单/退款/滞留标记五类，带严重级别与 JSON+Markdown 输出。 |
| Mock 绕过 | 对账只扫描 `provider='wechat'` 订单，mock 订单不在对账范围。 |
| 审计与 RBAC | 两个 admin 接口均 `require_super`；入账/执行均写审计。 |

## 6. 风险与后续

- 真实微信查单 API 未在测试中走网络（以注入 `wechat`/`query_fn` 方式覆盖归一化与状态映射）；生产等价需远程/真实商户环境验证（与 v0.34.0 NOT VERIFIED 口径一致）。
- C 态（本地已支付但微信未支付）刻意不自动退款，仅告警——避免误退款造成二次资损；需运维人工闭环。
- V0341-GAP-01、GAP-03 已关闭。剩余：GAP-02（恢复演练）、GAP-05（AI 成本）、GAP-06（metrics）、GAP-07（审计字段）、GAP-08（CI_REPORT）、GAP-09（迁移矩阵）。

## 7. 阶段结论

**Phase 3 完成。** 主动支付对账（A–F 状态机、dry-run、claim/lock、审计、admin RBAC）与只读账务对账（JSON+Markdown、严重级别）均已实现，19 用例通过，全量回归三绿。
