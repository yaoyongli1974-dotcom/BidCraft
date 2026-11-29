"""微信支付主动对账（TEST FIRST 覆盖 states A–F）。

远端支付结果与本地订单状态的六种组合：

- A: 本地 pending / 微信 SUCCESS → 补单（claim + mark_paid + 审计）
- B: 本地 paid / 微信 SUCCESS → 一致，核对交易号/金额，异常则告警
- C: 本地 paid / 微信未支付或关闭 → 本地多入账，告警（不自动退款，需人工）
- D: 本地 pending / 微信未支付中 → 正常等待，无操作
- E: 本地 pending / 微信查无此单 → 孤儿订单，告警
- F: 查询失败（网络/API/配置） → 待重试，无操作

所有写操作（补单、审计）仅在 ``dry_run=False`` 时发生；``dry_run=True`` 全程只读。
并发安全依赖 ``billing.mark_paid`` 的条件 UPDATE rowcount 仲裁（同一订单不会
被两个实例重复入账），本服务不另造锁机制，避免无必要架构变更。
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select

from .. import billing, wechatpay
from ..audit import record_audit
from ..db import session_scope
from ..models import RechargeOrder

logger = logging.getLogger(__name__)

QueryFn = Callable[[str], dict[str, object]]

#: 微信侧「明确未支付/已关闭」的状态集合（用于状态 C 判定）。
_UNPAID_STATES = frozenset(
    {"NOTPAY", "CLOSED", "REVOKED", "PAYERROR", "FAIL", "REFUND"}
)
#: 微信侧「仍在支付中」的状态集合（用于状态 D 判定）。
_PAYING_STATES = frozenset({"USERPAYING", "ACCEPTPAY"})


@dataclass
class OrderReconciliation:
    state: str
    out_trade_no: str
    local_status: str
    remote_state: str
    action: str
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "out_trade_no": self.out_trade_no,
            "local_status": self.local_status,
            "remote_state": self.remote_state,
            "action": self.action,
            "detail": self.detail,
        }


def _query(out_trade_no: str, query_fn: QueryFn | None) -> dict[str, object]:
    fn = query_fn or wechatpay.query_order
    try:
        result = fn(out_trade_no)
    except wechatpay.PaymentError as exc:
        return {"trade_state": "QUERY_ERROR", "error": str(exc)}
    if not isinstance(result, dict) or not isinstance(result.get("trade_state"), str):
        return {"trade_state": "QUERY_ERROR", "error": "查单返回格式异常"}
    return result


def reconcile_one(
    db,
    order: RechargeOrder,
    *,
    wechat: dict[str, object] | None = None,
    query_fn: QueryFn | None = None,
    dry_run: bool = True,
    actor: dict[str, Any] | None = None,
) -> OrderReconciliation:
    """对单个订单执行对账。``wechat`` 显式传入时跳过远端查询（便于测试）。"""
    remote = wechat if wechat is not None else _query(order.out_trade_no, query_fn)
    remote_state = str(remote.get("trade_state") or "QUERY_ERROR")
    local_status = str(order.status or "")
    out_trade_no = str(order.out_trade_no)

    if remote_state == "QUERY_ERROR":
        return OrderReconciliation(
            "F", out_trade_no, local_status, remote_state, "retry",
            {"error": str(remote.get("error") or "")},
        )

    if local_status == "pending":
        if remote_state == "SUCCESS":
            txn = str(remote.get("transaction_id") or "")
            amount = remote.get("amount")
            if type(amount) is not int or amount != int(order.amount_cents):
                return OrderReconciliation(
                    "A", out_trade_no, local_status, remote_state, "alert",
                    {"reason": "amount_mismatch", "remote_amount": amount,
                     "local_amount": int(order.amount_cents)},
                )
            marked = False
            if not dry_run:
                # mark_paid 内部条件 UPDATE 是唯一裁决：并发下只有一个实例入账。
                marked = billing.mark_paid(
                    db, order, transaction_id=txn, provider="wechat"
                )
                if marked:
                    record_audit(
                        db, None, "billing.payment.reconcile_marked_paid",
                        {
                            "order_id": order.id,
                            "out_trade_no": out_trade_no,
                            "transaction_id": txn,
                            "amount_cents": int(order.amount_cents),
                        },
                        actor=actor,
                    )
            return OrderReconciliation(
                "A", out_trade_no, local_status, remote_state,
                "marked_paid" if marked else ("would_mark_paid" if dry_run else "noop"),
                {"transaction_id": txn, "amount_cents": int(order.amount_cents)},
            )
        if remote_state in _PAYING_STATES:
            return OrderReconciliation(
                "D", out_trade_no, local_status, remote_state, "noop",
            )
        if remote_state == "NOTFOUND":
            return OrderReconciliation(
                "E", out_trade_no, local_status, remote_state, "alert",
                {"reason": "remote_order_not_found"},
            )
        if remote_state in _UNPAID_STATES:
            return OrderReconciliation(
                "D", out_trade_no, local_status, remote_state, "noop",
            )
        return OrderReconciliation(
            "F", out_trade_no, local_status, remote_state, "retry",
            {"reason": "unhandled_remote_state"},
        )

    if local_status == "paid":
        if remote_state == "SUCCESS":
            txn = str(remote.get("transaction_id") or "")
            stored = str(order.transaction_id or "")
            amount = remote.get("amount")
            mismatch = []
            if stored and txn and stored != txn:
                mismatch.append("transaction_id_mismatch")
            if type(amount) is int and amount != int(order.amount_cents):
                mismatch.append("amount_mismatch")
            if mismatch:
                return OrderReconciliation(
                    "B", out_trade_no, local_status, remote_state, "alert",
                    {"reason": ",".join(mismatch), "remote_transaction_id": txn,
                     "local_transaction_id": stored},
                )
            return OrderReconciliation(
                "B", out_trade_no, local_status, remote_state, "noop",
            )
        return OrderReconciliation(
            "C", out_trade_no, local_status, remote_state, "alert",
            {"reason": "local_paid_remote_unpaid",
             "remote_transaction_id": str(remote.get("transaction_id") or "")},
        )

    # 本地 closed/expired 等终态：微信 SUCCESS 说明远端已收款而本地已关单，属异常。
    if remote_state == "SUCCESS":
        return OrderReconciliation(
            "C", out_trade_no, local_status, remote_state, "alert",
            {"reason": "local_closed_remote_paid"},
        )
    return OrderReconciliation(
        "D", out_trade_no, local_status, remote_state, "noop",
    )


def reconcile_all(
    db=None,
    *,
    dry_run: bool = True,
    query_fn: QueryFn | None = None,
    older_than_seconds: int | None = None,
    limit: int = 200,
    actor: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """批量对账待支付/已支付订单。返回按状态计数的报告字典。"""
    if db is None:
        with session_scope() as own_db:
            return reconcile_all(
                own_db, dry_run=dry_run, query_fn=query_fn,
                older_than_seconds=older_than_seconds, limit=limit, actor=actor,
            )
    capped = max(1, min(1000, int(limit)))
    orders = list(
        db.scalars(
            select(RechargeOrder)
            .where(RechargeOrder.provider == "wechat")
            .where(RechargeOrder.status.in_(["pending", "paid"]))
            .order_by(RechargeOrder.created_at.asc())
            .limit(capped)
        )
    )
    results: list[OrderReconciliation] = []
    for order in orders:
        result = reconcile_one(db, order, query_fn=query_fn, dry_run=dry_run, actor=actor)
        results.append(result)
        if result.action == "alert":
            logger.warning(
                "支付对账异常 %s: %s -> %s (%s)", result.state, result.out_trade_no,
                result.remote_state, result.detail.get("reason", ""),
            )
        elif result.state == "F":
            logger.warning(
                "支付对账待重试 %s: %s", result.out_trade_no,
                result.detail.get("error", ""),
            )
    counts = Counter(r.state for r in results)
    return {
        "dry_run": bool(dry_run),
        "scanned": len(results),
        "counts": {state: counts.get(state, 0) for state in "ABCDEF"},
        "results": [r.as_dict() for r in results],
    }
