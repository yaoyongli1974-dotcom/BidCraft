"""v0.34.2 Phase 3/5：支付对账异常隔离、交易号冲突与扫描调度测试。

覆盖：单笔异常隔离、IntegrityError 回滚与安全重读、结果分类、
older_than_seconds 生效、retry/backoff 公平性、SQLite 并发同交易号竞争。
所有资金变更均复用 billing.mark_paid，不直接改余额。
"""

from __future__ import annotations

import threading
from datetime import timedelta

import pytest

pytest.importorskip("fastapi")

pytestmark = pytest.mark.usefixtures("db")

from itertools import count  # noqa: E402

from sqlalchemy import text  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402

from bidcraft import billing, wechatpay  # noqa: E402
from bidcraft.clock import utc_now  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import CreditTransaction, RechargeOrder, User  # noqa: E402
from bidcraft.services import payment_reconciliation  # noqa: E402

SEQ = count(1)


def _user(db, name="v0342"):
    user = User(id=f"v0342-u-{name}-{next(SEQ)}", username=f"v0342-{name}",
                password_hash="x", role="viewer", credits=0)
    db.add(user)
    db.flush()
    return user


def _order(db, user, *, status="pending", txn="", amount=100, age_seconds=0, name=None):
    seq = next(SEQ)
    order = RechargeOrder(
        id=f"v0342-o-{seq}", user_id=user.id,
        out_trade_no=f"v0342-out-{seq}", amount_cents=amount, credits=10,
        status=status, provider="wechat", transaction_id=txn,
        created_at=utc_now() - timedelta(seconds=age_seconds),
    )
    db.add(order)
    db.flush()
    return order


def _wechat(txn="wx-v0342", amount=100):
    return {"trade_state": "SUCCESS", "transaction_id": txn,
            "amount": amount, "currency": "CNY"}


def test_transaction_id_conflict_with_other_order_does_not_credit():
    with session_scope() as db:
        user = _user(db)
        owner = _order(db, user, status="paid", txn="wx-owned")
        pending = _order(db, user)
        result = payment_reconciliation.reconcile_one(
            db, pending, wechat=_wechat("wx-owned"), dry_run=False
        )
        assert result.result == "TRANSACTION_ID_CONFLICT"
        assert result.reconciled is False and result.retryable is False
        assert result.detail["conflict_order_id"] == owner.id
        assert pending.status == "pending" and user.credits == 0


def test_empty_transaction_id_is_never_credited():
    with session_scope() as db:
        user = _user(db)
        order = _order(db, user)
        result = payment_reconciliation.reconcile_one(
            db, order, wechat=_wechat(""), dry_run=False
        )
        assert result.result == "VALIDATION_ERROR"
        assert result.reason_code == "missing_transaction_id"
        assert order.status == "pending" and user.credits == 0


def test_integrity_error_rolls_back_and_session_remains_usable(monkeypatch):
    with session_scope() as db:
        user = _user(db)
        order = _order(db, user)
        user_id, order_id = user.id, order.id

    def boom(*args, **kwargs):
        raise IntegrityError("INSERT", {}, Exception("duplicate key"))

    monkeypatch.setattr(billing, "mark_paid", boom)
    with session_scope() as db:
        order = db.get(RechargeOrder, order_id)
        result = payment_reconciliation.reconcile_one(
            db, order, wechat=_wechat(), dry_run=False
        )
        assert result.result == "DATABASE_ERROR" and result.retryable is True
        assert order.status == "pending" and db.get(User, user_id).credits == 0
        # 会话可继续使用：回滚后重新读取订单并写入其他数据。
        fresh = db.get(RechargeOrder, order_id)
        assert fresh is not None and str(fresh.status) == "pending"
        fresh.credits = 7
        db.flush()
        assert fresh.credits == 7


def test_batch_isolates_first_error_and_continues_second_order():
    with session_scope() as db:
        user = _user(db)
        first = _order(db, user)
        second = _order(db, user)

        def query(no):
            if no == first.out_trade_no:
                raise TimeoutError("provider timeout")
            return _wechat("wx-second")

        report = payment_reconciliation.reconcile_all(
            db, dry_run=False, query_fn=query, limit=10
        )
        assert report["scanned"] == 2
        by_no = {r["out_trade_no"]: r for r in report["results"]}
        assert by_no[first.out_trade_no]["result"] == "PROVIDER_ERROR"
        assert by_no[first.out_trade_no]["retryable"] is True
        assert by_no[second.out_trade_no]["result"] == "SUCCESS"
        assert db.get(RechargeOrder, second.id).status == "paid"
        assert db.get(User, user.id).credits == 10
        assert report["retryable"] == 1 and report["reconciled"] == 1


def test_batch_conflict_is_isolated_and_other_order_credited():
    with session_scope() as db:
        user = _user(db)
        _order(db, user, status="paid", txn="wx-shared")
        pending = _order(db, user)
        other = _order(db, user)
        responses = {
            pending.out_trade_no: _wechat("wx-shared"),  # 属于 owner
            other.out_trade_no: _wechat("wx-other"),
        }
        report = payment_reconciliation.reconcile_all(
            db, dry_run=False, query_fn=lambda no: responses[no], limit=10
        )
        assert report["conflict"] == 1 and report["reconciled"] == 1
        assert db.get(RechargeOrder, pending.id).status == "pending"
        assert db.get(RechargeOrder, other.id).status == "paid"
        assert db.get(User, user.id).credits == 10


