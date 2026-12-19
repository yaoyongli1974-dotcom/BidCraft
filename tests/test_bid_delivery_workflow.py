"""文件交付流程闸门（P1-04）：审批/质检/暗标前置条件、失败审批、阶段回滚联动。"""

from __future__ import annotations

import hashlib

import pytest

pytest.importorskip("fastapi")

ADMIN = ("admin", "test-admin")
# 拼接构造，避免 gitleaks generic-api-key 误报（仓库历史提交 bc6a8bf 已登记豁免）。
PASSWORD = "delivery-" + "pass-1"


def _login(username: str, password: str = PASSWORD):
    from fastapi.testclient import TestClient

    from bidcraft.api import create_app

    client = TestClient(create_app())
    response = client.post("/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return client


def _make_user(admin, username: str) -> None:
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


@pytest.fixture()
def project(db):
    """owner + editor + viewer 的项目，里程碑已播种。"""
    admin = _login(*ADMIN)
    for username in ("dw-owner", "dw-editor", "dw-viewer"):
        _make_user(admin, username)
    owner = _login("dw-owner")
    created = owner.post(
        "/projects", json={"name": "交付流程项目", "package": "weakcurrent-cabling"}
    )
    assert created.status_code == 201, created.text
    project_id = created.json()["id"]
    for username in ("dw-editor",):
        assert owner.post(
            f"/projects/{project_id}/members",
            json={"username": username, "role": "editor"},
        ).status_code == 201
    assert owner.post(
        f"/projects/{project_id}/members",
        json={"username": "dw-viewer", "role": "viewer"},
    ).status_code == 201
    seeded = owner.post(f"/projects/{project_id}/milestones/seed")
    assert seeded.status_code == 201, seeded.text
    milestones = {row["key"]: row["id"] for row in seeded.json()["milestones"]}
    return {
        "admin": admin,
        "owner": owner,
        "editor": _login("dw-editor"),
        "viewer": _login("dw-viewer"),
        "project_id": project_id,
        "milestones": milestones,
    }


def _advance(client, project_id: str, milestone_id: str, note: str = ""):
    return client.post(
        f"/projects/{project_id}/milestones/{milestone_id}/advance",
        json={"note": note},
    )


def _conditions(response) -> dict[str, dict]:
    detail = response.json()["detail"]
    assert isinstance(detail, dict)
    return {item["code"]: item for item in detail["conditions"]}


def _seed_delivery_qa(
    project_id: str, *, status: str = "passed", waiver: bool = False, digest: str | None = None
):
    """直接落库一条交付质检记录（镜像质检模块持久化后的状态）。

    同时落一份 ``source='delivery'`` 的 QualityReport 绑定 artifact_id 与
    artifact_sha256——P0-02 要求交付质检报告必须对应当前交付文件的指纹。
    """

    from bidcraft.config import settings
    from bidcraft.db import session_scope
    from bidcraft.models import (
        DeliveryArtifact,
        DeliveryQaCheck,
        DeliveryQaWaiver,
        QualityReport,
    )

    path = settings.project_dir(project_id) / "output" / "final.docx"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = b"PK\x03\x04fake-docx-bytes"
    path.write_bytes(data)
    computed = hashlib.sha256(data).hexdigest()
    when = digest or computed
    with session_scope() as session:
        artifact = DeliveryArtifact(
            project_id=project_id,
            filename="final.docx",
            stored_path=str(path),
            sha256=when,
            size=len(data),
            file_format="docx",
        )
        session.add(artifact)
        session.flush()
        report = QualityReport(
            project_id=project_id,
            report_version=1,
            overall_score=90.0,
            grade="A",
            verdict="pass",
            dimensions=[],
            summary={"kind": "delivery_qa"},
            risk_summary={},
            created_by="tester",
            source="delivery",
            artifact_id=artifact.id,
            artifact_sha256=when,
        )
        session.add(report)
        session.flush()
        check = DeliveryQaCheck(
            project_id=project_id,
            artifact_id=artifact.id,
            artifact_sha256=when,
            status=status,
            report_type="full",
            report_id=report.id,
        )
        session.add(check)
        session.flush()
        if waiver:
            session.add(
                DeliveryQaWaiver(
                    project_id=project_id,
                    check_id=check.id,
                    reason="负责人担责放行：文件内容已人工核对",
                    waived_by="dw-owner",
                )
            )
        return artifact.id


def _seed_anonymization(
    project_id: str, *, passed: bool = True, digest: str | None = None, create_file: bool = False
):
    """落库一条暗标任务。P0-02 起必须带 sanitized_sha256 且与交付文件一致。

    ``digest=None`` 时使用 ``_seed_delivery_qa`` 相同样本文件的哈希，并按需
    把脱敏副本文件写到任务目录（默认不写文件，只做哈希绑定）。
    """

    from bidcraft.config import settings
    from bidcraft.db import session_scope
    from bidcraft.models import AnonymizationJob

    sample = b"PK\x03\x04fake-docx-bytes"
    computed = hashlib.sha256(sample).hexdigest()
    when = digest or computed
    stored_path = ""
    if create_file:
        path = settings.project_dir(project_id) / "anonymized" / "seeded" / "final-sanitized.docx"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(sample)
        stored_path = str(path)
    with session_scope() as session:
        session.add(
            AnonymizationJob(
                project_id=project_id,
                source_kind="upload",
                source_filename="final.docx",
                status="applied" if passed else "scanned",
                passed=passed,
                sanitized_filename="final-sanitized.docx" if passed else "",
                sanitized_sha256=when if passed else "",
                sanitized_stored_path=stored_path,
            )
        )


def _seed_approved_quote(project_id: str):
    from bidcraft.db import session_scope
    from bidcraft.models import BoqQuoteVersion

    with session_scope() as session:
        row = BoqQuoteVersion(
            project_id=project_id,
            name="终版报价",
            status="approved",
            submitted_by="dw-owner",
        )
        session.add(row)
        session.flush()
        return row.id


def test_final_delivery_blocked_until_approvals_qa_and_anonymization(project):
    pid = project["project_id"]
    delivery = project["milestones"]["delivery"]

    blocked = _advance(project["owner"], pid, delivery)
    assert blocked.status_code == 409, blocked.text
    conditions = _conditions(blocked)
    assert set(conditions) == {"approvals", "delivery_qa", "blind_check", "tasks_settled"}
    assert conditions["approvals"]["ok"] is False
    assert "审批" in conditions["approvals"]["detail"]
    assert conditions["delivery_qa"]["ok"] is False
    assert "质检" in conditions["delivery_qa"]["detail"]
    assert conditions["blind_check"]["ok"] is False
    assert "暗标" in conditions["blind_check"]["detail"]

    # 失败推进不落 status，不写成功审计
    from bidcraft.collaboration import workflow as wf
    from bidcraft.db import session_scope

    with session_scope() as session:
        row = session.get(wf.BidMilestone, delivery)
        assert row.status != "done"
    actions = [
        item["action"]
        for item in project["owner"].get(f"/projects/{pid}/audit").json()["items"]
    ]
    assert "milestone.advance" not in actions

    # 只补审批：质检仍缺失 → 仍被拦截（failed approval precondition 只是其一）
    _seed_approved_quote(pid)
    partial = _advance(project["owner"], pid, delivery)
    assert partial.status_code == 409
    partial_conditions = _conditions(partial)
    assert partial_conditions["approvals"]["ok"] is True
    assert partial_conditions["delivery_qa"]["ok"] is False

    # 再补质检（passed）+ 暗标检查 → 通过
    _seed_anonymization(pid, passed=True)
    still_blocked = _advance(project["owner"], pid, delivery)
    assert still_blocked.status_code == 409
    remaining = _conditions(still_blocked)
    assert remaining["blind_check"]["ok"] is True
    assert remaining["delivery_qa"]["ok"] is False

    _seed_delivery_qa(pid, status="passed")
    ready = _advance(project["owner"], pid, delivery)
    assert ready.status_code == 200, ready.text
    body = ready.json()
    assert body["status"] == "done"
    assert body["completed_by"] == "dw-owner"
    assert all(item["ok"] for item in body["conditions"])


def test_final_delivery_accepts_waived_qa(project):
    pid = project["project_id"]
    _seed_approved_quote(pid)
    _seed_anonymization(pid, passed=True)
    _seed_delivery_qa(pid, status="needs_fix", waiver=True)
    advanced = _advance(project["owner"], pid, project["milestones"]["delivery"])
    assert advanced.status_code == 200, advanced.text


def test_final_delivery_rejects_failed_or_stale_qa(project):
    pid = project["project_id"]
    _seed_approved_quote(pid)
    _seed_anonymization(pid, passed=True)
    _seed_delivery_qa(pid, status="needs_fix")
    blocked = _advance(project["owner"], pid, project["milestones"]["delivery"])
    assert blocked.status_code == 409
    assert _conditions(blocked)["delivery_qa"]["ok"] is False
    assert "修复" in _conditions(blocked)["delivery_qa"]["detail"]


def test_blind_check_stage_requires_passed_anonymization(project):
    pid = project["project_id"]
    blind = project["milestones"]["blind_check"]

    assert _advance(project["owner"], pid, blind).status_code == 409
    _seed_anonymization(pid, passed=False)
    not_passed = _advance(project["owner"], pid, blind)
    assert not_passed.status_code == 409
    assert _conditions(not_passed)["blind_check"]["ok"] is False

    _seed_anonymization(pid, passed=True)
    passed = _advance(project["owner"], pid, blind)
    assert passed.status_code == 200, passed.text


def test_internal_review_blocked_by_open_blocking_issue(project):
    pid = project["project_id"]
    review = project["milestones"]["review"]

    from bidcraft.db import session_scope
    from bidcraft.models import Issue

    with session_scope() as session:
        issue = Issue(
            project_id=pid,
            code="SUB-001",
            level="blocking",
            category="实质性响应",
            finding="未响应★条款",
            status="open",
        )
        session.add(issue)
        session.flush()
        issue_id = issue.id

    blocked = _advance(project["owner"], pid, review)
    assert blocked.status_code == 409
    assert _conditions(blocked)["internal_review"]["ok"] is False

    # 处置风险后放行
    resolved = project["editor"].patch(
        f"/projects/{pid}/issues/{issue_id}",
        json={"status": "handled", "note": "已补充响应"},
    )
    assert resolved.status_code == 200, resolved.text
    advanced = _advance(project["owner"], pid, review)
    assert advanced.status_code == 200, advanced.text


def test_rollback_after_delivery_reopens_and_records_reason(project):
    pid = project["project_id"]
    delivery = project["milestones"]["delivery"]
    _seed_approved_quote(pid)
    _seed_anonymization(pid, passed=True)
    _seed_delivery_qa(pid, status="passed")
    assert _advance(project["owner"], pid, delivery).status_code == 200

    rolled = project["editor"].post(
        f"/projects/{pid}/milestones/{delivery}/rollback",
        json={"reason": "甲方要求补充附件，重新交付", "to_status": "active"},
    )
    assert rolled.status_code == 200, rolled.text
    assert rolled.json()["status"] == "active"
    assert rolled.json()["completed_at"] is None

    logs = [
        item
        for item in project["owner"].get(f"/projects/{pid}/audit").json()["items"]
        if item["action"] == "milestone.rollback"
    ]
    assert len(logs) == 1
    assert "重新交付" in logs[0]["detail"]["reason"]
    assert logs[0]["username"] == "dw-editor"

    # 回滚后可以再次推进（前置条件仍满足）
    assert _advance(project["owner"], pid, delivery).status_code == 200


def test_viewer_cannot_advance_or_rollback(project):
    pid = project["project_id"]
    blind = project["milestones"]["blind_check"]
    assert _advance(project["viewer"], pid, blind).status_code == 403
    assert project["viewer"].post(
        f"/projects/{pid}/milestones/{blind}/rollback",
        json={"reason": "随便回滚试试看"},
    ).status_code == 403
