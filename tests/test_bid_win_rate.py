"""投标中标率（v0.35.0 P1-05）：口径、空分母与结果登记/审计。

覆盖：

* 中标率严格等于 ``won / (won + lost)``；流标（failed）与废标（cancelled）
  不进入分母；
* 没有任何已登记结果时返回 ``null`` 且 ``measured=False``（绝不伪造 0%）；
* 只有流标/废标时同样 null（分母为 0），有 won 无 lost 时为 1.0；
* 结果登记接口：项目写权限、审计留痕、重复登记更新同一行（每项目唯一）；
* 非法结果值/金额被拒绝（400 / 422），权限不足为 403。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from bidcraft.api import create_app  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import (  # noqa: E402
    AuditLog,
    BidOutcome,
    Project,
    ProjectMember,
    User,
)

PASSWORD = "winrate-pass-1"


def _user(db, username: str) -> User:
    from bidcraft.security import hash_password

    row = User(
        username=username,
        display_name=username,
        password_hash=hash_password(PASSWORD),
        role="manager",
    )
    db.add(row)
    db.flush()
    return row


def _login(username: str, password: str = PASSWORD):
    client = TestClient(create_app())
    response = client.post(
        "/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return client


@pytest.fixture()
def team(db):
    admin = _login("admin", "test-admin")
    for username in ("wr-owner", "wr-editor", "wr-viewer", "wr-outsider"):
        role = "viewer" if username == "wr-viewer" else "manager"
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
    owner = _login("wr-owner")
    enterprise = owner.post("/enterprise", json={"name": "中标率企业"}).json()
    assert owner.post(
        f"/enterprise/{enterprise['id']}/members",
        json={"username": "wr-editor", "role": "member"},
    ).status_code == 201
    assert owner.post(
        f"/enterprise/{enterprise['id']}/members",
        json={"username": "wr-viewer", "role": "member"},
    ).status_code == 201
    owner_id = owner.get("/auth/me").json()["user"]["id"]
    return {
        "admin": admin,
        "owner": owner,
        "editor": _login("wr-editor"),
        "viewer": _login("wr-viewer"),
        "outsider": _login("wr-outsider"),
        "enterprise_id": enterprise["id"],
        "owner_id": owner_id,
    }


def _project(team, name: str = "中标率项目") -> str:
    created = team["owner"].post(
        "/projects", json={"name": name, "package": "weakcurrent-cabling"}
    )
    assert created.status_code == 201, created.text
    project_id = created.json()["id"]
    # 显式关联企业，确保指标把项目计入该企业范围
    with session_scope() as db:
        project = db.get(Project, project_id)
        project.meta = {**(project.meta or {}), "enterprise_id": team["enterprise_id"]}
    return project_id


def _set(client, project_id: str, **payload):
    return client.put(f"/projects/{project_id}/outcome", json=payload)


def _outcomes(client, enterprise_id: str) -> dict:
    response = client.get(f"/enterprise/{enterprise_id}/metrics")
    assert response.status_code == 200, response.text
    return response.json()["outcomes"]


def test_win_rate_is_null_without_recorded_outcomes(team):
    """有项目但没有任何结果登记 → win_rate 为 null，measured=False。"""

    _project(team, "没有结果的项目")
    outcomes = _outcomes(team["owner"], team["enterprise_id"])
    assert outcomes["recorded"] == 0
    assert outcomes["unrecorded"] == 1
    assert outcomes["decided"] == 0
    assert outcomes["win_rate"] is None
    assert outcomes["measured"] is False


def test_win_rate_ignores_failed_and_cancelled_in_denominator(team):
    """分母只含 won+lost；流标/废标单列，不影响中标率。"""

    p1 = _project(team, "中标项目")
    p2 = _project(team, "未中标项目")
    p3 = _project(team, "流标项目")
    p4 = _project(team, "废标项目")
    assert _set(team["owner"], p1, result="won").status_code == 200
    assert _set(team["owner"], p2, result="lost", reason_code="price").status_code == 200
    assert _set(team["owner"], p3, result="failed").status_code == 200
    assert _set(team["owner"], p4, result="cancelled").status_code == 200

    outcomes = _outcomes(team["owner"], team["enterprise_id"])
    assert (outcomes["won"], outcomes["lost"]) == (1, 1)
    assert (outcomes["failed"], outcomes["cancelled"]) == (1, 1)
    assert outcomes["decided"] == 2
    assert outcomes["win_rate"] == 0.5
    assert outcomes["measured"] is True

    # 再加一个中标 → 2/3
    p5 = _project(team, "又一中标项目")
    assert _set(team["owner"], p5, result="won").status_code == 200
    assert _outcomes(team["owner"], team["enterprise_id"])["win_rate"] == 0.6667


def test_win_rate_null_when_only_undecided_results(team):
    """只有流标/废标时分母为 0 → null（不是 0%）。"""

    p1 = _project(team, "只有流标")
    p2 = _project(team, "只有废标")
    assert _set(team["owner"], p1, result="failed").status_code == 200
    assert _set(team["owner"], p2, result="cancelled").status_code == 200

    outcomes = _outcomes(team["owner"], team["enterprise_id"])
    assert outcomes["decided"] == 0
    assert outcomes["win_rate"] is None
    assert outcomes["measured"] is False


def test_win_rate_full_when_all_decided_are_won(team):
    """win=2, lost=0 → 1.0（分母非 0 的真实 100%）。"""

    for name in ("中标一", "中标二"):
        project_id = _project(team, name)
        assert _set(team["owner"], project_id, result="won").status_code == 200
    outcomes = _outcomes(team["owner"], team["enterprise_id"])
    assert outcomes["decided"] == 2
    assert outcomes["win_rate"] == 1.0


def test_outcome_record_permission_and_audit(team):
    """写权限（owner/editor 可写，viewer 403，局外人 404）与审计留痕。"""

    project_id = _project(team, "权限项目")

    created = _set(
        team["owner"],
        project_id,
        result="won",
        contract_amount=880000,
        note="已签合同",
    )
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["created"] is True
    assert body["outcome"]["result"] == "won"
    assert body["outcome"]["contract_amount"] == 880000.0
    assert body["outcome"]["recorded_by"] == "wr-owner"
    assert body["outcome"]["recorded_at"]

    # 项目成员 editor 可登记；重复登记更新同一行（每项目唯一）
    with session_scope() as db:
        editor_id = db.scalar(select(User.id).where(User.username == "wr-editor"))
        db.add(ProjectMember(project_id=project_id, user_id=editor_id, role="editor"))
    updated = _set(team["editor"], project_id, result="lost", reason_code="technical")
    assert updated.status_code == 200, updated.text
    assert updated.json()["created"] is False
    assert updated.json()["outcome"]["result"] == "lost"
    assert updated.json()["outcome"]["recorded_by"] == "wr-editor"
    with session_scope() as db:
        rows = list(db.scalars(select(BidOutcome).where(BidOutcome.project_id == project_id)))
        assert len(rows) == 1
        actions = [
            row.action
            for row in db.scalars(
                select(AuditLog)
                .where(AuditLog.project_id == project_id)
                .order_by(AuditLog.id)
            )
        ]
    assert actions.count("project.outcome_set") == 2

    # viewer（只读成员）与局外人
    denied = _set(team["viewer"], project_id, result="won")
    assert denied.status_code == 403
    hidden = _set(team["outsider"], project_id, result="won")
    assert hidden.status_code == 404


def test_outcome_rejects_invalid_result_and_amount(team):
    """非法结果值 422（pydantic Literal），非法金额 400 且不落库。"""

    project_id = _project(team, "校验项目")
    bad_result = _set(team["owner"], project_id, result="maybe")
    assert bad_result.status_code == 422
    missing_result = _set(team["owner"], project_id, note="无结果")
    # 首次登记必须给 result → Service 抛 ValueError → 400
    assert missing_result.status_code == 400
    negative = _set(team["owner"], project_id, result="won", contract_amount=-1)
    assert negative.status_code == 400
    with session_scope() as db:
        assert db.scalar(select(BidOutcome).where(BidOutcome.project_id == project_id)) is None


def test_outcome_delete_requires_write_and_audits(team):
    """删除结果需要写权限并写审计；无结果时 404。"""

    project_id = _project(team, "删除结果项目")
    assert _set(team["owner"], project_id, result="won").status_code == 200
    assert team["viewer"].delete(f"/projects/{project_id}/outcome").status_code == 403
    deleted = team["owner"].delete(f"/projects/{project_id}/outcome")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted"] is True
    # 再删一次 → 404
    assert team["owner"].delete(f"/projects/{project_id}/outcome").status_code == 404
    with session_scope() as db:
        actions = [
            row.action
            for row in db.scalars(
                select(AuditLog).where(AuditLog.project_id == project_id)
            )
        ]
    assert "project.outcome_delete" in actions


def test_outcome_get_returns_null_until_recorded(team):
    """读取接口在未登记时返回 null，登记后返回真实行（不推断）。"""

    project_id = _project(team, "读取项目")
    response = team["owner"].get(f"/projects/{project_id}/outcome")
    assert response.status_code == 200
    assert response.json() == {"project_id": project_id, "outcome": None}
    assert _set(team["owner"], project_id, result="won").status_code == 200
    body = team["owner"].get(f"/projects/{project_id}/outcome").json()
    assert body["outcome"]["result"] == "won"
    assert body["outcome"]["result_label"] == "中标"
