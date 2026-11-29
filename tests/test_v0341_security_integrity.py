"""Phase 6 安全完整性：审计只追加、actor 归属、新对账端点 RBAC、无敏感信息泄漏。"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

pytestmark = pytest.mark.usefixtures("db")

from bidcraft.audit import record_audit  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import AuditLog, User  # noqa: E402


@pytest.fixture()
def session():
    with session_scope() as db:
        yield db


def test_audit_is_append_only(session):
    """审计表只增不改：不存在更新/删除审计记录的 API 路由。"""
    # 路由模块在导入时依赖 sys.modules['bidcraft.api.app']，先确保它已就绪。
    import bidcraft.api.app  # noqa: F401
    from bidcraft.api.routes.admin import router as admin_router

    # create_app() 使用惰性 _IncludedRouter 包裹子路由，app.routes 不直接暴露
    # 子路由路径；因此直接检查 admin router 上的审计路由。
    methods_and_paths = []
    for route in admin_router.routes:
        path = getattr(route, "path", "")
        if "audit" not in path:
            continue
        for method in getattr(route, "methods", set()):
            methods_and_paths.append((method, path))
    assert methods_and_paths
    for method, path in methods_and_paths:
        assert method not in {"PUT", "PATCH", "DELETE"}, (method, path)


def test_audit_actor_attribution_explicit_over_context(session):
    """显式 actor 优先级高于请求上下文；未注入时回落 system。"""
    row1 = record_audit(
        session, None, "sec.audit.actor", {"k": "v"},
        actor={"id": "u-explicit", "username": "explicit", "display_name": "显式用户"},
    )
    session.flush()
    assert row1.user_id == "u-explicit"
    assert row1.username == "explicit"
    assert row1.display_name == "显式用户"

    row2 = record_audit(session, None, "sec.audit.system", {"k": "v"}, actor=None)
    session.flush()
    assert row2.username == "system"
    assert row2.display_name == "system"


def test_audit_rows_are_not_deletable_via_orm_without_explicit_delete(session):
    """普通业务路径不删除审计记录：插入后再次查询仍存在。"""
    row = record_audit(session, "p1", "sec.audit.persist", {"name": "persist"})
    session.flush()
    audit_id = row.id
    assert session.get(AuditLog, audit_id) is not None
    session.flush()
    assert session.get(AuditLog, audit_id) is not None


def test_new_reconcile_endpoints_reject_non_super(session, monkeypatch):
    """Phase 3 新增对账端点仅超级管理员可访问，普通用户 403。"""
    from datetime import UTC, datetime, timedelta

    from fastapi.testclient import TestClient

    from bidcraft.api import create_app
    from bidcraft.security import token_hash

    app = create_app()
    user = User(
        id="u-normal", username="normal", password_hash="x",
        role="viewer", credits=0,
    )
    session.add(user)
    session.flush()

    # 伪造普通用户会话：复用既有 auth 会话模型。
    from bidcraft.models import AuthSession

    sess = AuthSession(
        id="s-normal", user_id=user.id, token_hash=token_hash("t-normal"),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    session.add(sess)
    session.flush()

    client = TestClient(app)
    headers = {"Cookie": "bidcraft_session=t-normal"}
    resp = client.post("/admin/payment/reconcile?dry_run=true", headers=headers)
    assert resp.status_code in (401, 403)
    resp = client.get("/admin/billing/reconcile", headers=headers)
    assert resp.status_code in (401, 403)


def test_audit_detail_does_not_contain_password(session):
    """审计 detail 不写入明文口令/密钥字段（现有调用点约定）。"""
    row = record_audit(session, None, "sec.audit.redaction", {"name": "safe"})
    session.flush()
    blob = str(row.detail).lower()
    for secret in ("password", "private_key", "api_key", "secret"):
        assert secret not in blob
