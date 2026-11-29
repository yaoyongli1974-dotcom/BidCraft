# BidCraft v0.34.1 阶段 1：资金安全故障注入与支付回调业务错误报告

> 对应基线报告遗留问题 **V0341-GAP-04（P1，故障注入测试不足）**；附带修复测试暴露的真实生产缺陷（重复微信交易号导致 HTTP 500）。
> 本轮遵循 TEST FIRST：先写失败用例证明缺口，再做最小生产修复。

## 1. 范围

本轮处理资金安全领域的故障注入验证，覆盖：

- **T-BILL-001**：下单成功后 `CreditTransaction` 写入失败 → 全事务回滚。
- **T-BILL-002**：`add_credits` 中途 flush 事件抛异常 → 余额与订单一并回滚。
- **T-BILL-003**：VIP 订单入账过程中（订单已 claim、写 VIP 到期前）异常 → 订单/VIP/流水全回滚。
- **T-BILL-005**：同一微信 transaction_id 用于两个不同订单 → 必须返回 4xx 业务错误，**不得** 500（微信支付会因 5xx 持续重投）。
- **T-REFUND-003**：`refund_charged_job` 退款阶段注入失败 → claim 释放、无部分退款、可重试。
- **T-REFUND-004**：`settle_pending_charge` 退款阶段注入失败 → marker 重置 pending、claim 释放、可重试。

**严格限定改动文件**：`tests/test_v0341_financial_fault_injection.py`（新增）、`bidcraft/api/routes/billing.py`（最小修复）、本文档。v0.34.0 已完成的支付回调强校验、mark_paid 原子化、add_credits/redeem 原子化、退款锁顺序等**未改动**。

## 2. 测试优先（TEST FIRST）证据

先创建全部 6 个用例并运行，结果：

| 用例 | 首次运行 | 说明 |
|---|---|---|
| T-BILL-001 | PASS | 条件 UPDATE + 流水写入在同一事务，异常全回滚 |
| T-BILL-002 | FAIL（测试写法问题） | `pytest.raises` 写在 `with session_scope()` 内部 → 异常被吞、事务提交；修正为移到 `with` 外 |
| T-BILL-003 | PASS | VIP 路径异常回滚完整 |
| T-BILL-005 | **FAIL（真实生产缺陷）** | `sqlite3.IntegrityError: UNIQUE constraint failed: recharge_orders.transaction_id` 冒泡，TestClient 重抛 → HTTP 500 |
| T-REFUND-003 | FAIL（断言问题） | 实际 marker.status 为 `cleared`（job 账本胜出时 `clear_job_marker` 语义），非 `refunded`；修正断言 |
| T-REFUND-004 | PASS | 退款失败重置 marker 至 pending |

**关键发现**：T-BILL-005 的失败不是测试问题，而是生产缺陷——回调路径未捕获 RechargeOrder 交易号唯一索引冲突，异常冒泡成 500。微信支付对 5xx 会持续重投，导致订单永久卡在异常重试循环。

## 3. 实际改动

### 3.1 `bidcraft/api/routes/billing.py`（最小修复）

| 位置 | 改动 |
|---|---|
| import | 新增 `from sqlalchemy.exc import IntegrityError`。 |
| `wechat_notify()` | 将 `with session_scope()` 块包入 `try/except IntegrityError`；调用 `mark_paid` 前增加预检查：按 `transaction_id` 查询是否存在于**其他订单**，命中则 `logger.warning` 并返回 `_notify_fail("交易号已被其他订单使用", 409)`；外层 `except IntegrityError` 兜底并发竞态（此时 session_scope 已回滚），同样返回 409。 |

**设计要点**：

- 预检查提供明确的业务错误（409）并避免无谓的 500；外层异常捕获覆盖并发下两个回调同时写相同交易号的竞态（唯一索引兜底）。
- `session_scope()` 在异常时已回滚，外层直接返回 409 不会留下脏数据。
- 未改动 `mark_paid`、`billing.py`、`wechatpay.py` 等核心账务逻辑，符合「最小修复」。

### 3.2 `tests/test_v0341_financial_fault_injection.py`（新增，411 行）

