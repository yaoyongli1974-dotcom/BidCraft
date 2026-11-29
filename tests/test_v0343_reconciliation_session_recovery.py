"""v0.34.3 Phase 2：SAVEPOINT 回滚后 Session 可恢复，批次继续推进。"""

from __future__ import annotations

from itertools import count

import pytest

pytest.importorskip("fastapi")

pytestmark = pytest.mark.usefixtures("db")

from sqlalchemy.exc import IntegrityError  # noqa: E402

from bidcraft import billing  # noqa: E402
from bidcraft.clock import utc_now  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import RechargeOrder, User  # noqa: E402
from bidcraft.services import payment_reconciliation as pr  # noqa: E402

SEQ = count(1)


def _seed(db):
    user = User(id=f"v0343s-u-{next(SEQ)}", username=f"rec-{next(SEQ)}",
                password_hash="x", role="viewer", credits=0)
    db.add(user)
    db.flush()
    orders = []
    for _ in range(3):
        order = RechargeOrder(
            id=f"v0343s-o-{next(SEQ)}", user_id=user.id,
            out_trade_no=f"v0343s-out-{next(SEQ)}", amount_cents=100, credits=10,
            status="pending", provider="wechat", created_at=utc_now(),
        )
        db.add(order)
        orders.append(order)
    db.flush()
    return user, orders


def _wechat(txn):
    return {"trade_state": "SUCCESS", "transaction_id": txn, "amount": 100}


def test_savepoint_rollback_recovers_and_later_orders_are_credited():
    with session_scope() as db:
        user, orders = _seed(db)
        original = billing.mark_paid

        def selective_mark(session, order, **kwargs):
            if order.id == orders[0].id:
                raise IntegrityError("UPDATE", {}, Exception("local constraint"))
            return original(session, order, **kwargs)

        try:
            billing.mark_paid = selective_mark
            responses = {o.out_trade_no: _wechat(f"wx-recover-{i}")
                         for i, o in enumerate(orders)}
            report = pr.reconcile_all(
                db, dry_run=False, query_fn=lambda no: responses[no], limit=10,
            )
        finally:
            billing.mark_paid = original
        results = {item["order_id"]: item for item in report["results"]}
        assert results[orders[0].id]["result"] == "DATABASE_ERROR"
        assert results[orders[1].id]["result"] == "SUCCESS"
        assert results[orders[2].id]["result"] == "SUCCESS"
        assert db.get(RechargeOrder, orders[0].id).status == "pending"
        assert db.get(RechargeOrder, orders[1].id).status == "paid"
        assert db.get(User, user.id).credits == 20
        assert report["reconciled"] == 2
        # 会话可继续使用
        db.get(User, user.id).credits = 25
        db.flush()
        assert db.get(User, user.id).credits == 25


def test_unknown_integrity_error_is_not_reported_as_conflict():
    with session_scope() as db:
        _, (order, *_rest) = _seed(db)
        original = billing.mark_paid

        def boom(*_args, **_kwargs):
            raise IntegrityError("INSERT", {}, Exception("NOT NULL constraint failed"))

        try:
            billing.mark_paid = boom
            result = pr.reconcile_one(db, order, wechat=_wechat("wx-nn"), dry_run=False)
        finally:
            billing.mark_paid = original
        assert result.result == "DATABASE_ERROR"
        assert result.error_class == "IntegrityError"
        assert "conflict_order_id" not in result.detail
