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
import os
import threading
import time
import uuid
from collections import Counter, OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.exc import IntegrityError, OperationalError, PendingRollbackError, SQLAlchemyError

from .. import billing, observability, wechatpay
from ..audit import record_audit
from ..billing import BillingError
from ..clock import iso_utc, utc_now
from ..db import session_scope
from ..models import (
    Base,
    CreditTransaction,
    RechargeOrder,
    ReconciliationCursor,
    ReconciliationScheduleState,
)

logger = logging.getLogger(__name__)

QueryFn = Callable[[str], dict[str, object]]

_UNPAID_STATES = frozenset(
    {"NOTPAY", "CLOSED", "REVOKED", "PAYERROR", "FAIL", "REFUND"}
)
_PAYING_STATES = frozenset({"USERPAYING", "ACCEPTPAY"})

# v0.34.3：扫描游标持久化模型于 v0.34.4 统一迁移到 bidcraft.models（保持本模块别名兼容）。
# 真实权威调度状态在 reconciliation_schedule_state；下面的进程内结构只作为短期读缓存，
# 且永不覆盖数据库状态。

# 有界调度缓存（兼容 shim）：测试与进程重启时清空；数据库为唯一权威来源。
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
    """兼容缓存写入；数据库是权威来源，本缓存永不参与调度判定。"""

    with _SCHEDULE_LOCK:
        previous_failures = _SCHEDULE_STATE.get(order_id, (timestamp, 0))[1]
        failures = min(previous_failures + 1, 16) if retryable else 0
        _SCHEDULE_STATE[order_id] = (timestamp, failures)
        _SCHEDULE_STATE.move_to_end(order_id)
        while len(_SCHEDULE_STATE) > _MAX_SCHEDULE_ENTRIES:
            _SCHEDULE_STATE.popitem(last=False)


from .reliability import (  # noqa: E402 - 放在 compat shim 之后避免循环依赖
    ScanLease,
    acquire_scan_lease,
    get_backoff_policy,
    load_schedule_states,
    record_schedule_failure,
    record_schedule_success,
    refresh_scan_lease,
    release_scan_lease,
    verify_scan_lease,
)


def _persist_schedule_result(db, *, scope: str, order: Any, result: Any,
                             exc: BaseException | None) -> bool:
    """把调度结果写入数据库（独立于账务 SAVEPOINT），返回是否写回成功。"""

    _remember_scan(str(order.id), retryable=bool(result.retryable), timestamp=time.monotonic())
    nested = None
    try:
        nested = db.begin_nested()  # 调度写回失败绝不回滚已完成的账务操作
        if result.retryable:
            ok = record_schedule_failure(
                db, scope=scope, order_id=str(order.id),
                exc=exc or SQLAlchemyError(result.reason_code or "retryable"), result=result,
                reason_code=str(result.reason_code or ""),
            )
        else:
            ok = record_schedule_success(db, scope=scope, order_id=str(order.id))
        nested.commit()
    except SQLAlchemyError:
        ok = False
        try:
            if nested is not None:
                nested.rollback()
        except SQLAlchemyError:  # noqa: BLE001 - 事务已失效
            pass
    if not ok:
        # 数据库异常不得产生「调度成功」的假象，也不得吞掉账务结果。
        result.retryable = True
        result.detail["schedule_write_failed"] = True
        observability.increment("bidcraft_reconciliation_schedule_write_failure_total")
    return ok


_DEFAULT_WORKER_ID = f"worker-{os.getpid()}-{uuid.uuid4().hex[:8]}"
_LEASE_TTL_SECONDS = max(0.01, float(os.environ.get("BIDCRAFT_RECONCILE_LEASE_TTL", "60")))
# 心跳：每处理 N 笔（或超过 TTL/3 时间）刷新租约；刷新失败立即停止扫描。
_LEASE_REFRESH_EVERY = max(1, int(os.environ.get("BIDCRAFT_RECONCILE_LEASE_REFRESH_EVERY", "16")))


def _worker_id() -> str:
    """Worker 唯一标识；可由部署环境注入，保证多 Worker 不重复。"""

    return os.environ.get("BIDCRAFT_WORKER_ID") or _DEFAULT_WORKER_ID


