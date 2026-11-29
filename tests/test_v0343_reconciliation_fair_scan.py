"""v0.34.3 Phase 3：大规模订单无饥饿扫描。

验证持久化 keyset 游标逐页推进：10000 条待处理订单、持续增长的新订单、
持续失败的旧订单、相同/空 created_at 场景均能被覆盖。
"""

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


def _user(db):
    user = User(id=f"v0343f-u-{next(SEQ)}", username=f"fair-{next(SEQ)}",
                password_hash="x", role="viewer", credits=0)
    db.add(user)
    db.flush()
    return user


def _bulk(db, user, total, *, created_at=None, prefix="f"):
    rows = []
    for index in range(total):
        seq = next(SEQ)
        rows.append({
            "id": f"v0343f-{prefix}-{seq:06d}",
            "user_id": user.id,
            "out_trade_no": f"v0343f-out-{prefix}-{seq:06d}",
            "amount_cents": 100,
            "credits": 10,
            "status": "pending",
            "provider": "wechat",
            "created_at": created_at if created_at is not None else utc_now(),
        })
    db.execute(insert(RechargeOrder), rows)
    db.flush()
    return rows


def _notpay(_no):
    return {"trade_state": "NOTPAY"}


def test_10000_orders_all_get_scanned_without_starvation():
    pr.reset_schedule_state()
    with session_scope() as db:
        user = _user(db)
        rows = _bulk(db, user, 10_000, prefix="big")
        seen: set[str] = set()
        for _ in range(51):
            report = pr.reconcile_all(db, dry_run=True, query_fn=_notpay, limit=200)
            seen.update(item["order_id"] for item in report["results"])
        expected = {row["id"] for row in rows}
        assert expected.issubset(seen), f"未覆盖 {len(expected - seen)} 条订单"
        cursor = db.get(ReconciliationCursor, "wechat:0")
        assert cursor is not None and cursor.cycle >= 1


def test_new_orders_do_not_starve_old_orders():
    pr.reset_schedule_state()
    with session_scope() as db:
        user = _user(db)
        old = _bulk(db, user, 100, prefix="old")
        old_ids = {row["id"] for row in old}
        seen: set[str] = set()
        for _ in range(5):
            seen.update(
                item["order_id"]
                for item in pr.reconcile_all(
                    db, dry_run=True, query_fn=_notpay, limit=10
                )["results"]
            )
        _bulk(db, user, 50, prefix="new")
        for _ in range(15):
            seen.update(
                item["order_id"]
                for item in pr.reconcile_all(
                    db, dry_run=True, query_fn=_notpay, limit=10
                )["results"]
            )
        assert old_ids.issubset(seen), f"旧订单饥饿 {len(old_ids - seen)} 条"


def test_repeatedly_failing_old_orders_do_not_block_later_orders():
    pr.reset_schedule_state()
    with session_scope() as db:
        user = _user(db)
        rows = _bulk(db, user, 300, prefix="fail")
        failing_numbers = {row["out_trade_no"] for row in rows[:100]}
        seen: set[str] = set()

        def query(no):
            if no in failing_numbers:
                raise TimeoutError("provider down")
            return {"trade_state": "NOTPAY"}

        for _ in range(8):
            report = pr.reconcile_all(db, dry_run=True, query_fn=query, limit=50)
            seen.update(item["order_id"] for item in report["results"])
        late_orders = {row["id"] for row in rows[100:]}
        # 失败订单进入退避后，游标继续推进并覆盖后续订单。
        assert bool(seen & late_orders), "失败订单阻塞了后续订单"


def test_same_and_null_created_at_are_scanned():
    pr.reset_schedule_state()
    with session_scope() as db:
        user = _user(db)
        shared = utc_now()
        rows = _bulk(db, user, 300, created_at=shared, prefix="same")
        nulls = _bulk(db, user, 50, created_at=None, prefix="null")
        seen: set[str] = set()
        for _ in range(8):
            seen.update(
                item["order_id"]
                for item in pr.reconcile_all(
                    db, dry_run=True, query_fn=_notpay, limit=50
                )["results"]
            )
        expected = {row["id"] for row in rows + nulls}
        assert expected.issubset(seen), f"相同/空 created_at 漏扫 {len(expected - seen)} 条"


def test_cursor_persists_across_sessions():
    pr.reset_schedule_state()
    with session_scope() as db:
        user = _user(db)
        _bulk(db, user, 60, prefix="persist")
    with session_scope() as db:
        first = pr.reconcile_all(db, dry_run=True, query_fn=_notpay, limit=20)
        first_ids = {item["order_id"] for item in first["results"]}
        assert len(first_ids) == 20
    with session_scope() as db:
        cursor = db.get(ReconciliationCursor, "wechat:0")
        assert cursor is not None and cursor.last_order_id
        second = pr.reconcile_all(db, dry_run=True, query_fn=_notpay, limit=20)
        second_ids = {item["order_id"] for item in second["results"]}
    assert not (first_ids & second_ids), "跨会话游标未推进，重复扫描同一页"


def test_scan_metrics_are_bounded_and_do_not_use_order_labels():
    pr.reset_schedule_state()
    with session_scope() as db:
        user = _user(db)
        _bulk(db, user, 10, prefix="metric")
        pr.reconcile_all(db, dry_run=True, query_fn=_notpay, limit=5)
        pr.reconcile_all(db, dry_run=True, query_fn=_notpay, limit=5)
    snapshot = pr.observability.snapshot()
    scan_keys = [key for key in snapshot.get("counters", {}) if "reconciliation_scan" in key]
    assert scan_keys, "扫描指标未记录"
    for key in scan_keys:
        assert all(
            token not in key for token in ("order_id", "v0343f-", "wx-")
        ), f"发现高基数标签：{key}"