6 个用例使用 `tests/conftest.py::db`（SQLite）fixture。故障注入手段：

- T-BILL-001：`monkeypatch.setattr(billing, "CreditTransaction", <raiser>)`。
- T-BILL-002：在 `db` Session 上注册 `before_flush` 事件抛异常。
- T-BILL-003：`monkeypatch.setattr(billing, "utcnow", <第二次调用抛异常>)`。
- T-BILL-005：构造两个订单，分别用同一 `transaction_id` 调用 `wechat_notify`（复用 `test_v0340_payment_security` 的签名/加密辅助）。
- T-REFUND-003/004：`monkeypatch.setattr(billing, "refund_chapters", <raiser>)`，复用 `test_v0340_job_accounting` 的 `_user` / `_seed_charged_job` 模式。

断言覆盖：订单状态、User credits、CreditTransaction 行数、VIP 到期时间、RechargeOrder.transaction_id、Job.refund_claimed、PendingCharge.status/refunded_credits，以及异常后重试成功。

## 4. 验证结果

### 4.1 新增用例（本轮最终）

```bash
TMPDIR=/home/yao/tmp-v0341 .venv/bin/python -m pytest -o addopts= -q \
  --basetemp=/home/yao/pytest-tmp-v0341 tests/test_v0341_financial_fault_injection.py
```

**6 passed, 1 warning**（warning 为 Starlette/httpx TestClient 弃用提示）。

### 4.2 关联既有回归

```bash
... pytest tests/test_v0340_billing_atomicity.py tests/test_v0340_payment_security.py \
  tests/test_v0340_job_accounting.py tests/test_billing.py tests/test_fix3_refund.py
```

**75 passed, 1 warning**（63.62s），无失败。

### 4.3 全量回归

| 套件 | 结果 |
|---|---|
| 后端全量 | **2589 passed / 1050 skipped / 2 warnings**（基线 2583 + 6 新用例，无失败） |
| 真实 PostgreSQL | **1063 passed / 1 skipped / 1 warning**，无失败 |
| 前端 | 68 files / 499 tests passed；typecheck / lint / build 通过 |

输出分别位于 `/home/yao/v0341_phase1_full.out`、`/home/yao/v0341_phase1_pg.out`、`/home/yao/v0341_phase1_web.out`。

## 5. 资金安全门禁核对

| 门禁项 | 本轮结论 |
|---|---|
| 无重复扣费 | 既有 `mark_paid` 条件 UPDATE + rowcount 仲裁保持；故障注入 T-BILL-001/003 证实异常时全回滚、无部分入账。 |
| 无重复退款 | T-REFUND-003/004 证实退款失败时 claim 释放/marker 重置，无部分退款且可重试。 |
| 账务一致 | T-BILL-001/002/003 证实 credit balance / transaction / order 三方在异常下同时回滚。 |
| 无 Mock 绕过 | 本轮未改动；v0.34.0 `mock_pay` 渠道隔离测试通过（回归含 `test_v0340_payment_security`）。 |
| 回调错误语义 | T-BILL-005 修复后重复交易号返回 409 业务错误而非 500，避免微信 5xx 重投循环。 |

## 6. 风险与后续

- 新增用例在 SQLite 上运行；PG 全量回归未覆盖故障注入的 PG 变体（PG 既有并发用例已覆盖交易号唯一索引与 job 退款竞态，本轮生产修复为方言无关的 SQLAlchemy `IntegrityError` 捕获，风险低）。
- T-BILL-002 暴露的「异常在 session_scope 内被吞导致提交」是测试写法陷阱，已在用例中规避；生产代码 `session_scope()` 语义未变，**未**为此改生产代码（避免无必要架构变更）。
- V0341-GAP-04 已关闭。V0341-GAP-01（主动对账）、GAP-02（恢复演练）、GAP-03（账务对账工具）仍为 P0，待后续阶段处理。

## 7. 阶段结论

**Phase 1 完成。** 6 个资金安全故障注入用例全部通过，修复 1 个真实生产缺陷（重复微信交易号 500 → 409），全量回归后端/PG/前端三绿。未重写 v0.34.0 既有资金安全实现。