def _db_error_report(*, dry_run: bool, error_class: str) -> dict[str, Any]:
    """数据库/租约获取失败：明确失败，绝不虚报调度成功。"""

    failed_at = utc_now()
    return {
        "dry_run": bool(dry_run), "scanned": 0, "processed": 0,
        "counts": {state: 0 for state in "ABCDEF"}, "results": [],
        "batch_id": "", "total": 0, "reconciled": 0,
        "already_reconciled": 0, "would_reconcile": 0, "not_paid": 0,
        "pending": 0, "failed": 1, "conflict": 0, "retryable": 1,
        "outcome_counts": {"DATABASE_ERROR": 1},
        "started_at": iso_utc(failed_at), "finished_at": iso_utc(failed_at),
        "duration_ms": 0.0, "commit_verified": False,
        "commit_error_class": error_class,
    }


def _busy_report(*, dry_run: bool = True) -> dict[str, Any]:
    """租约被占用时返回明确 SKIP，不产生任何扫描或账务副作用。"""

    now = utc_now()
    return {
        "dry_run": bool(dry_run), "scanned": 0, "processed": 0,
        "counts": {state: 0 for state in "ABCDEF"}, "results": [],
        "batch_id": uuid.uuid4().hex[:12], "total": 0, "reconciled": 0,
        "already_reconciled": 0, "would_reconcile": 0, "not_paid": 0,
        "pending": 0, "failed": 0, "conflict": 0, "retryable": 0,
        "outcome_counts": {}, "lease_busy": True,
        "commit_verified": True, "started_at": iso_utc(now),
        "finished_at": iso_utc(now), "duration_ms": 0.0,
    }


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
    # v0.34.3 资金结果语义：三布尔互斥，reconciled 保留为旧字段别名。
    reconciled_now: bool = False
    already_reconciled: bool = False
    would_reconcile: bool = False
    commit_verified: bool = False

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
        self._normalize_outcome()

    def _normalize_outcome(self) -> None:
        """三布尔互斥；旧 reconciled 字段保持与 reconciled_now 一致。"""

        flags = (self.reconciled_now, self.already_reconciled, self.would_reconcile)
        if sum(bool(flag) for flag in flags) > 1:
            # 防御性兜底：调用方传错时绝不报告“本次真实入账”。
            self.reconciled_now = False
            self.already_reconciled = False
            self.would_reconcile = False
        self.reconciled = bool(self.reconciled_now)

    def set_outcome(self, *, now: bool = False, already: bool = False,
                    would: bool = False, result: str | None = None,
                    reason: str | None = None) -> OrderReconciliation:
        """统一设置资金结果语义，保证三个布尔字段不会同时为真。"""

        self.reconciled_now = bool(now)
        self.already_reconciled = bool(already)
        self.would_reconcile = bool(would)
        if result is not None:
            self.result = result
        if reason is not None:
            self.reason_code = reason
        self._normalize_outcome()
        return self

    def _derive_result(self) -> str:
        reason = str(self.detail.get("reason") or "")
        if self.state == "A":
            if reason == "transaction_id_conflict":
                return "TRANSACTION_ID_CONFLICT"
            if reason in {"amount_mismatch", "missing_transaction_id"}:
                return "VALIDATION_ERROR"
            if self.would_reconcile:
                return "WOULD_RECONCILE"
            if self.already_reconciled:
                return "ALREADY_RECONCILED"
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
            "reconciled_now": bool(self.reconciled_now),
            "already_reconciled": bool(self.already_reconciled),
            "would_reconcile": bool(self.would_reconcile),
            "commit_verified": bool(self.commit_verified),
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


def _safe_error_summary(exc: BaseException) -> str:
    """受控错误摘要：去除 URL/凭据样式内容，避免日志泄漏。"""

    import re

    text = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
    text = re.sub(r"[a-zA-Z][a-zA-Z0-9+.-]*://\S+", "<url>", text)
    text = re.sub(r"(?i)bearer\s+\S+", "Bearer <redacted>", text)
    text = re.sub(r"(?i)(password|token|secret|authorization)\s*[:=]\s*\S+", r"\1=<redacted>", text)
    return text[:160]


