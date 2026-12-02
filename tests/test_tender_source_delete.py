"""误传招标文件的删除、台账重建与内容不一致提示。"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("fastapi")

PASSWORD = "source-pass-1"


def _login(username: str = "admin", password: str = "test-admin"):
    from fastapi.testclient import TestClient

    from bidcraft.api import create_app

    client = TestClient(create_app())
    response = client.post("/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return client


def _make_user(admin, username: str):
    response = admin.post(
        "/admin/users",
        json={
            "username": username,
            "display_name": username,
            "password": PASSWORD,
            "role": "manager",
        },
    )
    assert response.status_code == 201, response.text


def _project(client, name: str = "某园区智能化工程（一期）") -> str:
    response = client.post("/projects", json={"name": name, "package": "weakcurrent-cabling"})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _upload(client, project_id: str, path: Path, name: str) -> dict:
    with path.open("rb") as handle:
        response = client.post(
            f"/projects/{project_id}/sources",
            files={"file": (name, handle, "text/plain")},
        )
    assert response.status_code == 200, response.text
    return response.json()


def _stored_path(source_id: str) -> str:
    from bidcraft.db import session_scope
    from bidcraft.models import SourceFile

    with session_scope() as db:
        row = db.get(SourceFile, source_id)
        assert row is not None
        return row.stored_path


def _fact_count(project_id: str, source_id: str | None = None) -> int:
    from sqlalchemy import select

    from bidcraft.db import session_scope
    from bidcraft.models import Fact

    with session_scope() as db:
        query = select(Fact).where(Fact.project_id == project_id)
        if source_id is not None:
            query = query.where(Fact.source_file_id == source_id)
        return len(list(db.scalars(query)))


def test_delete_tender_source_rebuilds_ledger(db, tender_path):
    client = _login()
    project_id = _project(client)
    first = _upload(client, project_id, tender_path, "first.txt")
    assert first["identity_warnings"] == []
    _upload(client, project_id, tender_path, "second.txt")

    sources = client.get(f"/projects/{project_id}/sources").json()
    assert len(sources) == 2
    removed = sources[0]
    removed_path = _stored_path(removed["id"])
    assert _fact_count(project_id, removed["id"]) > 0

    response = client.delete(f"/projects/{project_id}/sources/{removed['id']}")
    assert response.status_code == 200, response.text
    assert response.json()["missing_required"] is not None

    remaining = client.get(f"/projects/{project_id}/sources").json()
    assert [item["id"] for item in remaining] == [sources[1]["id"]]
    assert _fact_count(project_id, removed["id"]) == 0
    assert _fact_count(project_id) > 0  # 剩余招标文件重新解析出台账
    assert not Path(removed_path).exists()

    from sqlalchemy import select

    from bidcraft.db import session_scope
    from bidcraft.models import AuditLog

    with session_scope() as db_session:
        actions = list(
            db_session.scalars(
                select(AuditLog.action).where(
                    AuditLog.project_id == project_id, AuditLog.action == "source.delete"
                )
            )
        )
    assert actions == ["source.delete"]


def test_delete_last_tender_source_clears_ledger(db, tender_path):
    client = _login()
    project_id = _project(client)
    _upload(client, project_id, tender_path, "tender.txt")
    source_id = client.get(f"/projects/{project_id}/sources").json()[0]["id"]

    response = client.delete(f"/projects/{project_id}/sources/{source_id}")
    assert response.status_code == 200, response.text
    assert client.get(f"/projects/{project_id}/sources").json() == []
    assert _fact_count(project_id) == 0


def test_delete_source_requires_write_role(db, tender_path):
    admin = _login()
    _make_user(admin, "src-viewer")
    project_id = _project(admin)
    _upload(admin, project_id, tender_path, "tender.txt")
    source_id = admin.get(f"/projects/{project_id}/sources").json()[0]["id"]
    assert (
        admin.post(
            f"/projects/{project_id}/members",
            json={"username": "src-viewer", "role": "viewer"},
        ).status_code
        == 201
    )

    viewer = _login("src-viewer", PASSWORD)
    assert viewer.delete(f"/projects/{project_id}/sources/{source_id}").status_code == 403
    assert len(admin.get(f"/projects/{project_id}/sources").json()) == 1


def test_delete_source_is_scoped_to_project(db, tender_path):
    client = _login()
    first_project = _project(client, "项目甲")
    second_project = _project(client, "项目乙")
    _upload(client, first_project, tender_path, "tender.txt")
    source_id = client.get(f"/projects/{first_project}/sources").json()[0]["id"]

    assert client.delete(f"/projects/{second_project}/sources/{source_id}").status_code == 404
    assert len(client.get(f"/projects/{first_project}/sources").json()) == 1


def test_upload_warns_on_identity_mismatch(db, tender_path, tmp_path):
    client = _login()
    wrong_name_project = _project(client, "另一个完全不同的项目")
    result = _upload(client, wrong_name_project, tender_path, "tender.txt")
    assert any("项目名称" in item for item in result["identity_warnings"])

    matching_project = _project(client)
    result = _upload(client, matching_project, tender_path, "tender.txt")
    assert result["identity_warnings"] == []

    # 第二份文件编号变了：与上一次解析写回的编号基线不一致，也要提示。
    changed = tmp_path / "changed.txt"
    changed.write_text(
        tender_path.read_text(encoding="utf-8").replace("ZB-2026-0412", "OTHER-9999"),
        encoding="utf-8",
    )
    result = _upload(client, matching_project, changed, "changed.txt")
    assert any("项目编号" in item for item in result["identity_warnings"])
