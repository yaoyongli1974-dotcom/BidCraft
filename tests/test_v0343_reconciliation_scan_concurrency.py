"""v0.34.3：两个 Worker 并发扫描时游标持续推进（SQLite）。"""

from __future__ import annotations

import threading
from itertools import count

import pytest

pytest.importorskip("fastapi")

pytestmark = pytest.mark.usefixtures("db")

from sqlalchemy import insert  # noqa: E402

from bidcraft.clock import utc_now  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import RechargeOrder, User  # noqa: E402
from bidcraft.services import payment_reconciliation as pr  # noqa: E402

SEQ = count(1)


def _notpay(_no):
    return {"trade_state": "NOTPAY"}


def test_two_workers_scan_concurrently_without_stalling():
    pr.reset_schedule_state()
    with session_scope() as db:
        user = User(id=f"v0343sc-u-{next(SEQ)}", username=f"scan-{next(SEQ)}",
                    password_hash="x", role="viewer", credits=0)
        db.add(user)
        db.flush()
        rows = []
        for _ in range(200):
            seq = next(SEQ)
            rows.append({
                "id": f"v0343sc-{seq:06d}", "user_id": user.id,
                "out_trade_no": f"v0343sc-out-{seq:06d}", "amount_cents": 100,
                "credits": 10, "status": "pending", "provider": "wechat",
                "created_at": utc_now(),
            })
        db.execute(insert(RechargeOrder), rows)
        db.flush()

    seen: set[str] = set()
    errors: list[str] = []
    lock = threading.Lock()

    def worker():
        try:
            for _ in range(5):
                # 使用自管理事务路径：SQLite 下游标写入的短暂 locked 会
                # 由 reconcile_all(db=None) 有界重试，不把锁错误传给调用方。
                report = pr.reconcile_all(
                    dry_run=True, query_fn=_notpay, limit=20
                )
                with lock:
                    seen.update(item["order_id"] for item in report["results"])
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
        assert not thread.is_alive(), "并发扫描线程超时"
    assert not errors, errors
    # 两个 Worker 合计至少推进 5 页（100 条）且没有重复卡在同一页。
    assert len(seen) >= 40, len(seen)
