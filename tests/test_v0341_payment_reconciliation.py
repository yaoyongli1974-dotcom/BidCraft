"""Phase 3 支付对账 / 账务对账测试（A-F 状态、dry-run、RBAC、只读报告）。"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

pytestmark = pytest.mark.usefixtures("db")


@pytest.fixture()
def session():
    from bidcraft.db import session_scope

    with session_scope() as db:
        yield db

from datetime import UTC, datetime, timedelta  # noqa: E402
from itertools import count  # noqa: E402

from sqlalchemy import text  # noqa: E402

from bidcraft.models import (  # noqa: E402
    CreditTransaction,
    PendingCharge,
    RechargeOrder,
    User,
)
from bidcraft.services import billing_reconciliation, payment_reconciliation  # noqa: E402


def _user(session, username="u1", credits=0):
    user = User(
        id=f"u-{username}", username=username, password_hash="x",
        role="viewer", credits=credits,
    )
    session.add(user)
    session.flush()
    return user


_order_seq = count(1)


def _order(session, user, *, status="pending", amount=100, credits=10, txn=""):
    seq = next(_order_seq)
    order = RechargeOrder(
        id=f"o-{user.username}-{status}-{seq}",
        user_id=user.id,
        out_trade_no=f"out-{user.username}-{status}-{seq}",
        amount_cents=amount,
        credits=credits,
        status=status,
        provider="wechat",
        transaction_id=txn,
    )
    session.add(order)
    session.flush()
    return order


# --------------------------------------------------------------------------- states A-F

def test_state_a_dry_run_does_not_write(session):
    order = _order(session, _user(session))
    result = payment_reconciliation.reconcile_one(
        session, order,
        wechat={"trade_state": "SUCCESS", "transaction_id": "wx-1", "amount": 100, "currency": "CNY"},
        dry_run=True,
    )
    assert result.state == "A" and result.action == "would_mark_paid"
    assert order.status == "pending"
    assert session.query(CreditTransaction).count() == 0


def test_state_a_apply_marks_paid_once_and_audits(session):
    user = _user(session)
    order = _order(session, user)
    wechat = {"trade_state": "SUCCESS", "transaction_id": "wx-1", "amount": 100, "currency": "CNY"}
    first = payment_reconciliation.reconcile_one(session, order, wechat=wechat, dry_run=False)
    assert first.state == "A" and first.action == "marked_paid"
    assert order.status == "paid"
    assert user.credits == 10
    # 重复补单幂等：mark_paid 对已支付订单返回 False，不再入账。
    second = payment_reconciliation.reconcile_one(session, order, wechat=wechat, dry_run=False)
    assert second.state == "B" and second.action == "noop"
    assert user.credits == 10


def test_state_a_amount_mismatch_alerts(session):
    order = _order(session, _user(session))
    result = payment_reconciliation.reconcile_one(
        session, order,
        wechat={"trade_state": "SUCCESS", "transaction_id": "wx-1", "amount": 999, "currency": "CNY"},
        dry_run=False,
    )
    assert result.state == "A" and result.action == "alert"
    assert result.detail["reason"] == "amount_mismatch"
    assert order.status == "pending"


def test_state_b_consistent_and_mismatch(session):
    user = _user(session)
    order = _order(session, user, status="paid", txn="wx-1")
    ok = payment_reconciliation.reconcile_one(
        session, order,
        wechat={"trade_state": "SUCCESS", "transaction_id": "wx-1", "amount": 100, "currency": "CNY"},
    )
    assert ok.state == "B" and ok.action == "noop"
    bad = payment_reconciliation.reconcile_one(
        session, order,
        wechat={"trade_state": "SUCCESS", "transaction_id": "wx-2", "amount": 100, "currency": "CNY"},
    )
    assert bad.state == "B" and bad.action == "alert"
    assert "transaction_id_mismatch" in bad.detail["reason"]


def test_state_c_local_paid_remote_unpaid_alerts(session):
    order = _order(session, _user(session), status="paid", txn="wx-1")
    result = payment_reconciliation.reconcile_one(
        session, order, wechat={"trade_state": "NOTPAY"}
    )
    assert result.state == "C" and result.action == "alert"
    assert result.detail["reason"] == "local_paid_remote_unpaid"


def test_state_d_paying_and_unpaid_are_noop(session):
    for remote_state in ("NOTPAY", "USERPAYING", "ACCEPTPAY", "CLOSED", "PAYERROR"):
        order = _order(session, _user(session, username=f"d-{remote_state}"))
        result = payment_reconciliation.reconcile_one(
            session, order, wechat={"trade_state": remote_state}
        )
        assert result.state == "D" and result.action == "noop"


def test_state_e_remote_not_found_alerts(session):
    order = _order(session, _user(session))
    result = payment_reconciliation.reconcile_one(
        session, order, wechat={"trade_state": "NOTFOUND"}
    )
    assert result.state == "E" and result.action == "alert"


def test_state_f_query_error_is_retry(session, monkeypatch):
    order = _order(session, _user(session))
    from bidcraft import wechatpay

    def boom(_: str):
        raise wechatpay.PaymentError("网络失败")

    monkeypatch.setattr(wechatpay, "query_order", boom)
    result = payment_reconciliation.reconcile_one(session, order)
    assert result.state == "F" and result.action == "retry"
    assert "网络失败" in result.detail["error"]


def test_reconcile_all_counts_states(session):
    user = _user(session)
    pending = _order(session, user)
    paid = _order(session, user, status="paid", txn="wx-x")
    calls = {
        pending.out_trade_no: {"trade_state": "SUCCESS", "transaction_id": "wx-n", "amount": 100, "currency": "CNY"},
        paid.out_trade_no: {"trade_state": "NOTPAY"},
    }
    report = payment_reconciliation.reconcile_all(
        session, dry_run=True, query_fn=lambda no: calls[no]
    )
    assert report["scanned"] == 2
    assert report["counts"]["A"] == 1
    assert report["counts"]["C"] == 1


# --------------------------------------------------------------------------- admin RBAC

def _client():
    from fastapi.testclient import TestClient

    from bidcraft.api import create_app

    return TestClient(create_app())


def test_admin_reconcile_requires_super(session):
    client = _client()
    assert client.post("/admin/payment/reconcile").status_code in (401, 403)
    assert client.get("/admin/billing/reconcile").status_code in (401, 403)


def test_admin_reconcile_super_dry_run(session):
    client = _client()
    resp = client.post("/auth/login", json={"username": "admin", "password": "test-admin"})
    assert resp.status_code == 200
    r = client.post("/admin/payment/reconcile?dry_run=true&limit=5")
    assert r.status_code == 200, r.text
    assert r.json()["dry_run"] is True
    b = client.get("/admin/billing/reconcile")
    assert b.status_code == 200, b.text
    assert "summary" in b.json()


# --------------------------------------------------------------------------- billing reconciliation

def test_billing_reconcile_clean_db_has_no_findings(session):
    _user(session, "clean", credits=0)
    report = billing_reconciliation.reconcile_billing(session)
    assert report["findings"] == []
    assert report["summary"]["severity_counts"]["ERROR"] == 0


def test_billing_reconcile_detects_balance_mismatch(session):
    _user(session, "bad", credits=99)
    report = billing_reconciliation.reconcile_billing(session)
    codes = [f["code"] for f in report["findings"]]
    assert "BALANCE_MISMATCH" in codes
    assert report["summary"]["balance_mismatches"] == 1


def test_billing_reconcile_detects_paid_order_without_credit(session):
    user = _user(session, "paid", credits=0)
    _order(session, user, status="paid", txn="wx-1")
    report = billing_reconciliation.reconcile_billing(session)
    codes = [f["code"] for f in report["findings"]]
    assert "PAID_ORDER_NO_CREDIT" in codes


def test_billing_reconcile_detects_duplicate_transaction_id(session):
    user = _user(session, "dup", credits=0)
    _order(session, user, status="pending", txn="same")
    # 绕过唯一索引（测试专用）：临时删索引后直接 UPDATE，不改生产代码。
    session.execute(text("DROP INDEX IF EXISTS uq_recharge_orders_transaction_id_nonempty"))
    second = _order(session, user, status="pending", txn="tmp")
    session.query(RechargeOrder).filter(RechargeOrder.id == second.id).update(
        {"transaction_id": "same"}
    )
    session.flush()
    report = billing_reconciliation.reconcile_billing(session)
    codes = [f["code"] for f in report["findings"]]
    assert "DUPLICATE_TRANSACTION_ID" in codes
    assert report["summary"]["severity_counts"]["CRITICAL"] >= 1


def test_billing_reconcile_detects_refund_exceeds_charge(session):
    user = _user(session, "rf", credits=0)
    session.add(
        CreditTransaction(
            user_id=user.id, amount=5, kind="refund",
            ref_type="project", ref_id="p1",
        )
    )
    session.flush()
    report = billing_reconciliation.reconcile_billing(session)
    codes = [f["code"] for f in report["findings"]]
    assert "REFUND_EXCEEDS_CHARGE" in codes


def test_billing_reconcile_detects_stale_pending_charge(session):
    user = _user(session, "stale", credits=0)
    marker = PendingCharge(
        id="m1", user_id=user.id, project_id="p1", chapters=3, credits=6,
        status="pending",
        updated_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(days=2),
    )
    session.add(marker)
    session.flush()
    report = billing_reconciliation.reconcile_billing(session, stale_after_seconds=60)
    codes = [f["code"] for f in report["findings"]]
    assert "STALE_PENDING_CHARGE" in codes


def test_billing_reconcile_is_read_only(session):
    user = _user(session, "ro", credits=10)
    before = (user.credits, session.query(CreditTransaction).count())
    billing_reconciliation.reconcile_billing(session)
    after = (user.credits, session.query(CreditTransaction).count())
    assert before == after


def test_render_markdown_contains_severities():
    report = {
        "generated_at": "2026-01-01T00:00:00+00:00",
        "summary": {
            "users": 1, "orders": 1,
            "severity_counts": {"INFO": 0, "WARN": 1, "ERROR": 0, "CRITICAL": 0},
        },
        "findings": [
            {"severity": "WARN", "code": "X", "message": "m", "detail": {"a": 1}}
        ],
    }
    text = billing_reconciliation.render_markdown(report)
    assert "WARN" in text and "X" in text and "a=1" in text
