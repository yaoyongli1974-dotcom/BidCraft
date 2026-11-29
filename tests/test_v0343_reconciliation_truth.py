"""v0.34.3 Phase 1：对账统计必须反映真实资金入账结果。

所有入账均复用 billing.mark_paid；本文件用真实 SQLite 事务验证余额与
CreditTransaction 流水，绝不通过 mock mark_paid 宣称资金一致。
"""

from __future__ import annotations

from datetime import timedelta
from itertools import count

import pytest

pytest.importorskip("fastapi")

pytestmark = pytest.mark.usefixtures("db")

from sqlalchemy import func, select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from bidcraft import billing  # noqa: E402
from bidcraft.clock import utc_now  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import CreditTransaction, RechargeOrder, User  # noqa: E402
from bidcraft.services import payment_reconciliation as pr  # noqa: E402

SEQ = count(1)


def _seed(db, *, count_orders=1, txn="", amount=100, age=0):
    user = User(id=f"v0343-u-{next(SEQ)}", username=f"truth-{next(SEQ)}",
                password_hash="x", role="viewer", credits=0)
    db.add(user)
    db.flush()
    orders = []
    for _ in range(count_orders):
        seq = next(SEQ)
        order = RechargeOrder(
            id=f"v0343-o-{seq}", user_id=user.id, out_trade_no=f"v0343-out-{seq}",
            amount_cents=amount, credits=10, status="pending", provider="wechat",
            transaction_id=txn, created_at=utc_now() - timedelta(seconds=age),
        )
        db.add(order)
        orders.append(order)
    db.flush()
    return user, orders


def _wechat(txn, amount=100):
    return {"trade_state": "SUCCESS", "transaction_id": txn, "amount": amount}


def test_dry_run_is_simulation_not_real_credit():
    with session_scope() as db:
        user, (order,) = _seed(db)
        before = db.scalar(select(func.count()).select_from(CreditTransaction))
        report = pr.reconcile_all(
            db, dry_run=True, query_fn=lambda no: _wechat("wx-dry"), limit=10,
        )
        item = report["results"][0]
        assert item["result"] == "WOULD_RECONCILE"
        assert item["would_reconcile"] is True
        assert item["reconciled_now"] is False and item["already_reconciled"] is False
        assert report["reconciled"] == 0 and report["would_reconcile"] == 1
        assert db.scalar(select(func.count()).select_from(CreditTransaction)) == before
        assert db.get(User, user.id).credits == 0
        assert db.get(RechargeOrder, order.id).status == "pending"


def test_real_reconciled_count_matches_new_ledger_and_balance_delta():
    with session_scope() as db:
        user, (order,) = _seed(db)
        before = db.scalar(select(func.count()).select_from(CreditTransaction))
        report = pr.reconcile_all(
            db, dry_run=False, query_fn=lambda no: _wechat("wx-real"), limit=10,
        )
        item = report["results"][0]
        assert item["result"] == "SUCCESS" and item["reconciled_now"] is True
        assert item["would_reconcile"] is False and item["already_reconciled"] is False
        added = db.scalar(select(func.count()).select_from(CreditTransaction)) - before
        assert report["reconciled"] == added == 1
        assert db.get(User, user.id).credits == 10 == 10 * added
        assert db.get(RechargeOrder, order.id).status == "paid"


def test_already_paid_order_is_not_counted_as_new_credit():
    with session_scope() as db:
        user, (_order,) = _seed(db)
        pr.reconcile_all(db, dry_run=False, query_fn=lambda no: _wechat("wx-once"), limit=10)
        before = db.scalar(select(func.count()).select_from(CreditTransaction))
        report = pr.reconcile_all(
            db, dry_run=False, query_fn=lambda no: _wechat("wx-once"), limit=10,
        )
        # 已支付订单在 paid 状态下被扫描，报告为已入账而非本次入账。
        assert report["already_reconciled"] == 1 and report["reconciled"] == 0
        assert db.scalar(select(func.count()).select_from(CreditTransaction)) == before
        assert db.get(User, user.id).credits == 10


def test_mark_paid_false_without_paid_state_is_never_reported_success():
    with session_scope() as db:
        user, (order,) = _seed(db)
        original = billing.mark_paid
        try:
            billing.mark_paid = lambda *_a, **_kw: False
            result = pr.reconcile_one(db, order, wechat=_wechat("wx-false"), dry_run=False)
        finally:
            billing.mark_paid = original
        assert result.result == "DATABASE_ERROR"
        assert result.reconciled_now is False and result.retryable is True
        assert db.get(User, user.id).credits == 0
        assert db.get(RechargeOrder, order.id).status == "pending"


def test_commit_failure_is_not_reported_as_success(monkeypatch):
    """外层提交失败时必须下调真实入账数并标注未验证。"""

    with session_scope() as setup:
        _seed(setup)
    original = Session.commit

    def failing_commit(self):
        raise RuntimeError("simulated connection loss")

    monkeypatch.setattr(Session, "commit", failing_commit)
    report = pr.reconcile_all(
        None, dry_run=False, query_fn=lambda no: _wechat("wx-commit-fail"), limit=10,
    )
    monkeypatch.setattr(Session, "commit", original)
    assert report["reconciled"] == 0
    assert report["commit_verified"] is False
    assert report["failed"] >= 1


def test_batch_conservation_and_mutually_exclusive_outcomes():
    with session_scope() as db:
        _seed(db, count_orders=3)
        responses = {}
        report = pr.reconcile_all(db, dry_run=False, query_fn=lambda no: responses.setdefault(no, _wechat("wx-守恒")), limit=10)
        assert report["processed"] == len(report["results"])
        for item in report["results"]:
            flags = (item["reconciled_now"], item["already_reconciled"], item["would_reconcile"])
            assert sum(bool(flag) for flag in flags) <= 1, item
