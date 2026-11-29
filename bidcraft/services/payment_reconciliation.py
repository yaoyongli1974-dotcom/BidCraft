"""微信支付主动对账（A–F 状态机 + v0.34.2 单笔异常隔离 / 交易号冲突治理）。

远端支付结果与本地订单状态的六种组合（保持 v0.34.1 语义）：

- A: 本地 pending / 微信 SUCCESS → 补单（mark_paid + 审计）
- B: 本地 paid / 微信 SUCCESS → 一致，核对交易号/金额，异常则告警
- C: 本地 paid / 微信未支付或关闭 → 本地多入账，告警（不自动退款，需人工）
- D: 本地 pending / 微信未支付中 → 正常等待，无操作
- E: 本地 pending / 微信查无此单 → 孤儿订单，告警
- F: 查询失败（网络/API/配置） → 待重试，无操作

v0.34.2 Phase 3/5 增强（不改变 A–F 与现有 API）：

- 交易号归属预检：远端 SUCCESS 的交易号若已绑定其他订单 → TRANSACTION_ID_CONFLICT，
  绝不强行入账；数据库部分唯一索引仍是最终防线。
- IntegrityError 处理：回滚到当前事务边界、安全重读订单、区分幂等成功/交易号冲突/
  其他数据库错误；未知错误绝不视为支付成功。
- 单笔异常隔离：reconcile_all 对每笔订单使用独立 SAVEPOINT 与异常捕获，
  单笔失败不影响已成功订单，也不会中断批次。
- 扫描策略：older_than_seconds 真正生效；有界内存 last-scan/backoff 游标保证
  公平扫描、失败退避且无新订单饿死；无需新增 Migration。
- 结构化统计与审计日志（batch_id / order_id / result / reason_code / duration_ms）。

所有写操作（补单、审计）仅在 ``dry_run=False`` 时发生；``dry_run=True`` 全程只读。
资金入账始终复用 ``billing.mark_paid`` 的条件 UPDATE + 事务，本服务不另造入账路径。
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import Counter, OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .. import billing, wechatpay
from ..audit import record_audit
from ..clock import iso_utc, utc_now
from ..db import session_scope
from ..models import RechargeOrder

logger = logging.getLogger(__name__)

QueryFn = Callable[[str], dict[str, object]]

_UNPAID_STATES = frozenset(
    {"NOTPAY", "CLOSED", "REVOKED", "PAYERROR", "FAIL", "REFUND"}
)
_PAYING_STATES = frozenset({"USERPAYING", "ACCEPTPAY"})

# 有界调度游标：进程内记录上次扫描时间与连续失败次数，避免旧/异常订单长期
# 霸占批次。上限防止长期运行内存增长；超出后淘汰最早条目。
_MAX_SCHEDULE_ENTRIES = 10_000
_SCHEDULE_LOCK = threading.Lock()
_SCHEDULE_STATE: OrderedDict[str, tuple[float, int]] = OrderedDict()


def reset_schedule_state() -> None:
    """清空调度游标（仅测试/进程重启时使用）。"""

    with _SCHEDULE_LOCK:
        _SCHEDULE_STATE.clear()


def _schedule_info(order_id: str) -> tuple[float | None, int]:
    with _SCHEDULE_LOCK:
        entry = _SCHEDULE_STATE.get(order_id)
        if entry is None:
            return None, 0
        _SCHEDULE_STATE.move_to_end(order_id)
        return entry


def _remember_scan(order_id: str, *, retryable: bool, timestamp: float) -> None:
    with _SCHEDULE_LOCK:
        previous_failures = _SCHEDULE_STATE.get(order_id, (timestamp, 0))[1]
        failures = min(previous_failures + 1, 16) if retryable else 0
        _SCHEDULE_STATE[order_id] = (timestamp, failures)
        _SCHEDULE_STATE.move_to_end(order_id)
        while len(_SCHEDULE_STATE) > _MAX_SCHEDULE_ENTRIES:
            _SCHEDULE_STATE.popitem(last=False)


@dataclass
class OrderReconciliation:
    state: str
    out_trade_no: str
    local_status: str
    remote_state: str
    action: str
    detail: dict[str, Any] = field(default_factory=dict)
    # v0.34.2 新增可选字段（兼容既有 API/UI，只增不改）。
    result: str = ""
    reason_code: str = ""
    reconciled: bool = False
    error_class: str | None = None
    retryable: bool = False
    order_id: str = ""

    def __post_init__(self) -> None:
        if not self.result:
            self.result = self._derive_result()
        if not self.reason_code:
            self.reason_code = str(
                self.detail.get("reason") or self.detail.get("error_class") or self.result
            )
        if self.error_class is None and self.result in {
            "PROVIDER_ERROR", "UNKNOWN_ERROR", "DATABASE_ERROR", "VALIDATION_ERROR"
        }:
            self.error_class = str(self.detail.get("error_class") or self.result)
        if not self.retryable:
            self.retryable = self.action == "retry" or bool(self.detail.get("retryable"))

    def _derive_result(self) -> str:
        reason = str(self.detail.get("reason") or "")
        if self.state == "A":
            if reason == "transaction_id_conflict":
                return "TRANSACTION_ID_CONFLICT"
            if reason in {"amount_mismatch", "missing_transaction_id"}:
                return "VALIDATION_ERROR"
            return "SUCCESS"
        if self.state == "B":
            return "VALIDATION_ERROR" if self.action == "alert" else "ALREADY_RECONCILED"
        if self.state == "C":
            return "NOT_PAYABLE"
        if self.state == "D":
            if self.remote_state in _PAYING_STATES:
                return "PAYMENT_PENDING"
            return "NOT_PAYABLE"
        if self.state == "E":
            return "PAYMENT_NOT_FOUND"
        if self.detail.get("error_class") == "VALIDATION_ERROR":
            return "VALIDATION_ERROR"
        if self.detail.get("error"):
            return "PROVIDER_ERROR"
        return "UNKNOWN_ERROR"

    def as_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "out_trade_no": self.out_trade_no,
            "local_status": self.local_status,
            "remote_state": self.remote_state,
            "action": self.action,
            "detail": self.detail,
            "result": self.result,
            "reason_code": self.reason_code,
            "reconciled": bool(self.reconciled),
            "error_class": self.error_class,
            "retryable": bool(self.retryable),
            "order_id": self.order_id,
        }


def _query(out_trade_no: str, query_fn: QueryFn | None) -> dict[str, object]:
    """Provider 查询：隔离所有异常，绝不把未知返回视为支付成功。"""

    fn = query_fn or wechatpay.query_order
    try:
        result = fn(out_trade_no)
    except wechatpay.PaymentError as exc:
        return {
            "trade_state": "QUERY_ERROR",
            "error": str(exc),
            "error_class": "PROVIDER_ERROR",
        }
    except Exception as exc:  # noqa: BLE001 - provider 故障必须单笔隔离
        return {
            "trade_state": "QUERY_ERROR",
            "error": f"{type(exc).__name__}: {exc}",
            "error_class": type(exc).__name__,
        }
    if not isinstance(result, dict) or not isinstance(result.get("trade_state"), str):
        return {
            "trade_state": "QUERY_ERROR",
            "error": "查单返回格式异常",
            "error_class": "VALIDATION_ERROR",
        }
    return result


def _transaction_owner(db, transaction_id: str, *, exclude_order_id: str) -> str | None:
    """返回已绑定该交易号的其他订单 id；数据库唯一索引仍是最终防线。"""

    if not transaction_id:
        return None
    return db.scalar(
        select(RechargeOrder.id)
        .where(RechargeOrder.transaction_id == transaction_id)
        .where(RechargeOrder.id != exclude_order_id)
        .limit(1)
    )


def _finish_db_error(db, order, exc: IntegrityError, *, txn: str, order_id: str,
                     fresh) -> OrderReconciliation:
    """IntegrityError 后安全重读，区分幂等成功/交易号冲突/其他数据库错误。"""

    owner = None
    try:
        owner = _transaction_owner(db, txn, exclude_order_id=order_id)
    except Exception:  # noqa: BLE001
        owner = None
    if owner:
        return OrderReconciliation(
            "F", str(order.out_trade_no), "pending", "SUCCESS", "isolated",
            {"reason": "transaction_id_conflict", "conflict_order_id": str(owner),
             "error_class": "IntegrityError"},
            result="TRANSACTION_ID_CONFLICT", reason_code="TRANSACTION_ID_CONFLICT",
            error_class="IntegrityError", retryable=False, order_id=order_id,
        )
    if fresh is not None and str(fresh.status) == "paid" and (
        not str(fresh.transaction_id or "") or str(fresh.transaction_id) == txn
    ):
        return OrderReconciliation(
            "B", str(order.out_trade_no), "paid", "SUCCESS", "already_reconciled",
            {"reason": "idempotent_paid_after_conflict", "error_class": "IntegrityError"},
            result="ALREADY_RECONCILED", reason_code="IDEMPOTENT_SUCCESS",
            error_class="IntegrityError", reconciled=False, order_id=order_id,
        )
    return OrderReconciliation(
        "F", str(order.out_trade_no), "pending", "SUCCESS", "isolated",
        {"reason": "database_error", "error_class": "IntegrityError",
         "error_summary": type(exc).__name__},
        result="DATABASE_ERROR", reason_code="DATABASE_ERROR",
        error_class="IntegrityError", retryable=True, order_id=order_id,
    )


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

    order_id = str(order.id)
    remote = wechat if wechat is not None else _query(order.out_trade_no, query_fn)
    if not isinstance(remote, dict) or not isinstance(remote.get("trade_state"), str):
        return OrderReconciliation(
            "F", str(order.out_trade_no), str(order.status or ""), "INVALID", "retry",
            {"error": "查单返回格式异常", "error_class": "VALIDATION_ERROR"},
            reason_code="INVALID_PROVIDER_RESPONSE", error_class="VALIDATION_ERROR",
            retryable=False, order_id=str(order.id),
        )
    remote_state = str(remote.get("trade_state") or "QUERY_ERROR")
    local_status = str(order.status or "")
    out_trade_no = str(order.out_trade_no)

    def make(*args, **kwargs) -> OrderReconciliation:
        result = OrderReconciliation(*args, **kwargs)
        result.order_id = order_id
        return result

    if remote_state == "QUERY_ERROR":
        detail = {"error": str(remote.get("error") or "")}
        if remote.get("error_class"):
            detail["error_class"] = str(remote["error_class"])
        return make("F", out_trade_no, local_status, remote_state, "retry", detail)

    if local_status == "pending":
        if remote_state == "SUCCESS":
            txn = str(remote.get("transaction_id") or "")
            amount = remote.get("amount")
            if type(amount) is not int or amount != int(order.amount_cents):
                return make(
                    "A", out_trade_no, local_status, remote_state, "alert",
                    {"reason": "amount_mismatch", "remote_amount": amount,
                     "local_amount": int(order.amount_cents)},
                )
            if not txn:
                # 无交易号的成功回调绝不入账（避免空串覆盖/绕过唯一约束）。
                return make(
                    "A", out_trade_no, local_status, remote_state, "alert",
                    {"reason": "missing_transaction_id"},
                )
            owner = _transaction_owner(db, txn, exclude_order_id=order_id)
            if owner:
                return make(
                    "A", out_trade_no, local_status, remote_state, "isolated",
                    {"reason": "transaction_id_conflict", "conflict_order_id": str(owner),
                     "transaction_id": txn},
                    result="TRANSACTION_ID_CONFLICT", retryable=False,
                )
            marked = False
            if not dry_run:
                try:
                    # mark_paid 内部条件 UPDATE 是唯一裁决：并发下只有一个实例入账。
                    marked = billing.mark_paid(db, order, transaction_id=txn, provider="wechat")
                except IntegrityError as exc:
                    # 嵌套事务（批次）中交由 reconcile_all 的 SAVEPOINT 回滚；
                    # 独立调用则回滚当前事务并安全重读订单。
                    if db.in_nested_transaction():
                        raise
                    db.rollback()
                    fresh = db.get(RechargeOrder, order_id)
                    return _finish_db_error(
                        db, order, exc, txn=txn, order_id=order_id, fresh=fresh
                    )
                if marked:
                    record_audit(
                        db, None, "billing.payment.reconcile_marked_paid",
                        {
                            "order_id": order_id,
                            "out_trade_no": out_trade_no,
                            "transaction_id": txn,
                            "amount_cents": int(order.amount_cents),
                        },
                        actor=actor,
                    )
            return make(
                "A", out_trade_no, local_status, remote_state,
                "marked_paid" if marked else ("would_mark_paid" if dry_run else "noop"),
                {"transaction_id": txn, "amount_cents": int(order.amount_cents)},
                reconciled=bool(marked),
            )
        if remote_state in _PAYING_STATES:
            return make("D", out_trade_no, local_status, remote_state, "noop")
        if remote_state == "NOTFOUND":
            return make("E", out_trade_no, local_status, remote_state, "alert",
                        {"reason": "remote_order_not_found"})
        if remote_state in _UNPAID_STATES:
            return make("D", out_trade_no, local_status, remote_state, "noop")
        return make("F", out_trade_no, local_status, remote_state, "retry",
                    {"reason": "unhandled_remote_state"})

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
                return make(
                    "B", out_trade_no, local_status, remote_state, "alert",
                    {"reason": ",".join(mismatch), "remote_transaction_id": txn,
                     "local_transaction_id": stored},
                )
            return make("B", out_trade_no, local_status, remote_state, "noop")
        return make(
            "C", out_trade_no, local_status, remote_state, "alert",
            {"reason": "local_paid_remote_unpaid",
             "remote_transaction_id": str(remote.get("transaction_id") or "")},
        )

    if remote_state == "SUCCESS":
        return make("C", out_trade_no, local_status, remote_state, "alert",
                    {"reason": "local_closed_remote_paid"})
    return make("D", out_trade_no, local_status, remote_state, "noop")


def _isolated_error_result(order: RechargeOrder, exc: BaseException,
                           *, batch_id: str) -> OrderReconciliation:
    """单笔异常分类：绝不把异常当成功，也不向普通用户泄漏原始错误。"""

    error_class = type(exc).__name__
    if isinstance(exc, IntegrityError):
        result, reason, retryable = "TRANSACTION_ID_CONFLICT", "database_conflict", False
    elif isinstance(exc, (wechatpay.PaymentError, TimeoutError)) or "Timeout" in error_class:
        result, reason, retryable = "PROVIDER_ERROR", "provider_error", True
    elif isinstance(exc, (ValueError, TypeError, KeyError)):
        result, reason, retryable = "VALIDATION_ERROR", "invalid_data", False
    else:
        result, reason, retryable = "UNKNOWN_ERROR", "unexpected_error", True
    summary = str(exc).splitlines()[0][:200] if str(exc) else error_class
    return OrderReconciliation(
        "F", str(order.out_trade_no), str(order.status or ""), "ISOLATED", "isolated",
        {"reason": reason, "error_class": error_class, "error_summary": summary,
         "batch_id": batch_id, "retryable": retryable},
        result=result, reason_code=result, error_class=error_class, retryable=retryable,
        order_id=str(order.id),
    )


def _log_item(result: OrderReconciliation, *, batch_id: str, duration_ms: float) -> None:
    logger.info(
        "payment.reconcile item batch_id=%s order_id=%s result=%s reason_code=%s "
        "error_class=%s retryable=%s duration_ms=%.1f",
        batch_id, result.order_id, result.result, result.reason_code,
        result.error_class, result.retryable, duration_ms,
        extra={
            "timestamp": iso_utc(utc_now()),
            "event": "payment.reconcile.item",
            "component": "payment_reconciliation",
            "operation": "reconcile_one",
            "result": result.result,
            "reason_code": result.reason_code,
            "request_id": None,
            "order_id": result.order_id,
            "batch_id": batch_id,
            "duration_ms": round(duration_ms, 3),
        },
    )


def _candidate_orders(db, *, older_than_seconds: int | None, limit: int) -> list[RechargeOrder]:
    """公平扫描候选集：older_than_seconds 真实生效（按 created_at UTC 截断）。"""

    query = (
        select(RechargeOrder)
        .where(RechargeOrder.provider == "wechat")
        .where(RechargeOrder.status.in_(["pending", "paid"]))
    )
    if older_than_seconds is not None:
        cutoff = utc_now() - timedelta(seconds=max(0, int(older_than_seconds)))
        query = query.where(RechargeOrder.created_at <= cutoff)
    # 有界池：在 SQL 层限制最大候选数，进程内按优先级/公平性排序后再截断。
    pool_size = min(5000, max(limit * 5, limit))
    pool = list(db.scalars(query.order_by(RechargeOrder.created_at.asc()).limit(pool_size)))

    now = time.monotonic()
    ranked: list[tuple[int, float, Any, RechargeOrder]] = []
    for order in pool:
        last, failures = _schedule_info(str(order.id))
        priority = 0 if order.status == "pending" else 3
        if failures > 0:
            backoff = min(300.0, 30.0 * (2 ** min(failures - 1, 4)))
            if last is not None and now - last < backoff:
                continue  # 退避期内不重复查询 provider
            priority += 1  # 到期重试优先于普通 pending
        elif last is not None and now - last < 60.0:
            priority += 2  # 刚扫过的订单让位给其他订单，防饥饿
        ranked.append((priority, last or 0.0, str(order.created_at or ""), order))
    ranked.sort(key=lambda row: (row[0], row[1], row[2], str(row[3].id)))
    return [row[3] for row in ranked[:limit]]


def reconcile_all(
    db=None,
    *,
    dry_run: bool = True,
    query_fn: QueryFn | None = None,
    older_than_seconds: int | None = None,
    limit: int = 200,
    actor: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """批量对账：单笔异常隔离 + 结构化统计；保留 v0.34.1 返回字段。"""

    if db is None:
        with session_scope() as own_db:
            return reconcile_all(
                own_db, dry_run=dry_run, query_fn=query_fn,
                older_than_seconds=older_than_seconds, limit=limit, actor=actor,
            )

    batch_id = uuid.uuid4().hex[:12]
    started_at = utc_now()
    started = time.monotonic()
    capped = max(1, min(1000, int(limit)))
    orders = _candidate_orders(
        db, older_than_seconds=older_than_seconds, limit=capped
    )

    results: list[OrderReconciliation] = []
    for order in orders:
        item_started = time.monotonic()
        remote: dict[str, object] | None = None
        try:
            # Provider 查询在事务外执行，避免持有数据库锁等待外部网络。
            remote = _query(order.out_trade_no, query_fn)
            nested = db.begin_nested()  # 每笔独立 SAVEPOINT：失败只回滚本笔
            try:
                result = reconcile_one(
                    db, order, wechat=remote, query_fn=query_fn,
                    dry_run=dry_run, actor=actor,
                )
                nested.commit()
            except Exception:
                nested.rollback()
                raise
        except Exception as exc:  # noqa: BLE001 - 单笔异常必须隔离
            result = _isolated_error_result(order, exc, batch_id=batch_id)
            logger.warning(
                "payment.reconcile isolated batch_id=%s order_id=%s error_class=%s",
                batch_id, result.order_id, result.error_class,
            )
        _remember_scan(
            str(order.id), retryable=result.retryable, timestamp=time.monotonic()
        )
        _log_item(result, batch_id=batch_id, duration_ms=(time.monotonic() - item_started) * 1000)
        results.append(result)

    finished_at = utc_now()
    counts = Counter(r.state for r in results)
    result_counts = Counter(r.result for r in results)
    report = {
        "dry_run": bool(dry_run),
        "scanned": len(results),
        "counts": {state: counts.get(state, 0) for state in "ABCDEF"},
        "results": [r.as_dict() for r in results],
        # v0.34.2 新增可选统计字段（兼容旧 API/UI）。
        "batch_id": batch_id,
        "total": len(orders),
        "processed": len(results),
        "reconciled": result_counts["SUCCESS"],
        "already_reconciled": result_counts["ALREADY_RECONCILED"],
        "not_paid": result_counts["NOT_PAYABLE"] + result_counts["PAYMENT_NOT_FOUND"],
        "pending": result_counts["PAYMENT_PENDING"],
        "failed": result_counts["PROVIDER_ERROR"] + result_counts["UNKNOWN_ERROR"]
        + result_counts["DATABASE_ERROR"] + result_counts["VALIDATION_ERROR"],
        "conflict": result_counts["TRANSACTION_ID_CONFLICT"],
        "retryable": sum(1 for r in results if r.retryable),
        "started_at": iso_utc(started_at),
        "finished_at": iso_utc(finished_at),
        "duration_ms": round((time.monotonic() - started) * 1000, 3),
    }
    logger.info(
        "payment.reconcile batch batch_id=%s processed=%s reconciled=%s conflict=%s "
        "retryable=%s duration_ms=%.1f",
        batch_id, report["processed"], report["reconciled"], report["conflict"],
        report["retryable"], report["duration_ms"],
        extra={
            "timestamp": iso_utc(finished_at),
            "event": "payment.reconcile.batch",
            "component": "payment_reconciliation",
            "operation": "reconcile_all",
            "result": "SUCCESS",
            "reason_code": "batch_complete",
            "request_id": None,
            "order_id": None,
            "batch_id": batch_id,
            "duration_ms": report["duration_ms"],
        },
    )
    return report
