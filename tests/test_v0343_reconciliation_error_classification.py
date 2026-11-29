"""v0.34.3 Phase 2：数据库异常精确分类。

只有查询证明交易号归属其他订单才判 TRANSACTION_ID_CONFLICT；
其他 IntegrityError / 数据库异常一律 DATABASE_ERROR，日志不泄漏凭据。
"""

from __future__ import annotations

from itertools import count

import pytest

pytest.importorskip("fastapi")

pytestmark = pytest.mark.usefixtures("db")

from sqlalchemy.exc import IntegrityError  # noqa: E402

from bidcraft import billing, wechatpay  # noqa: E402
from bidcraft.clock import utc_now  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import RechargeOrder, User  # noqa: E402
from bidcraft.services import payment_reconciliation as pr  # noqa: E402

SEQ = count(1)


def _seed(db, *, txn=""):
    user = User(id=f"v0343c-u-{next(SEQ)}", username=f"cls-{next(SEQ)}",
                password_hash="x", role="viewer", credits=0)
    db.add(user)
    db.flush()
    order = RechargeOrder(
        id=f"v0343c-o-{next(SEQ)}", user_id=user.id,
        out_trade_no=f"v0343c-out-{next(SEQ)}", amount_cents=100, credits=10,
        status="pending", provider="wechat", transaction_id=txn,
        created_at=utc_now(),
    )
    db.add(order)
    db.flush()
    return user, order


def _wechat(txn="wx-cls"):
    return {"trade_state": "SUCCESS", "transaction_id": txn,
            "amount": 100, "currency": "CNY"}


def _integrity(message):
    return IntegrityError("UPDATE recharge_orders", {}, Exception(message))


def test_real_transaction_conflict_has_owner_evidence():
    with session_scope() as db:
        user, order = _seed(db)
        owner = RechargeOrder(
            id=f"v0343c-o-{next(SEQ)}", user_id=user.id,
            out_trade_no=f"v0343c-out-{next(SEQ)}", amount_cents=100, credits=10,
            status="paid", provider="wechat", transaction_id="wx-owned", created_at=utc_now(),
        )
        db.add(owner)
        db.flush()
        result = pr.reconcile_one(db, order, wechat=_wechat("wx-owned"), dry_run=False)
        assert result.result == "TRANSACTION_ID_CONFLICT"
        assert result.reason_code == "TRANSACTION_ID_CONFLICT"
        assert result.detail["conflict_order_id"] == owner.id
        assert db.get(User, user.id).credits == 0


@pytest.mark.parametrize("message", [
    "UNIQUE constraint failed: users.username",
    "FOREIGN KEY constraint failed",
    "NOT NULL constraint failed: recharge_orders.user_id",
    "CHECK constraint failed: amount_cents >= 0",
    "duplicate key value violates unique constraint uq_other",
])
def test_other_integrity_errors_are_database_error(message):
    with session_scope() as db:
        _, order = _seed(db)
        result = pr.classify_reconciliation_exception(
            db, order, _integrity(message), txn="wx-nobody", batch_id="cls-batch"
        )
        assert result.result == "DATABASE_ERROR"
        assert result.reason_code == "DATABASE_ERROR"
        assert result.error_class == "IntegrityError"
        assert result.retryable is True
        assert result.reconciled_now is False


def test_missing_owner_evidence_never_classifies_conflict():
    with session_scope() as db:
        _, order = _seed(db)
        original = billing.mark_paid

        def boom(*_args, **_kwargs):
            raise _integrity("some other unique constraint")

        try:
            billing.mark_paid = boom
            result = pr.reconcile_one(db, order, wechat=_wechat("wx-no-owner"), dry_run=False)
        finally:
            billing.mark_paid = original
        assert result.result == "DATABASE_ERROR"
        assert "conflict_order_id" not in result.detail


def test_provider_timeout_and_payment_error_are_provider_error():
    with session_scope() as db:
        _, order = _seed(db)
        timeout = pr.classify_reconciliation_exception(
            db, order, TimeoutError("provider timeout"), batch_id="cls"
        )
        provider = pr.classify_reconciliation_exception(
            db, order, wechatpay.PaymentError("gateway unavailable"), batch_id="cls"
        )
        assert timeout.result == provider.result == "PROVIDER_ERROR"
        assert timeout.retryable is provider.retryable is True


@pytest.mark.parametrize("exc, expected", [
    (ValueError("bad amount"), "VALIDATION_ERROR"),
    (TypeError("bad type"), "VALIDATION_ERROR"),
    (KeyError("missing field"), "VALIDATION_ERROR"),
    (RuntimeError("unexpected"), "UNKNOWN_ERROR"),
])
def test_value_and_unknown_errors(exc, expected):
    with session_scope() as db:
        _, order = _seed(db)
        result = pr.classify_reconciliation_exception(db, order, exc, batch_id="cls")
        assert result.result == expected


def test_error_summary_redacts_credentials_and_urls():
    with session_scope() as db:
        _, order = _seed(db)
        exc = RuntimeError(
            "POST https://user:supersecret@example.com/pay Authorization: Bearer abc123 failed"
        )
        result = pr.classify_reconciliation_exception(db, order, exc, batch_id="cls")
        summary = result.detail["error_summary"]
        assert "supersecret" not in summary
        assert "abc123" not in summary
        assert "https://" not in summary


def test_amount_mismatch_is_validation_error_not_success():
    with session_scope() as db:
        _, order = _seed(db)
        result = pr.reconcile_one(
            db, order, wechat=_wechat("wx-amount") | {"amount": 999}, dry_run=False
        )
        assert result.result == "VALIDATION_ERROR"
        assert result.reason_code == "amount_mismatch"
        assert result.reconciled_now is False


def test_commit_verified_field_defaults_false_for_external_session():
    with session_scope() as db:
        _, _order = _seed(db)
        report = pr.reconcile_all(db, dry_run=False, query_fn=lambda no: _wechat(), limit=10)
        assert report["commit_verified"] is False
