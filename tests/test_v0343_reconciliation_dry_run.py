"""v0.34.3：dry-run 只读语义与统计隔离专项。"""

from __future__ import annotations

from itertools import count

import pytest

pytest.importorskip("fastapi")

pytestmark = pytest.mark.usefixtures("db")

from sqlalchemy import func, select  # noqa: E402

from bidcraft.clock import utc_now  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import CreditTransaction, RechargeOrder, User  # noqa: E402
from bidcraft.services import payment_reconciliation as pr  # noqa: E402

SEQ = count(1)


def _seed(db):
    user = User(id=f"v0343d-u-{next(SEQ)}", username=f"dry-{next(SEQ)}",
                password_hash="x", role="viewer", credits=0)
    db.add(user)
    db.flush()
    order = RechargeOrder(
        id=f"v0343d-o-{next(SEQ)}", user_id=user.id,
        out_trade_no=f"v0343d-out-{next(SEQ)}", amount_cents=100, credits=10,
        status="pending", provider="wechat", created_at=utc_now(),
    )
    db.add(order)
    db.flush()
    return user, order


def test_dry_run_never_mutates_order_balance_ledger_or_transaction_id():
    with session_scope() as db:
        user, order = _seed(db)
        before_ledger = db.scalar(select(func.count()).select_from(CreditTransaction))
        before_txn = order.transaction_id
        report = pr.reconcile_all(
            db, dry_run=True,
            query_fn=lambda no: {"trade_state": "SUCCESS", "transaction_id": "wx-dry-only",
                                 "amount": 100},
            limit=10,
        )
        assert report["dry_run"] is True
        assert report["reconciled"] == 0
        assert report["would_reconcile"] == 1
        assert report["already_reconciled"] == 0
        assert db.scalar(select(func.count()).select_from(CreditTransaction)) == before_ledger
        assert db.get(User, user.id).credits == 0
        fresh = db.get(RechargeOrder, order.id)
        assert fresh.status == "pending" and fresh.transaction_id == before_txn


def test_dry_run_on_paid_order_reports_already_reconciled():
    with session_scope() as db:
        user, _order = _seed(db)
        pr.reconcile_all(
            db, dry_run=False,
            query_fn=lambda no: {"trade_state": "SUCCESS", "transaction_id": "wx-once",
                                 "amount": 100},
            limit=10,
        )
        report = pr.reconcile_all(
            db, dry_run=True,
            query_fn=lambda no: {"trade_state": "SUCCESS", "transaction_id": "wx-once",
                                 "amount": 100},
            limit=10,
        )
        assert report["already_reconciled"] == 1
        assert report["would_reconcile"] == 0 and report["reconciled"] == 0
        assert db.get(User, user.id).credits == 10