def test_provider_timeout_and_error_are_retryable_but_no_credit():
    with session_scope() as db:
        user = _user(db)
        timeout_order = _order(db, user, name="timeout")
        _order(db, user, name="provider")

        def query(no):
            if no == timeout_order.out_trade_no:
                raise TimeoutError("provider timeout")
            raise wechatpay.PaymentError("微信接口返回错误")

        report = payment_reconciliation.reconcile_all(
            db, dry_run=False, query_fn=query, limit=10
        )
        assert report["scanned"] == 2
        assert report["retryable"] == 2 and report["reconciled"] == 0
        assert db.get(User, user.id).credits == 0


def test_invalid_provider_response_never_credits():
    with session_scope() as db:
        user = _user(db)
        order = _order(db, user)
        result = payment_reconciliation.reconcile_one(
            db, order, wechat={"trade_state": 123}, dry_run=False
        )
        assert result.result == "VALIDATION_ERROR"
        assert result.detail["error_class"] == "VALIDATION_ERROR"
        assert order.status == "pending" and user.credits == 0


def test_closed_and_failed_payments_are_not_credited():
    with session_scope() as db:
        user = _user(db)
        for state in ("NOTPAY", "CLOSED", "PAYERROR", "REFUND"):
            order = _order(db, user, name=state)
            result = payment_reconciliation.reconcile_one(
                db, order, wechat={"trade_state": state}, dry_run=False
            )
            assert result.result in {"NOT_PAYABLE", "PAYMENT_PENDING"}
            assert order.status == "pending"
        assert db.get(User, user.id).credits == 0


def test_already_paid_order_is_not_credited_twice():
    with session_scope() as db:
        user = _user(db)
        _order(db, user, status="paid", txn="wx-paid")
        report = payment_reconciliation.reconcile_all(
            db, dry_run=False, query_fn=lambda no: _wechat("wx-paid"), limit=10
        )
        assert report["already_reconciled"] == 1 and report["reconciled"] == 0
        assert db.get(User, user.id).credits == 0


def test_older_than_seconds_filters_fresh_orders():
    with session_scope() as db:
        user = _user(db)
        old = _order(db, user, age_seconds=7200)
        fresh = _order(db, user)
        seen = []

        def query(no):
            seen.append(no)
            return {"trade_state": "NOTPAY"}

        report = payment_reconciliation.reconcile_all(
            db, dry_run=True, query_fn=query, older_than_seconds=3600, limit=10
        )
        assert report["scanned"] == 1 and seen == [old.out_trade_no]

        payment_reconciliation.reset_schedule_state()
        seen.clear()
        report2 = payment_reconciliation.reconcile_all(
            db, dry_run=True, query_fn=query, limit=10
        )
        assert report2["scanned"] == 2 and set(seen) == {old.out_trade_no, fresh.out_trade_no}


def test_backoff_defers_repeatedly_failing_orders():
    payment_reconciliation.reset_schedule_state()
    try:
        with session_scope() as db:
            user = _user(db)
            _order(db, user)

            def boom(_: str):
                raise TimeoutError("temporary outage")

            first = payment_reconciliation.reconcile_all(
                db, dry_run=True, query_fn=boom, limit=10
            )
            second = payment_reconciliation.reconcile_all(
                db, dry_run=True, query_fn=boom, limit=10
            )
            assert first["scanned"] == 1 and second["scanned"] == 0
            assert first["retryable"] == 1
    finally:
        payment_reconciliation.reset_schedule_state()


def test_batch_stats_shape_and_audit_fields():
    with session_scope() as db:
        user = _user(db)
        _order(db, user)
        report = payment_reconciliation.reconcile_all(
            db, dry_run=True, query_fn=lambda no: _wechat(), limit=10
        )
        for key in (
            "total", "processed", "reconciled", "already_reconciled", "not_paid",
            "pending", "failed", "conflict", "retryable", "started_at",
            "finished_at", "duration_ms", "batch_id",
        ):
            assert key in report, key
        item = report["results"][0]
        for key in ("order_id", "result", "reason_code", "reconciled", "error_class", "retryable"):
            assert key in item, key
        assert report["started_at"].endswith("+00:00")


def test_sqlite_concurrent_same_transaction_id_only_one_credits():
    """两个并发会话竞争同一交易号：数据库唯一索引保证最多一笔入账。"""

    with session_scope() as db:
        user = _user(db, name="race")
        a = _order(db, user)
        b = _order(db, user)
        a_id, b_id, user_id = a.id, b.id, user.id

    outcomes: list[str] = []

    def worker(order_id: str):
        try:
            with session_scope() as session:
                order = session.get(RechargeOrder, order_id)
                result = payment_reconciliation.reconcile_one(
                    session, order, wechat=_wechat("wx-race"), dry_run=False
                )
                outcomes.append(result.result)
        except Exception as exc:  # noqa: BLE001 - 线程内异常也记录后判定
            outcomes.append(f"exception:{type(exc).__name__}")

    threads = [threading.Thread(target=worker, args=(oid,)) for oid in (a_id, b_id)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive(), "并发线程超时"

    with session_scope() as db:
        orders = db.execute(
            text("SELECT id, status, transaction_id FROM recharge_orders WHERE id IN (:a, :b)"),
            {"a": a_id, "b": b_id},
        ).fetchall()
        paid = [row for row in orders if row[1] == "paid"]
        assert len(paid) <= 1, outcomes
        assert db.get(User, user_id).credits == len(paid) * 10
        assert db.query(CreditTransaction).filter_by(user_id=user_id).count() == len(paid)
        assert sum(1 for row in orders if row[2] == "wx-race") <= 1
