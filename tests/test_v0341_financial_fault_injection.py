"""v0.34.1 Phase 1：资金安全 / 账务故障注入。

验证「条件抢占成功之后的写入失败」不会留下部分入账，且失败可被安全重试；
以及重复交易号通过 API 返回业务错误而非 HTTP 500。

用法：全部使用真实 Session + 真实 SQLAlchemy 条件 UPDATE，仅注入故障点；
不 mock 数据库 fencing，也不使用 Python 锁替代数据库裁决。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import event, func, select  # noqa: E402

from bidcraft import billing, jobqueue, wechatpay  # noqa: E402
from bidcraft.api import create_app  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import (  # noqa: E402
    AuditLog,
    CreditTransaction,
    Job,
    PendingCharge,
    RechargeOrder,
    User,
    utcnow,
)

pytestmark = pytest.mark.usefixtures("db")

NOTIFY_PATH = "/billing/wechat/notify"
MCH_ID = "1900000001"
APP_ID = "wx-test-appid"


# --------------------------------------------------------------------------- helpers


def _user(db, username: str, *, credits: int = 0) -> User:
    row = User(
        username=username,
        password_hash="x",
        role="manager",
        is_external=True,
        credits=0,
    )
    db.add(row)
    db.flush()
    if credits:
        billing.add_credits(db, row.id, credits, kind="admin", note="seed")
    return row


def _order(
    db,
    user_id: str,
    *,
    out_trade_no: str = "V0341-TX-1",
    credits: int = 10,
    amount: int = 990,
    provider: str = "wechat",
) -> RechargeOrder:
    order = billing.create_order(
        db,
        user_id,
        {"id": "atomic-pack", "credits": credits, "amount_cents": amount},
        provider=provider,
    )
    order.out_trade_no = out_trade_no
    db.flush()
    return order


def _vip_order(db, user_id: str, *, out_trade_no: str = "V0341-VIP-1") -> RechargeOrder:
    order = billing.create_vip_order(
        db,
        user_id,
        {"id": "vip-month", "days": 30, "amount_cents": 3000},
        provider="wechat",
    )
    order.out_trade_no = out_trade_no
    db.flush()
    return order


def _balance(user_id: str) -> int:
    with session_scope() as db:
        return int(db.get(User, user_id).credits or 0)


def _ledger_count(user_id: str, *, kind: str = "recharge") -> int:
    with session_scope() as db:
        return int(
            db.scalar(
                select(func.count())
                .select_from(CreditTransaction)
                .where(
                    CreditTransaction.user_id == user_id,
                    CreditTransaction.kind == kind,
                )
            )
            or 0
        )


def _seed_charged_job(db, user: User, *, done: int = 1) -> tuple[Job, str]:
    """已扣 6 点 / 3 章的生成任务 + job:<id> 扣费标记。"""

    now = utcnow()
    job = Job(
        kind="generate",
        status="running",
        project_id="v0341-project",
        claim_token=None,
        attempts=1,
        payload={
            "charged": 6,
            "chapters": 3,
            "user_id": user.id,
            "billing_account_id": user.id,
            "done_steps": [f"chapter:{i}" for i in range(done)],
        },
    )
    db.add(job)
    db.flush()
    marker = PendingCharge(
        user_id=user.id,
        billing_account_id=user.id,
        project_id="v0341-project",
        credits=6,
        chapters=3,
        sections_at_charge=0,
        note=f"job:{job.id}|生成正文",
        status="pending",
        updated_at=now,
    )
    db.add(marker)
    db.flush()
    payload = dict(job.payload or {})
    payload["pending_charge_id"] = marker.id
    job.payload = payload
    db.flush()
    return job, marker.id


def _payload(**overrides):
    data = {
        "out_trade_no": "V0341-NOTIFY-1",
        "transaction_id": "TX-V0341-1",
        "trade_state": "SUCCESS",
        "amount": 990,
        "currency": "CNY",
        "mchid": MCH_ID,
        "appid": APP_ID,
        "event_type": "TRANSACTION.SUCCESS",
        "raw": {},
    }
    data.update(overrides)
    return data


def _notify_audit_count(out_trade_no: str) -> int:
    with session_scope() as db:
        return int(
            db.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(
                    AuditLog.action == "billing.payment.notify",
                    AuditLog.detail["out_trade_no"].as_string() == out_trade_no,
                )
            )
            or 0
        )


def _order_state(out_trade_no: str) -> tuple[str, str | None]:
    with session_scope() as db:
        row = db.scalar(
            select(RechargeOrder).where(RechargeOrder.out_trade_no == out_trade_no)
        )
        return str(row.status), str(row.transaction_id or "") or None


# --------------------------------------------------------------------------- T-BILL-001 / 002 / 003


def test_T_BILL_001_ledger_write_failure_rolls_back_order_claim(db, monkeypatch) -> None:
    """下单抢占成功后 CreditTransaction 写入失败：整笔回滚，订单仍 pending。"""

    with session_scope() as session:
        user = _user(session, "t-bill-001")
        order = _order(session, user.id, out_trade_no="TB-001")
        order_id, user_id = order.id, user.id

    def boom(*args, **kwargs):
        raise RuntimeError("injected ledger write failure")

    monkeypatch.setattr(billing, "CreditTransaction", boom)

    with (
        pytest.raises(RuntimeError, match="injected ledger write failure"),
        session_scope() as session,
    ):
        row = session.get(RechargeOrder, order_id)
        billing.mark_paid(session, row, transaction_id="TB1", provider="wechat")

    monkeypatch.undo()
    assert _order_state("TB-001") == ("pending", None)
    assert _balance(user_id) == 0
    assert _ledger_count(user_id) == 0


def test_T_BILL_002_flush_failure_rolls_back_balance_and_order(db, monkeypatch) -> None:
    """add_credits 中 flush 失败：余额 UPDATE 与订单抢占全部回滚，无部分入账。"""

    with session_scope() as session:
        user = _user(session, "t-bill-002")
        order = _order(session, user.id, out_trade_no="TB-002")
        order_id, user_id = order.id, user.id

    def boom(session, flush_context, instances):
        raise RuntimeError("injected flush failure")

    with (
        pytest.raises(RuntimeError, match="injected flush failure"),
        session_scope() as session,
    ):
        row = session.get(RechargeOrder, order_id)
        event.listen(session, "before_flush", boom)
        billing.mark_paid(session, row, transaction_id="TB2", provider="wechat")

    assert _order_state("TB-002") == ("pending", None)
    assert _balance(user_id) == 0
    assert _ledger_count(user_id) == 0


def test_T_BILL_003_vip_expiry_failure_rolls_back_order_claim(db, monkeypatch) -> None:
    """VIP 续期写入失败：订单抢占、VIP 到期、流水三者全部回滚。"""

    with session_scope() as session:
        user = _user(session, "t-bill-003")
        order = _vip_order(session, user.id, out_trade_no="TB-003")
        order_id, user_id = order.id, user.id

    real_utcnow = billing.utcnow
    calls = {"n": 0}

    def flaky_utcnow():
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("injected vip expiry failure")
        return real_utcnow()

    monkeypatch.setattr(billing, "utcnow", flaky_utcnow)

    with (
        pytest.raises(RuntimeError, match="injected vip expiry failure"),
        session_scope() as session,
    ):
        row = session.get(RechargeOrder, order_id)
        billing.mark_paid(session, row, transaction_id="TB3", provider="wechat")

    monkeypatch.undo()
    assert _order_state("TB-003") == ("pending", None)
    assert _balance(user_id) == 0
    assert _ledger_count(user_id, kind="vip") == 0
    with session_scope() as check:
        user = check.get(User, user_id)
        assert user is not None and user.vip_expires_at is None


# --------------------------------------------------------------------------- T-BILL-005


def test_T_BILL_005_duplicate_transaction_id_returns_business_error(db, monkeypatch) -> None:
    """同一微信交易号用于两张订单：回调应返回业务失败而非 HTTP 500，且不重复入账。"""

    client = TestClient(create_app())
    with session_scope() as session:
        admin = session.scalar(select(User).where(User.username == "admin"))
        assert admin is not None
        session.add(
            RechargeOrder(
                user_id=admin.id,
                out_trade_no="TB-005-A",
                amount_cents=990,
                credits=10,
                status="pending",
                provider="wechat",
            )
        )
        session.add(
            RechargeOrder(
                user_id=admin.id,
                out_trade_no="TB-005-B",
                amount_cents=990,
                credits=10,
                status="pending",
                provider="wechat",
            )
        )
    admin_id = session.scalar(select(User.id).where(User.username == "admin"))

    monkeypatch.setattr(
        wechatpay, "parse_notification", lambda headers, body: _payload(out_trade_no="TB-005-A")
    )
    first = client.post(NOTIFY_PATH, json={})
    assert first.status_code == 200, first.text
    assert first.json()["code"] == "SUCCESS"

    monkeypatch.setattr(
        wechatpay, "parse_notification", lambda headers, body: _payload(out_trade_no="TB-005-B")
    )
    second = client.post(NOTIFY_PATH, json={})

    # 必须是业务失败（4xx），不能是 500。
    assert second.status_code in {400, 403, 409}, second.text
    assert second.json()["code"] == "FAIL"
    assert _order_state("TB-005-A") == ("paid", "TX-V0341-1")
    assert _order_state("TB-005-B") == ("pending", None)
    assert _balance(admin_id) == 10
    assert _ledger_count(admin_id) == 1
    assert _notify_audit_count("TB-005-A") == 1
    assert _notify_audit_count("TB-005-B") == 0


# --------------------------------------------------------------------------- T-REFUND-003 / 004


def test_T_REFUND_003_job_refund_failure_releases_claim_for_retry(db, monkeypatch) -> None:
    """任务退款写入失败：释放领取标记且可安全重试，不产生部分退款。"""

    with session_scope() as session:
        user = _user(session, "t-refund-003")
        billing.add_credits(session, user.id, 10, kind="admin", note="seed")
        job, marker_id = _seed_charged_job(session, user)
        job_id, user_id = job.id, user.id

    def boom(*args, **kwargs):
        raise RuntimeError("injected job refund failure")

    monkeypatch.setattr(billing, "refund_chapters", boom)

    with session_scope() as session:
        job = session.get(Job, job_id)
        assert job is not None
        with pytest.raises(RuntimeError, match="injected job refund failure"):
            jobqueue.refund_charged_job(session, job)

    monkeypatch.undo()
    assert _balance(user_id) == 10
    assert _ledger_count(user_id, kind="refund") == 0
    with session_scope() as session:
        job = session.get(Job, job_id)
        assert job is not None and job.refund_claimed is False
        marker = session.get(PendingCharge, marker_id)
        assert marker is not None and marker.status == "pending"

    with session_scope() as session:
        job = session.get(Job, job_id)
        assert job is not None
        refunded = jobqueue.refund_charged_job(session, job)
    assert refunded == 4
    assert _balance(user_id) == 14
    assert _ledger_count(user_id, kind="refund") == 1
    with session_scope() as session:
        marker = session.get(PendingCharge, marker_id)
        # 任务账本赢家负责退款，标记只关闭（cleared）而不重复写退款流水。
        assert marker is not None and marker.status == "cleared"


def test_T_REFUND_004_marker_refund_failure_resets_marker_for_retry(db, monkeypatch) -> None:
    """扣费标记退款写入失败：标记回到 pending、任务领取释放，可安全重试。"""

    with session_scope() as session:
        user = _user(session, "t-refund-004")
        billing.add_credits(session, user.id, 10, kind="admin", note="seed")
        job, marker_id = _seed_charged_job(session, user)
        job_id, user_id = job.id, user.id

    def boom(*args, **kwargs):
        raise RuntimeError("injected marker refund failure")

    monkeypatch.setattr(billing, "refund_chapters", boom)

    with session_scope() as session:
        marker = session.get(PendingCharge, marker_id)
        assert marker is not None
        with pytest.raises(RuntimeError, match="injected marker refund failure"):
            jobqueue.settle_pending_charge(
                session, marker_id, None, "v0341-project", 3, 1
            )

    monkeypatch.undo()
    assert _balance(user_id) == 10
    assert _ledger_count(user_id, kind="refund") == 0
    with session_scope() as session:
        marker = session.get(PendingCharge, marker_id)
        assert marker is not None and marker.status == "pending"
        job = session.get(Job, job_id)
        assert job is not None and not bool(job.refund_claimed)

    with session_scope() as session:
        refunded = jobqueue.settle_pending_charge(
            session, marker_id, None, "v0341-project", 3, 1
        )
    assert refunded == 4
    assert _balance(user_id) == 14
    assert _ledger_count(user_id, kind="refund") == 1
    with session_scope() as session:
        marker = session.get(PendingCharge, marker_id)
        assert marker is not None and marker.status == "refunded"
