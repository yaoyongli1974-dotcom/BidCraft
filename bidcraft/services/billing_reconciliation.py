"""只读账务对账：输出 JSON + Markdown 报告，带严重级别。

检查范围：User credits 与 CreditTransaction 之和、RechargeOrder 与充值流水、
Job 扣费/退款、PendingCharge 滞留标记、非空交易号重复。本模块**只读**，
不修改任何账本数据；发现异常只产出 finding，由运维决定处置。
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select

from ..clock import iso_utc, utc_now
from ..config import settings
from ..db import session_scope
from ..models import CreditTransaction, PendingCharge, RechargeOrder, User

SEVERITIES = ("INFO", "WARN", "ERROR", "CRITICAL")


@dataclass
class Finding:
    severity: str
    code: str
    message: str
    detail: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _finding(severity: str, code: str, message: str, **detail: Any) -> Finding:
    if severity not in SEVERITIES:
        raise ValueError(f"未知严重级别：{severity}")
    return Finding(severity, code, message, detail)


def reconcile_billing(db=None, *, stale_after_seconds: int | None = None) -> dict[str, Any]:
    """执行只读账务对账，返回可序列化的报告字典。"""
    if db is None:
        with session_scope() as own_db:
            return reconcile_billing(own_db, stale_after_seconds=stale_after_seconds)

    findings: list[Finding] = []
    ttl = (
        int(settings.pending_charge_ttl_seconds)
        if stale_after_seconds is None
        else int(stale_after_seconds)
    )
    if ttl < 0:
        raise ValueError("TTL 不能为负数")
    cutoff = utc_now() - timedelta(seconds=ttl)

    # 1) User credits 与流水之和
    ledger_sums = dict(
        db.execute(
            select(CreditTransaction.user_id, func.coalesce(func.sum(CreditTransaction.amount), 0))
            .group_by(CreditTransaction.user_id)
        ).all()
    )
    users = list(db.scalars(select(User)).all())
    balance_mismatches = 0
    for user in users:
        expected = int(ledger_sums.get(user.id, 0) or 0)
        actual = int(user.credits or 0)
        if actual != expected:
            balance_mismatches += 1
            findings.append(
                _finding(
                    "ERROR", "BALANCE_MISMATCH",
                    f"用户 {user.username} 余额与流水不一致",
                    user_id=user.id, username=user.username,
                    ledger_sum=expected, credits=actual, diff=actual - expected,
                )
            )

    # 2) 已支付订单与充值流水
    orders = list(db.scalars(select(RechargeOrder)).all())
    txn_by_order: dict[str, list[CreditTransaction]] = defaultdict(list)
    for txn in db.scalars(
        select(CreditTransaction).where(CreditTransaction.ref_type == "order")
    ).all():
        txn_by_order[str(txn.ref_id)].append(txn)

    paid_without_credit = 0
    paid_amount_mismatch = 0
    seen_transaction_ids: dict[str, list[str]] = defaultdict(list)
    for order in orders:
        transaction_id = str(order.transaction_id or "")
        if transaction_id:
            seen_transaction_ids[transaction_id].append(order.id)
        if order.status != "paid":
            continue
        credits_txns = [
            t for t in txn_by_order.get(order.id, []) if t.kind == "recharge"
        ]
        if not credits_txns:
            paid_without_credit += 1
            findings.append(
                _finding(
                    "ERROR", "PAID_ORDER_NO_CREDIT",
                    f"已支付订单 {order.out_trade_no} 缺少充值流水",
                    order_id=order.id, out_trade_no=order.out_trade_no,
                    credits=order.credits,
                )
            )
        elif sum(int(t.amount or 0) for t in credits_txns) != int(order.credits):
            paid_amount_mismatch += 1
            findings.append(
                _finding(
                    "ERROR", "PAID_ORDER_AMOUNT_MISMATCH",
                    f"已支付订单 {order.out_trade_no} 充值流水金额不符",
                    order_id=order.id, out_trade_no=order.out_trade_no,
                    expected=order.credits,
                    ledger=sum(int(t.amount or 0) for t in credits_txns),
                )
            )

    for transaction_id, order_ids in seen_transaction_ids.items():
        if len(order_ids) > 1:
            findings.append(
                _finding(
                    "CRITICAL", "DUPLICATE_TRANSACTION_ID",
                    "多个订单复用同一微信交易号",
                    transaction_id=transaction_id, order_ids=order_ids,
                )
            )

    # 3) Job 扣费/退款：ref_type=project 下 refund 不得超过 consume
    by_project: dict[str, dict[str, int]] = defaultdict(lambda: {"charge": 0, "refund": 0})
    for txn in db.scalars(
        select(CreditTransaction).where(CreditTransaction.ref_type == "project")
    ).all():
        key = str(txn.ref_id or "")
        amount = abs(int(txn.amount or 0))
        if txn.kind == "refund":
            by_project[key]["refund"] += amount
        elif txn.kind == "consume":
            by_project[key]["charge"] += amount
    over_refunds = 0
    for project_id, totals in by_project.items():
        if totals["refund"] > totals["charge"]:
            over_refunds += 1
            findings.append(
                _finding(
                    "CRITICAL", "REFUND_EXCEEDS_CHARGE",
                    f"项目 {project_id} 退款超过扣费",
                    project_id=project_id, charge=totals["charge"],
                    refund=totals["refund"],
                )
            )

    # 4) PendingCharge 滞留标记
    stale_markers = list(
        db.scalars(
            select(PendingCharge)
            .where(PendingCharge.status == "pending")
            .where(PendingCharge.updated_at < cutoff)
        ).all()
    )
    for marker in stale_markers:
        findings.append(
            _finding(
                "WARN", "STALE_PENDING_CHARGE",
                "扣费标记滞留超过 TTL，待 reconcile-charges 处理",
                marker_id=marker.id, user_id=marker.user_id,
                chapters=marker.chapters, updated_at=iso_utc(marker.updated_at),
            )
        )

    severity_counts = {name: 0 for name in SEVERITIES}
    for finding in findings:
        severity_counts[finding.severity] += 1
    return {
        "generated_at": iso_utc(utc_now()),
        "dry_run": True,
        "summary": {
            "users": len(users),
            "orders": len(orders),
            "balance_mismatches": balance_mismatches,
            "paid_without_credit": paid_without_credit,
            "paid_amount_mismatch": paid_amount_mismatch,
            "over_refunds": over_refunds,
            "stale_pending_charges": len(stale_markers),
            "severity_counts": severity_counts,
        },
        "findings": [f.as_dict() for f in findings],
    }


def render_markdown(report: dict[str, Any]) -> str:
    """把报告字典渲染成 Markdown，供 CLI 落盘或 CI 产物使用。"""
    summary = report["summary"]
    counts = summary["severity_counts"]
    lines = [
        "# 账务对账报告",
        "",
        f"- 生成时间：{report['generated_at']}",
        f"- 用户数：{summary['users']}，订单数：{summary['orders']}",
        (
            "- 严重级别："
            f"CRITICAL {counts['CRITICAL']} / ERROR {counts['ERROR']} / "
            f"WARN {counts['WARN']} / INFO {counts['INFO']}"
        ),
        "",
        "| 级别 | 代码 | 说明 | 详情 |",
        "|---|---|---|---|",
    ]
    findings = report["findings"]
    if not findings:
        lines.append("| INFO | NONE | 未发现异常 | — |")
    for item in findings:
        detail = ", ".join(f"{k}={v}" for k, v in item["detail"].items())
        lines.append(
            f"| {item['severity']} | {item['code']} | {item['message']} | {detail} |"
        )
    return "\n".join(lines) + "\n"
