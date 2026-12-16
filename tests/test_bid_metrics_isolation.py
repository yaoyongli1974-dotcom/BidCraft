"""企业指标隔离（v0.35.0 P1-05）：跨企业过滤、越权与范围边界。

覆盖：

* 企业 A 的指标只统计 A 范围项目：B 企业成员创建/登记的项目绝不进入 A；
* 局外人（非成员）读指标返回 404（不泄露企业是否存在）；未知企业 404；
* ``meta.enterprise_id`` 显式关联优先：项目 owner 同时属于 A、B 两家企业时，
  显式关联的项目只计入关联企业，不会在另一家被重复统计；
* 结果登记不能跨企业：登记非本企业项目需要项目写权限，否则 404；
* 结果行携带的 ``enterprise_id`` 由服务端按范围派生，不能靠客户端伪造。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from bidcraft.api import create_app  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import BidOutcome, Project  # noqa: E402

PASSWORD = "iso-pass-1"


def _make_user(admin, username: str, role: str = "manager") -> str:
    created = admin.post(
        "/admin/users",
        json={
            "username": username,
            "display_name": username,
            "password": PASSWORD,
            "role": role,
        },
    )
    assert created.status_code == 201, created.text
    return created.json()["id"]


def _login(username: str, password: str = PASSWORD):
    client = TestClient(create_app())
    response = client.post(
        "/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return client


@pytest.fixture()
def world(db):
    """两家企业 + 一位同时属于两家的成员 + 一位局外人。"""

    admin = _login("admin", "test-admin")
    ids = {
        "a_owner": _make_user(admin, "iso-a-owner"),
        "b_owner": _make_user(admin, "iso-b-owner"),
        "both": _make_user(admin, "iso-both"),
        "outsider": _make_user(admin, "iso-outsider"),
    }
    a_owner = _login("iso-a-owner")
    b_owner = _login("iso-b-owner")
    enterprise_a = a_owner.post("/enterprise", json={"name": "隔离企业A"}).json()
    enterprise_b = b_owner.post("/enterprise", json={"name": "隔离企业B"}).json()
    # iso-both 同时加入两家企业（各自 owner 添加）
    assert a_owner.post(
        f"/enterprise/{enterprise_a['id']}/members",
        json={"username": "iso-both", "role": "member"},
    ).status_code == 201
    assert b_owner.post(
        f"/enterprise/{enterprise_b['id']}/members",
        json={"username": "iso-both", "role": "member"},
    ).status_code == 201
    return {
        "admin": admin,
        "a_owner": a_owner,
        "b_owner": b_owner,
        "both": _login("iso-both"),
        "outsider": _login("iso-outsider"),
        "a_id": enterprise_a["id"],
        "b_id": enterprise_b["id"],
        "ids": ids,
    }


def _project(client, name: str, *, enterprise_id: str | None = None,
             owner_meta: bool = True) -> str:
    created = client.post(
        "/projects", json={"name": name, "package": "weakcurrent-cabling"}
    )
    assert created.status_code == 201, created.text
    project_id = created.json()["id"]
    if enterprise_id and owner_meta:
        with session_scope() as db:
            project = db.get(Project, project_id)
            project.meta = {**(project.meta or {}), "enterprise_id": enterprise_id}
    elif enterprise_id is None:
        with session_scope() as db:
            project = db.get(Project, project_id)
            project.meta = {**(project.meta or {}), "enterprise_id": ""}
    return project_id


def _set_outcome(client, project_id: str, result: str, **extra):
    return client.put(
        f"/projects/{project_id}/outcome", json={"result": result, **extra}
    )


def _metrics(client, enterprise_id: str) -> dict:
    response = client.get(f"/enterprise/{enterprise_id}/metrics")
    assert response.status_code == 200, response.text
    return response.json()


def test_enterprise_metrics_are_strictly_isolated(world):
    """A 企业的项目/结果不计入 B，反之亦然。"""

    a_project = _project(world["a_owner"], "A 企业项目", enterprise_id=world["a_id"])
    assert _set_outcome(world["a_owner"], a_project, "won").status_code == 200
    b_project = _project(world["b_owner"], "B 企业项目", enterprise_id=world["b_id"])
    assert _set_outcome(world["b_owner"], b_project, "lost").status_code == 200

    a_metrics = _metrics(world["a_owner"], world["a_id"])
    assert a_metrics["projects"]["total"] == 1
    assert a_metrics["outcomes"]["won"] == 1
    assert a_metrics["outcomes"]["lost"] == 0
    assert a_metrics["outcomes"]["win_rate"] == 1.0

    b_metrics = _metrics(world["b_owner"], world["b_id"])
    assert b_metrics["projects"]["total"] == 1
    assert b_metrics["outcomes"]["lost"] == 1
    assert b_metrics["outcomes"]["won"] == 0
    assert b_metrics["outcomes"]["win_rate"] == 0.0

    # 同时属于两家的成员看到的是各自范围，不会把两家数据混在一起
    both_a = _metrics(world["both"], world["a_id"])
    both_b = _metrics(world["both"], world["b_id"])
    assert both_a["projects"]["total"] == 1
    assert both_b["projects"]["total"] == 1


def test_meta_enterprise_link_overrides_membership(world):
    """显式 meta.enterprise_id 优先：同时属于两家的成员的项目只计入一家。"""

    # iso-both 创建项目并显式关联 A → 只计入 A，不因成员关系串入 B
    shared_project = _project(
        world["both"], "双身份项目", enterprise_id=world["a_id"]
    )
    assert _set_outcome(world["both"], shared_project, "won").status_code == 200

    # 再建一个不显式关联的项目（owner 属于两家 → 只按成员关系无法唯一归属，
    # 这里显式清空 meta 后，两家都会按 owner 成员关系计入，属于文档化口径）
    member_project = _project(
        world["both"], "未显式关联项目", enterprise_id=None
    )
    assert _set_outcome(world["both"], member_project, "lost").status_code == 200

    a_metrics = _metrics(world["a_owner"], world["a_id"])
    # A：1 个显式关联（won）+ 1 个成员关系归属（lost）
    assert a_metrics["projects"]["total"] == 2
    assert a_metrics["outcomes"]["won"] == 1 and a_metrics["outcomes"]["lost"] == 1

    b_metrics = _metrics(world["b_owner"], world["b_id"])
    # B：显式关联 A 的项目绝不出现；只有未显式关联的成员项目
    assert b_metrics["projects"]["total"] == 1
    assert b_metrics["outcomes"]["won"] == 0
    assert b_metrics["outcomes"]["lost"] == 1


def test_outsider_and_unknown_enterprise_get_404(world):
    """非成员读指标 404（不泄露存在性）；未知企业 404；未登录 401。"""

    assert world["outsider"].get(f"/enterprise/{world['a_id']}/metrics").status_code == 404
    assert world["outsider"].get(
        "/enterprise/metrics", params={"enterprise_id": world["a_id"]}
    ).status_code == 404
    assert world["a_owner"].get("/enterprise/no-such-id/metrics").status_code == 404

    anonymous = TestClient(create_app())
    assert anonymous.get(f"/enterprise/{world['a_id']}/metrics").status_code == 401


def test_outcome_cannot_be_recorded_cross_enterprise(world):
    """A 企业的项目对 B 成员不可见：登记结果 404；无法把结果塞进别人企业的指标。"""

    a_project = _project(world["a_owner"], "A 独有项目", enterprise_id=world["a_id"])
    forbidden = _set_outcome(world["b_owner"], a_project, "won")
    assert forbidden.status_code == 404
    # B 的指标没有新增任何结果
    b_metrics = _metrics(world["b_owner"], world["b_id"])
    assert b_metrics["outcomes"]["recorded"] == 0
    assert b_metrics["outcomes"]["win_rate"] is None


def test_outcome_enterprise_id_is_server_derived(world):
    """结果行的 enterprise_id 由服务端按项目范围派生，不接受客户端指定。"""

    project_id = _project(world["a_owner"], "派生企业项目", enterprise_id=world["a_id"])
    # 客户端即便传 enterprise_id 字段也不会被接受（请求模型不含该字段）
    response = world["a_owner"].put(
        f"/projects/{project_id}/outcome",
        json={"result": "won", "enterprise_id": world["b_id"]},
    )
    assert response.status_code == 200, response.text
    with session_scope() as db:
        row = db.scalar(select(BidOutcome).where(BidOutcome.project_id == project_id))
    assert row is not None
    assert row.enterprise_id == world["a_id"]

    # 伪造的 B 企业指标不受影响
    b_metrics = _metrics(world["b_owner"], world["b_id"])
    assert b_metrics["outcomes"]["recorded"] == 0
