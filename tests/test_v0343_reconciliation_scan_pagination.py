"""v0.34.3：keyset 分页游标在相同时间戳与边界上的正确性。"""

from __future__ import annotations

from itertools import count

import pytest

pytest.importorskip("fastapi")

pytestmark = pytest.mark.usefixtures("db")

from sqlalchemy import insert  # noqa: E402

from bidcraft.clock import utc_now  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import RechargeOrder, User  # noqa: E402
from bidcraft.services import payment_reconciliation as pr  # noqa: E402
from bidcraft.services.payment_reconciliation import ReconciliationCursor  # noqa: E402

SEQ = count(1)


def _setup(db, total, created_at):
    user = User(id=f"v0343p-u-{next(SEQ)}", username=f"page-{next(SEQ)}",
                password_hash="x", role="viewer", credits=0)
    db.add(user)
    db.flush()
    rows = []
    for _ in range(total):
        seq = next(SEQ)
        rows.append({
            "id": f"v0343p-{seq:06d}", "user_id": user.id,
            "out_trade_no": f"v0343p-out-{seq:06d}", "amount_cents": 100,
            "credits": 10, "status": "pending", "provider": "wechat",
            "created_at": created_at,
        })
    db.execute(insert(RechargeOrder), rows)
    db.flush()
    return {row["id"] for row in rows}


def _notpay(_no):
    return {"trade_state": "NOTPAY"}


def test_keyset_cursor_does_not_lose_equal_timestamp_rows():
    pr.reset_schedule_state()
    shared = utc_now()
    with session_scope() as db:
        expected = _setup(db, 250, shared)
    seen: set[str] = set()
    with session_scope() as db:
        for _ in range(6):
            seen.update(
                item["order_id"]
                for item in pr.reconcile_all(
                    db, dry_run=True, query_fn=_notpay, limit=50
                )["results"]
            )
        cursor = db.get(ReconciliationCursor, "wechat:0")
        assert cursor is not None
        assert cursor.last_created_at == shared
    assert expected == seen


def test_cursor_wraps_at_end_without_duplicate_within_one_cycle():
    pr.reset_schedule_state()
    with session_scope() as db:
        expected = _setup(db, 100, utc_now())
    seen: set[str] = set()
    with session_scope() as db:
        for _ in range(6):  # 5 页覆盖一轮，第 6 页回卷
            seen.update(
                item["order_id"]
                for item in pr.reconcile_all(
                    db, dry_run=True, query_fn=_notpay, limit=20
                )["results"]
            )
        cursor = db.get(ReconciliationCursor, "wechat:0")
        assert cursor is not None and cursor.cycle >= 1
    assert expected == seen