def classify_reconciliation_exception(
    db, order: RechargeOrder, exc: BaseException, *, txn: str = "",
    batch_id: str = "",
) -> OrderReconciliation:
    """精确分类异常：只有查询证明交易号归属其他订单才判交易号冲突。

    SQLite / PostgreSQL 均使用同一证据查询；数据库会话已失效时查询失败，
    此时绝不猜测为交易号冲突，而是归类为 DATABASE_ERROR。
    """

    error_class = type(exc).__name__
    owner = None
    if isinstance(exc, IntegrityError) and txn:
        try:
            owner = _transaction_owner(db, txn, exclude_order_id=str(order.id))
        except Exception:  # noqa: BLE001 - 会话失效时不能认定冲突
            owner = None
    if owner:
        result, reason, retryable = "TRANSACTION_ID_CONFLICT", "transaction_id_conflict", False
    elif isinstance(exc, IntegrityError):
        result, reason, retryable = "DATABASE_ERROR", "database_integrity_error", True
    elif isinstance(exc, (wechatpay.PaymentError, TimeoutError)) or "Timeout" in error_class:
        result, reason, retryable = "PROVIDER_ERROR", "provider_error", True
    elif isinstance(exc, (BillingError, SQLAlchemyError, PendingRollbackError)):
        result, reason, retryable = "DATABASE_ERROR", "database_error", True
    elif isinstance(exc, (ValueError, TypeError, KeyError)):
        result, reason, retryable = "VALIDATION_ERROR", "invalid_data", False
    else:
        result, reason, retryable = "UNKNOWN_ERROR", "unexpected_error", True
    detail = {
        "reason": reason,
        "error_class": error_class,
        "error_summary": _safe_error_summary(exc),
        "batch_id": batch_id,
        "retryable": retryable,
    }
    if owner:
        detail["conflict_order_id"] = str(owner)
    return OrderReconciliation(
        "F", str(order.out_trade_no), str(order.status or ""), "ISOLATED", "isolated",
        detail, result=result, reason_code=result, error_class=error_class,
        retryable=retryable, order_id=str(order.id),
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
        ).set_outcome(already=True, result="ALREADY_RECONCILED", reason="IDEMPOTENT_SUCCESS")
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
                    result="TRANSACTION_ID_CONFLICT",
                    reason_code="TRANSACTION_ID_CONFLICT", retryable=False,
                )
            marked = False
            if dry_run:
                # 模拟入账绝不改变订单/余额/流水，也绝不统计为真实入账。
                return make(
                    "A", out_trade_no, local_status, remote_state, "would_mark_paid",
                    {"transaction_id": txn, "amount_cents": int(order.amount_cents),
                     "simulation": True},
                    result="WOULD_RECONCILE", reason_code="WOULD_RECONCILE",
                ).set_outcome(would=True)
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
            except BillingError:
                # 状态被其他 Worker 改变：按库内最终状态判定，绝不猜测支付成功。
                try:
                    fresh = db.get(RechargeOrder, order_id)
                except Exception:  # noqa: BLE001
                    fresh = None
                if fresh is not None and str(fresh.status) == "paid" and (
                    not str(fresh.transaction_id or "") or str(fresh.transaction_id) == txn
                ):
                    return make(
                        "B", out_trade_no, "paid", "SUCCESS", "already_reconciled",
                        {"reason": "concurrent_mark_paid", "transaction_id": txn},
                        result="ALREADY_RECONCILED", reason_code="IDEMPOTENT_SUCCESS",
                    ).set_outcome(already=True)
                return make(
                    "F", out_trade_no, local_status, remote_state, "isolated",
                    {"reason": "billing_rejected", "error_class": "BillingError"},
                    result="DATABASE_ERROR", reason_code="BILLING_REJECTED",
                    error_class="BillingError", retryable=True,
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
                    "A", out_trade_no, local_status, remote_state, "marked_paid",
                    {"transaction_id": txn, "amount_cents": int(order.amount_cents)},
                    result="SUCCESS", reason_code="MARKED_PAID",
                ).set_outcome(now=True)
            # mark_paid 返回 False 只能是同交易号幂等；仍以库内最终状态为准。
            try:
                fresh = db.get(RechargeOrder, order_id)
            except Exception:  # noqa: BLE001
                fresh = None
            if fresh is not None and str(fresh.status) == "paid" and (
                not str(fresh.transaction_id or "") or str(fresh.transaction_id) == txn
            ):
                return make(
                    "B", out_trade_no, "paid", "SUCCESS", "already_reconciled",
                    {"reason": "idempotent_paid", "transaction_id": txn},
                    result="ALREADY_RECONCILED", reason_code="IDEMPOTENT_SUCCESS",
                ).set_outcome(already=True)
            return make(
                "F", out_trade_no, local_status, remote_state, "isolated",
                {"reason": "mark_paid_returned_false_without_paid_state",
                 "error_class": "BillingError"},
                result="DATABASE_ERROR", reason_code="UNCONFIRMED_MARK_PAID",
                error_class="BillingError", retryable=True,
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
            return make(
                "B", out_trade_no, local_status, remote_state, "noop",
                result="ALREADY_RECONCILED", reason_code="ALREADY_PAID",
            ).set_outcome(already=True)
        return make(
            "C", out_trade_no, local_status, remote_state, "alert",
            {"reason": "local_paid_remote_unpaid",
             "remote_transaction_id": str(remote.get("transaction_id") or "")},
        )

    if remote_state == "SUCCESS":
        return make("C", out_trade_no, local_status, remote_state, "alert",
                    {"reason": "local_closed_remote_paid"})
    return make("D", out_trade_no, local_status, remote_state, "noop")


def _isolated_error_result(order: RechargeOrder, exc: BaseException, *,
                           batch_id: str, db=None, txn: str = "") -> OrderReconciliation:
    """单笔异常分类：绝不把异常当成功，也不向普通用户泄漏原始错误。"""

    if db is None:
        # 兼容旧调用点；无会话时没有冲突证据，一律按数据库错误/普通分类。
        class _NoDb:
            def scalar(self, *_args, **_kwargs):
                return None
        db = _NoDb()
    return classify_reconciliation_exception(
        db, order, exc, txn=txn, batch_id=batch_id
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


def _cursor_scope(older_than_seconds: int | None) -> str:
    """不同过滤条件使用独立游标，避免参数切换时漏扫（如 v0.34.2 测试场景）。"""

    value = max(0, int(older_than_seconds)) if older_than_seconds is not None else 0
    return f"wechat:{value}"


def _cursor_row(db, scope: str) -> ReconciliationCursor | None:
    """读取持久化游标；PostgreSQL 使用 SKIP LOCKED 避免多 Worker 重复领取。"""

    bind = db.get_bind()
    stmt = select(ReconciliationCursor).where(ReconciliationCursor.scope == scope)
    if bind.dialect.name == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)
    return db.scalar(stmt)


def _scan_page(db, *, older_than_seconds: int | None, limit: int,
               cursor: ReconciliationCursor | None) -> list[RechargeOrder]:
    """复合 keyset 分页：created_at ASC, id ASC；created_at 为空的历史订单排最前。"""

    query = (
        select(RechargeOrder)
        .where(RechargeOrder.provider == "wechat")
        .where(RechargeOrder.status.in_(["pending", "paid"]))
    )
    if older_than_seconds is not None:
        cutoff = utc_now() - timedelta(seconds=max(0, int(older_than_seconds)))
        query = query.where(RechargeOrder.created_at <= cutoff)
    if cursor is not None:
        if cursor.last_created_at is None:
            after = and_(
                RechargeOrder.created_at.is_(None),
                RechargeOrder.id > str(cursor.last_order_id or ""),
            )
        else:
            after = or_(
                RechargeOrder.created_at > cursor.last_created_at,
                and_(
                    RechargeOrder.created_at == cursor.last_created_at,
                    RechargeOrder.id > str(cursor.last_order_id or ""),
                ),
            )
        query = query.where(after)
    nulls_first = case((RechargeOrder.created_at.is_(None), 0), else_=1)
    return list(
        db.scalars(
            query.order_by(nulls_first, RechargeOrder.created_at, RechargeOrder.id).limit(limit)
        )
    )


def _advance_cursor(db, scope: str, orders: list[RechargeOrder], *, wrapped: bool,
                    lease: ScanLease | None = None) -> None:
    """批次结束推进游标；失效 Worker 必须通过 fencing 校验才能写入。"""

    if not orders:
        return
    if lease is not None and not verify_scan_lease(db, lease):
        # Lease 已过期或被新 Worker 抢占：绝不推进 Cursor。
        return
    row = _cursor_row(db, scope)
    if row is None:
        row = ReconciliationCursor(scope=scope)
        db.add(row)
    last = orders[-1]
    row.last_created_at = last.created_at
    row.last_order_id = str(last.id)
    if wrapped:
        row.cycle = int(row.cycle or 0) + 1
        observability.increment("bidcraft_reconciliation_scan_cursor_resets_total")
    observability.increment("bidcraft_reconciliation_scan_total")


def _candidate_orders(db, *, older_than_seconds: int | None, limit: int,
                      lease: ScanLease | None = None) -> list[RechargeOrder]:
    """无饥饿扫描：持久化 keyset 游标逐页推进，退避状态来自数据库。

    v0.34.4 起失败次数与下次重试时间由 ``reconciliation_schedule_state`` 提供，
    Worker 重启 / 多 Worker 共享同一份权威状态；进程内缓存仅作兼容。
    """

    scope = _cursor_scope(older_than_seconds)
    # 兼容尚未执行 Alembic 的历史库：幂等补齐本模块定义的表。
    Base.metadata.create_all(
        db.get_bind(),
        tables=[ReconciliationCursor.__table__, ReconciliationScheduleState.__table__],
        checkfirst=True,
    )
    cursor = _cursor_row(db, scope)
    page = _scan_page(
        db, older_than_seconds=older_than_seconds, limit=limit, cursor=cursor
    )
    wrapped = False
    if not page and cursor is not None:
        # 到达末尾：下一批从起点重新开始新一轮。
        wrapped = True
        row = _cursor_row(db, scope)
        if row is not None:
            row.last_created_at = None
            row.last_order_id = None
        page = _scan_page(
            db, older_than_seconds=older_than_seconds, limit=limit, cursor=None
        )

    now = get_backoff_policy().now_fn()
    states = load_schedule_states(db, scope, [str(order.id) for order in page])
    selected: list[tuple[int, Any, RechargeOrder]] = []
    for order in page:
        state = states.get(str(order.id))
        priority = 0 if order.status == "pending" else 3
        if state is not None and int(state.failure_count or 0) > 0:
            next_retry = state.next_retry_at
            # 时间统一 naive UTC；若异常库里存在 tz-aware 值则先归一化比较。
            retry_at = next_retry.replace(tzinfo=None) if next_retry is not None else None
            if retry_at is None or retry_at > now:
                observability.increment("bidcraft_reconciliation_scan_skipped_total")
                continue  # 退避期内不查询 provider，但游标仍推进
            priority += 1
        elif (state is not None and state.last_success_at is not None
              and (now - state.last_success_at.replace(tzinfo=None)).total_seconds() < 60.0):
            priority += 2
        selected.append((priority, str(order.id), order))
    selected.sort(key=lambda row: (row[0], row[1]))
    _advance_cursor(db, scope, page, wrapped=wrapped, lease=lease)
    return [row[2] for row in selected[:limit]]


def _recompute_report_stats(report: dict[str, Any]) -> None:
    """由逐笔结果重新计算统计，确保守恒与互斥语义。"""

    items = report.get("results") or []
    result_counts = Counter(str(item.get("result")) for item in items)
    report["scanned"] = len(items)
    report["processed"] = len(items)
    report["reconciled"] = sum(1 for item in items if item.get("reconciled_now"))
    report["already_reconciled"] = sum(
        1 for item in items if item.get("already_reconciled")
    )
    report["would_reconcile"] = sum(1 for item in items if item.get("would_reconcile"))
    report["not_paid"] = result_counts["NOT_PAYABLE"] + result_counts["PAYMENT_NOT_FOUND"]
    report["pending"] = result_counts["PAYMENT_PENDING"]
    report["failed"] = sum(
        1 for item in items
        if item.get("result") in {
            "PROVIDER_ERROR", "UNKNOWN_ERROR", "DATABASE_ERROR", "VALIDATION_ERROR"
        }
    )
    report["conflict"] = result_counts["TRANSACTION_ID_CONFLICT"]
    report["retryable"] = sum(1 for item in items if item.get("retryable"))
    report["outcome_counts"] = {
        key: value for key, value in result_counts.items() if value
    }


def _finalize_report_after_commit(report: dict[str, Any], *, committed: bool) -> dict[str, Any]:
    """提交后定稿：用数据库真实流水数替换 mark_paid 的意图计数。"""

    if not report.get("results"):
        report["commit_verified"] = bool(committed)
        return report
    if not committed:
        # 提交失败：所有意图入账都必须下调为数据库错误，绝不虚报成功。
        for item in report["results"]:
            if item.get("reconciled_now"):
                item["reconciled_now"] = False
                item["reconciled"] = False
                item["already_reconciled"] = False
                item["would_reconcile"] = False
                item["result"] = "DATABASE_ERROR"
                item["reason_code"] = "COMMIT_FAILED"
                item["retryable"] = True
        report["commit_verified"] = False
        report["commit_error"] = "database_transaction_not_committed"
        _recompute_report_stats(report)
        return report
    try:
        with session_scope() as verify_db:
            order_ids = [
                str(item["order_id"]) for item in report["results"] if item.get("order_id")
            ]
            credited = 0
            if order_ids:
                credited = int(
                    verify_db.scalar(
                        select(func.count())
                        .select_from(CreditTransaction)
                        .where(CreditTransaction.ref_type == "order")
                        .where(CreditTransaction.ref_id.in_(order_ids))
                    )
                    or 0
                )
            reported = sum(1 for item in report["results"] if item.get("reconciled_now"))
            if reported > credited:
                for item in report["results"]:
                    if item.get("reconciled_now"):
                        item["reconciled_now"] = False
                        item["reconciled"] = False
                        item["result"] = "DATABASE_ERROR"
                        item["reason_code"] = "LEDGER_VERIFICATION_FAILED"
                        item["retryable"] = True
                        break
                _recompute_report_stats(report)
        report["commit_verified"] = True
    except Exception as exc:  # noqa: BLE001 - 验证失败时保守下调，绝不虚报
        report["commit_verified"] = False
        report["verification_error_class"] = type(exc).__name__
        for item in report["results"]:
            if item.get("reconciled_now"):
                item["reconciled_now"] = False
                item["reconciled"] = False
                item["result"] = "DATABASE_ERROR"
                item["reason_code"] = "COMMIT_VERIFICATION_FAILED"
                item["retryable"] = True
        _recompute_report_stats(report)
    return report


def reconcile_all(
    db=None,
    *,
    dry_run: bool = True,
    query_fn: QueryFn | None = None,
    older_than_seconds: int | None = None,
    limit: int = 200,
    actor: dict[str, Any] | None = None,
    _lease: ScanLease | None = None,
) -> dict[str, Any]:
    """批量对账：单笔异常隔离 + 结构化统计；保留 v0.34.1 返回字段。

    ``_lease`` 为内部参数：自管理路径抢占的租约传给内层调用，避免重复抢占。
    """

    if db is None:
        # 自管理事务：批次报告必须等外层提交完成后再定稿，提交失败时不得虚报入账。
        # v0.34.4：租约在独立短事务中抢占并提交，保证扫描期间其他 Worker 能看到。
        scope = _cursor_scope(older_than_seconds)
        lease: ScanLease | None = None
        try:
            with session_scope() as lease_db:
                lease = acquire_scan_lease(
                    lease_db, scope=scope, owner=_worker_id(), ttl_seconds=_LEASE_TTL_SECONDS
                )
        except Exception as exc:  # noqa: BLE001 - 数据库异常不得虚报成功
            logger.error("payment.reconcile lease_acquire_failed error=%s", type(exc).__name__)
            return _db_error_report(dry_run=dry_run, error_class=type(exc).__name__)
        if lease is None:
            return _busy_report(dry_run=dry_run)

        # SQLite 并发 Worker 写入扫描游标时可能短暂 locked，使用有界重试；
        # 重试前事务已回滚，不会保留上一轮的入账意图。
        report: dict[str, Any] | None = None
        committed = False
        commit_error_class = ""
        try:
            for attempt in range(5):
                try:
                    with session_scope() as check_db:
                        if not verify_scan_lease(check_db, lease):
                            observability.increment(
                                "bidcraft_reconciliation_stale_worker_rejected_total"
                            )
                            return _busy_report(dry_run=dry_run)
                    with session_scope() as own_db:
                        report = reconcile_all(
                            own_db, dry_run=dry_run, query_fn=query_fn,
                            older_than_seconds=older_than_seconds, limit=limit,
                            actor=actor, _lease=lease,
                        )
                    committed = True
                    break
                except Exception as exc:  # noqa: BLE001 - 提交失败也要给出真实结果
                    commit_error_class = type(exc).__name__
                    summary = _safe_error_summary(exc)
                    is_lock = isinstance(exc, OperationalError) and (
                        "locked" in summary.lower() or "busy" in summary.lower()
                    )
                    if is_lock and attempt < 4:
                        logger.warning(
                            "payment.reconcile commit_locked retry=%s error_class=%s",
                            attempt + 1, commit_error_class,
                        )
                        time.sleep(0.05 * (attempt + 1))
                        continue
                    logger.error(
                        "payment.reconcile commit_failed error_class=%s summary=%s",
                        commit_error_class, summary,
                    )
                    break
        finally:
            # 正常/异常释放都必须 fencing；旧 Worker 不能释放新 Worker 的租约。
            try:
                with session_scope() as release_db:
                    release_scan_lease(release_db, lease)
            except Exception as exc:  # noqa: BLE001 - 释放失败由 TTL 兜底回收
                logger.warning("payment.reconcile lease_release_failed error=%s",
                               type(exc).__name__)
        if report is None:
            return {
                "dry_run": bool(dry_run), "scanned": 0, "processed": 0,
                "counts": {state: 0 for state in "ABCDEF"}, "results": [],
                "batch_id": "", "total": 0, "reconciled": 0,
                "already_reconciled": 0, "would_reconcile": 0, "not_paid": 0,
                "pending": 0, "failed": 1, "conflict": 0, "retryable": 1,
                "outcome_counts": {"DATABASE_ERROR": 1},
                "started_at": iso_utc(failed_at := utc_now()),
                "finished_at": iso_utc(failed_at), "duration_ms": 0.0,
                "commit_verified": False, "commit_error_class": commit_error_class,
            }
        return _finalize_report_after_commit(report, committed=committed)

    batch_id = uuid.uuid4().hex[:12]
    started_at = utc_now()
    started = time.monotonic()
    capped = max(1, min(1000, int(limit)))
    scope = _cursor_scope(older_than_seconds)
    local_lease = _lease is None
    lease = _lease
    if lease is None:
        lease = acquire_scan_lease(
            db, scope=scope, owner=_worker_id(), ttl_seconds=_LEASE_TTL_SECONDS
        )
    if lease is None:
        return _busy_report(dry_run=dry_run)
    try:
        orders = _candidate_orders(
            db, older_than_seconds=older_than_seconds, limit=capped, lease=lease
        )
    except Exception:
        if local_lease:
            release_scan_lease(db, lease)
        raise

    results: list[OrderReconciliation] = []
    session_broken = False
    last_refresh = time.monotonic()
    for index, order in enumerate(orders):
        item_started = time.monotonic()
        # v0.34.4 租约心跳：TTL 可能短于整批扫描时间，处理中必须续租；
        # 任何 fencing 失败都停止后续订单，避免双 Worker 同时有效。
        if lease is not None and not session_broken and index:
            due = (
                index % _LEASE_REFRESH_EVERY == 0
                or time.monotonic() - last_refresh >= _LEASE_TTL_SECONDS / 3
            )
            if due:
                try:
                    renewed = refresh_scan_lease(
                        db, lease, ttl_seconds=_LEASE_TTL_SECONDS
                    )
                except SQLAlchemyError:
                    renewed = None
                last_refresh = time.monotonic()
                if renewed is None:
                    observability.increment(
                        "bidcraft_reconciliation_stale_worker_rejected_total"
                    )
                    logger.warning(
                        "payment.reconcile lease_refresh_failed scope=%s", scope
                    )
                    break
                lease = renewed
        if session_broken:
            result = classify_reconciliation_exception(
                db, order, SQLAlchemyError("批次事务已失效，停止后续入账"),
                batch_id=batch_id,
            ).set_outcome()
            result.detail["reason"] = "batch_aborted_database_unavailable"
            result.reason_code = "DATABASE_ERROR"
            results.append(result)
            continue
        remote: dict[str, object] | None = None
        failure_exc: BaseException | None = None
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
                try:
                    nested.rollback()
                except Exception:  # noqa: BLE001 - 外层事务失效，后续不能再执行 SQL
                    session_broken = True
                    raise
                raise
        except Exception as exc:  # noqa: BLE001 - 单笔异常必须隔离
            failure_exc = exc
            txn = str((remote or {}).get("transaction_id") or "")
            result = classify_reconciliation_exception(
                db, order, exc, txn=txn, batch_id=batch_id
            )
            if isinstance(exc, PendingRollbackError) or not db.is_active:
                session_broken = True
            logger.warning(
                "payment.reconcile isolated batch_id=%s order_id=%s error_class=%s "
                "reason_code=%s retryable=%s",
                batch_id, result.order_id, result.error_class,
                result.reason_code, result.retryable,
            )
        if session_broken:
            # 数据库事务已失效：不能写入调度状态，也不能虚报成功。
            result.retryable = True
            result.detail["schedule_write_failed"] = True
        else:
            _persist_schedule_result(
                db, scope=scope, order=order, result=result, exc=failure_exc
            )
        _log_item(result, batch_id=batch_id, duration_ms=(time.monotonic() - item_started) * 1000)
        results.append(result)

    finished_at = utc_now()
    counts = Counter(r.state for r in results)
    result_counts = Counter(r.result for r in results)
    # v0.34.3：统计严格来自互斥的入账语义字段，不再用 result_counts["SUCCESS"]。
    report = {
        "dry_run": bool(dry_run),
        "scanned": len(results),
        "counts": {state: counts.get(state, 0) for state in "ABCDEF"},
        "results": [r.as_dict() for r in results],
        "batch_id": batch_id,
        "total": len(orders),
        "processed": len(results),
        "reconciled": sum(1 for r in results if r.reconciled_now),
        "already_reconciled": sum(1 for r in results if r.already_reconciled),
        "would_reconcile": sum(1 for r in results if r.would_reconcile),
        "not_paid": result_counts["NOT_PAYABLE"] + result_counts["PAYMENT_NOT_FOUND"],
        "pending": result_counts["PAYMENT_PENDING"],
        "failed": sum(
            1 for r in results
            if r.result in {"PROVIDER_ERROR", "UNKNOWN_ERROR", "DATABASE_ERROR",
                            "VALIDATION_ERROR"}
        ),
        "conflict": result_counts["TRANSACTION_ID_CONFLICT"],
        "retryable": sum(1 for r in results if r.retryable),
        "outcome_counts": {
            result: result_counts[result] for result in (
                "SUCCESS", "WOULD_RECONCILE", "ALREADY_RECONCILED", "NOT_PAYABLE",
                "PAYMENT_NOT_FOUND", "PAYMENT_PENDING", "PAYMENT_FAILED",
                "TRANSACTION_ID_CONFLICT", "DATABASE_ERROR", "PROVIDER_ERROR",
                "VALIDATION_ERROR", "UNKNOWN_ERROR",
            ) if result_counts[result]
        },
        "batch_aborted": session_broken,
        "commit_verified": False,  # 外部 session：事务所有权归调用方
        "started_at": iso_utc(started_at),
        "finished_at": iso_utc(finished_at),
        "duration_ms": round((time.monotonic() - started) * 1000, 3),
    }
    if report["processed"] != len(results):
        raise RuntimeError("批次守恒失败：processed 必须等于结果数")
    if (sum(1 for r in results if r.reconciled_now) != report["reconciled"]
            or sum(1 for r in results if r.already_reconciled) != report["already_reconciled"]
            or sum(1 for r in results if r.would_reconcile) != report["would_reconcile"]):
        raise RuntimeError("批次守恒失败：入账语义统计与逐笔结果不一致")
    if local_lease:
        # 仅释放本调用抢占的租约；传入租约由外层负责（fencing 校验）。
        release_scan_lease(db, lease)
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
