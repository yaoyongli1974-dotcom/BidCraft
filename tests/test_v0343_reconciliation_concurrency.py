"""v0.34.3：同一交易号并发对账，资金入账最多一次。"""

from __future__ import annotations

import threading
from itertools import count

import pytest

pytest.importorskip("fastapi")

pytestmark = pytest.mark.usefixtures("db")

from sqlalchemy import func, select, text  # noqa: E402

from bidcraft.clock import utc_now  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import CreditTransaction, RechargeOrder, User  # noqa: E402
from bidcraft.services import payment_reconciliation as pr  # noqa: E402

SEQ = count(1)


def _wechat(txn):
    return {"trade_state": "SUCCESS", "transaction_id": txn, "amount": 100}


def _seed_pair(db, txn):
    user = User(id=f"v0343cc-u-{next(SEQ)}", username=f"race-{next(SEQ)}",
                password_hash="x", role="viewer", credits=0)
    db.add(user)
    db.flush()
    ids = []
    for _ in range(2):
        seq = next(SEQ)
        order = RechargeOrder(
            id=f"v0343cc-o-{seq}", user_id=user.id,
            out_trade_no=f"v0343cc-out-{seq}", amount_cents=100, credits=10,
            status="pending", provider="wechat", created_at=utc_now(),
        )
        db.add(order)
        ids.append(order.id)
    db.flush()
    return user, ids, txn


def _run_pair(ids, txn):
    outcomes: list[str] = []

    def worker(order_id):
        try:
            with session_scope() as session:
                order = session.get(RechargeOrder, order_id)
                result = pr.reconcile_one(
                    session, order, wechat=_wechat(txn), dry_run=False
                )
                outcomes.append(result.result)
        except Exception as exc:  # noqa: BLE001
            outcomes.append(f"exception:{type(exc).__name__}")

    threads = [threading.Thread(target=worker, args=(oid,)) for oid in ids]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive(), "并发线程超时"
    return outcomes


def test_sqlite_concurrent_same_transaction_id_multiple_rounds():
    """多轮真实并发：同一 txn 竞争，最多一次入账且余额与流水一致。"""

    for round_no in range(5):
        txn = f"wx-race-v0343-{round_no}-{next(SEQ)}"
        with session_scope() as db:
            user, ids, _ = _seed_pair(db, txn)
            user_id = user.id
        outcomes = _run_pair(ids, txn)
        with session_scope() as db:
            rows = db.execute(
                text("SELECT id, status, transaction_id FROM recharge_orders WHERE id IN (:a, :b)"),
                {"a": ids[0], "b": ids[1]},
            ).fetchall()
            paid = [row for row in rows if row[1] == "paid"]
            assert len(paid) <= 1, (round_no, outcomes)
            assert db.get(User, user_id).credits == len(paid) * 10
            ledger = db.scalar(
                select(func.count()).select_from(CreditTransaction)
                .where(CreditTransaction.user_id == user_id)
            )
            assert ledger == len(paid)
            assert sum(1 for row in rows if row[2] == txn) <= 1
