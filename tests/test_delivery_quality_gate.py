"""P0-02 导出门禁：交付质检状态机、强制导出与豁免审计、文件变更失效。"""

from __future__ import annotations

import io

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from bidcraft.api import create_app  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import AuditLog, DeliveryArtifact, OutlineNode, Section  # noqa: E402

ADMIN = ("admin", "test-admin")
PASSWORD = "dq-gate-pass-1"


def _login(username: str, password: str = PASSWORD) -> TestClient:
    client = TestClient(create_app())
    resp = client.post("/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return client


def make_docx_bytes(paragraphs: list[str]) -> bytes:
    from docx import Document

    document = Document()
    document.add_heading("第一章 技术方案", level=1)
    for text in paragraphs:
        document.add_paragraph(text)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


@pytest.fixture()
def ctx(db):
    admin = _login(*ADMIN)
    for name in ("dg-owner", "dg-editor", "dg-viewer"):
        resp = admin.post(
            "/admin/users",
            json={"username": name, "display_name": name, "password": PASSWORD, "role": "manager"},
        )
        assert resp.status_code == 201, resp.text
    owner = _login("dg-owner")
    p = owner.post(
        "/projects", json={"name": "交付门禁项目", "package": "weakcurrent-cabling"}
    ).json()["id"]
    owner.post(f"/projects/{p}/members", json={"username": "dg-editor", "role": "editor"})
    owner.post(f"/projects/{p}/members", json={"username": "dg-viewer", "role": "viewer"})
    with session_scope() as ses:
        node = OutlineNode(project_id=p, heading="技术方案", position=1)
        ses.add(node)
        ses.flush()
        body = "本项目技术方案完整，施工组织合理，质量保证措施到位。"
        ses.add(
            Section(
                node_id=node.id,
                body=body,
                status="written",
                words=len(body),
                review_status="confirmed",
            )
        )
    return {
        "owner": owner,
        "editor": _login("dg-editor"),
        "viewer": _login("dg-viewer"),
        "project": p,
    }


def _upload(client: TestClient, project: str, data: bytes):
    return client.post(
        f"/projects/{project}/delivery-quality/checks",
        files={"file": ("bid.docx", data, "application/octet-stream")},
    )


def test_export_unchanged_without_artifact_and_blocked_with_failed_check(ctx):
    p, owner, editor = ctx["project"], ctx["owner"], ctx["editor"]
    # 尚未登记交付件：历史导出行为不变
    baseline = owner.post(f"/projects/{p}/export", json={"format": "docx"})
    assert baseline.status_code == 200, baseline.text
    assert baseline.content[:2] == b"PK"

    check = _upload(owner, p, make_docx_bytes(["占位：{{待填:投标人名称}}"]))
    assert check.status_code == 201
    assert check.json()["status"] in {"needs_fix", "blocked"}

    blocked = owner.post(f"/projects/{p}/export", json={"format": "docx"})
    assert blocked.status_code == 409
    assert "质检" in blocked.json()["detail"] or "交付" in blocked.json()["detail"]

    # 普通成员 force 被拒（owner/admin 权限校验），不产生 force 审计
    forced_editor = editor.post(
        f"/projects/{p}/export",
        json={"format": "docx", "force": True, "force_reason": "赶时间先交付"},
    )
    assert forced_editor.status_code == 403
    with session_scope() as s:
        assert not list(
            s.scalars(select(AuditLog).where(AuditLog.action == "delivery_qa.force"))
        )
    # owner 强制导出必须填写足够长的原因
    short = owner.post(
        f"/projects/{p}/export",
        json={"format": "docx", "force": True, "force_reason": "急"},
    )
    assert short.status_code == 400
    forced = owner.post(
        f"/projects/{p}/export",
        json={"format": "docx", "force": True, "force_reason": "客户书面确认可按现稿交付"},
    )
    assert forced.status_code == 200, forced.text
    with session_scope() as s:
        logs = list(
            s.scalars(select(AuditLog).where(AuditLog.action == "delivery_qa.force"))
        )
    assert len(logs) == 1
    detail = logs[0].detail
    assert detail["artifact_sha256"] == check.json()["artifact_sha256"]
    assert detail["reason"] == "客户书面确认可按现稿交付"
    assert isinstance(detail["overridden_findings"], list)
    assert detail["overridden_findings"], "被越过的 finding 必须逐条留痕"


def test_waiver_permissions_audit_and_stale_invalidation(ctx):
    p, owner, editor = ctx["project"], ctx["owner"], ctx["editor"]
    data = make_docx_bytes(["占位：{{待填:投标人名称}}"])
    check = _upload(owner, p, data)
    assert check.status_code == 201
    check_id = check.json()["id"]
    artifact_id = check.json()["artifact_id"]

    # 普通成员不能豁免
    denied = editor.post(
        f"/projects/{p}/delivery-quality/checks/{check_id}/waive",
        json={"reason": "我认为可以交付"},
    )
    assert denied.status_code == 403
    # 原因过短
    assert (
        owner.post(
            f"/projects/{p}/delivery-quality/checks/{check_id}/waive",
            json={"reason": "ok"},
        ).status_code
        == 400
    )
    # owner 豁免成功，写 waived 行与完整审计
    waived = owner.post(
        f"/projects/{p}/delivery-quality/checks/{check_id}/waive",
        json={"reason": "客户确认保留占位由人工线下补齐"},
    )
    assert waived.status_code == 200, waived.text
    assert waived.json()["waived_by"] == "dg-owner"
    with session_scope() as s:
        logs = list(
            s.scalars(select(AuditLog).where(AuditLog.action == "delivery_qa.waive"))
        )
    assert len(logs) == 1
    assert logs[0].detail["waiver_id"] == waived.json()["id"]
    assert logs[0].detail["artifact_sha256"] == check.json()["artifact_sha256"]
    assert logs[0].detail["overridden_findings"]

    status = owner.get(f"/projects/{p}/delivery-quality/status").json()
    assert status["state"] == "waived"
    exported = owner.post(f"/projects/{p}/export", json={"format": "docx"})
    assert exported.status_code == 200, exported.text

    # 磁盘文件被替换 → 豁免失效、旧报告不再代表新文件
    with session_scope() as s:
        artifact = s.get(DeliveryArtifact, artifact_id)
        path = artifact.stored_path
    with open(path, "wb") as handle:
        handle.write(make_docx_bytes(["内容已被替换的新版本"]))
    blocked = owner.post(f"/projects/{p}/export", json={"format": "docx"})
    assert blocked.status_code == 409
    stale_waive = owner.post(
        f"/projects/{p}/delivery-quality/checks/{check_id}/waive",
        json={"reason": "再豁免一次旧报告"},
    )
    assert stale_waive.status_code == 409
    detail = owner.get(f"/projects/{p}/delivery-quality/checks/{check_id}").json()
    assert detail["stale"] is True
    assert detail["state"] == "blocked"


def test_cross_project_check_isolation(ctx, db):
    p, owner = ctx["project"], ctx["owner"]
    admin = _login(*ADMIN)
    other = owner.post(
        "/projects", json={"name": "另一个门禁项目", "package": "weakcurrent-cabling"}
    ).json()["id"]
    check = _upload(owner, p, make_docx_bytes(["正常内容"]))
    assert check.status_code == 201
    check_id = check.json()["id"]
    # 用另一个项目的 ref 访问该 check → 404
    assert owner.get(f"/projects/{other}/delivery-quality/checks/{check_id}").status_code == 404
    assert (
        owner.post(
            f"/projects/{other}/delivery-quality/checks/{check_id}/waive",
            json={"reason": "跨项目豁免尝试"},
        ).status_code
        == 404
    )
    _ = admin


# --------------------------------------------------------------------------- #
# v0.35.0 RC1：purpose=draft / final 语义分离与四状态一致性
# --------------------------------------------------------------------------- #


def _compliant_docx_bytes() -> bytes:
    """违规点最少、足以通过交付质检的 DOCX 内容。"""
    from docx import Document

    document = Document()
    document.add_heading("第一章 技术方案", level=1)
    document.add_paragraph(
        "投标人名称：某某建设有限公司，项目名称：园区智能化工程（一期）。"
        "本方案技术完整、施工组织合理、质量保证措施到位、安全文明施工措施完善。"
    )
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def test_draft_purpose_allows_export_but_final_requires_delivery_evidence(ctx):
    from bidcraft.db import session_scope as _scope
    from bidcraft.models import AuditLog

    p, owner, editor = ctx["project"], ctx["owner"], ctx["editor"]
    # 未登记交付件：默认（draft）导出与历史一致
    draft = owner.post(f"/projects/{p}/export", json={"format": "docx"})
    assert draft.status_code == 200, draft.text
    # 显式 purpose=final：必须满足交付证据链 → 409
    final_blocked = owner.post(
        f"/projects/{p}/export", json={"format": "docx", "purpose": "final"}
    )
    assert final_blocked.status_code == 409
    detail = final_blocked.json()["detail"]
    assert "最终交付" in detail or "交付" in detail

    # editor 不能用 force 绕过 final 门禁；owner 强制需原因并写 delivery.final_force 审计
    forced_editor = editor.post(
        f"/projects/{p}/export",
        json={"format": "docx", "purpose": "final", "force": True, "force_reason": "赶工期"},
    )
    assert forced_editor.status_code == 403
    short = owner.post(
        f"/projects/{p}/export",
        json={"format": "docx", "purpose": "final", "force": True, "force_reason": "急"},
    )
    assert short.status_code == 400
    forced_owner = owner.post(
        f"/projects/{p}/export",
        json={
            "format": "docx",
            "purpose": "final",
            "force": True,
            "force_reason": "业主书面同意按草稿先行提交",
        },
    )
    assert forced_owner.status_code == 200, forced_owner.text
    with _scope() as s:
        logs = list(
            s.scalars(select(AuditLog).where(AuditLog.action == "delivery.final_force"))
        )
    assert logs, "final 强制导出必须写独立审计"
    assert "conditions" in logs[0].detail and logs[0].detail["reason"]
    # 默认 purpose 的导出审计标注 draft
    with _scope() as s:
        runs = list(s.scalars(select(AuditLog).where(AuditLog.action == "export.run")))
    assert any((row.detail or {}).get("purpose") == "draft" for row in runs)


def test_final_purpose_passes_with_matching_anonymization_qa_and_milestone(ctx):
    from bidcraft.collaboration import workflow as wf
    from bidcraft.config import settings
    from bidcraft.db import session_scope as _scope
    from bidcraft.evaluation.delivery_quality import sha256_file
    from bidcraft.models import (
        AnonymizationJob,
        AuditLog,
        BidMilestone,
        DeliveryArtifact,
        DeliveryQaCheck,
        Project,
        QualityReport,
    )

    p, owner = ctx["project"], ctx["owner"]
    data = _compliant_docx_bytes()
    # 写一份真实交付文件 + artifact + 脱敏任务（与 artifact 指纹一致）+ 已通过质检
    path = settings.project_dir(p) / "output" / "final-delivery.docx"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    digest = sha256_file(path)
    with _scope() as s:
        project = s.get(Project, p)
        assert project is not None
        s.add(
            AnonymizationJob(
                project_id=p,
                source_kind="upload",
                source_filename="original.docx",
                source_sha256="f" * 64,
                status="applied",
                passed=True,
                sanitized_filename="final-sanitized.docx",
                sanitized_sha256=digest,
                sanitized_stored_path=str(path),
                rules_version="anonymize-v1",
                applied_by="dg-owner",
            )
        )
        artifact = DeliveryArtifact(
            project_id=p,
            filename="final-delivery.docx",
            stored_path=str(path),
            sha256=digest,
            size=len(data),
            file_format="docx",
            uploaded_by="dg-owner",
        )
        s.add(artifact)
        s.flush()
        report = QualityReport(
            project_id=p,
            report_version=1,
            overall_score=95.0,
            grade="A",
            verdict="pass",
            dimensions=[],
            summary={"kind": "delivery_qa"},
            risk_summary={"by_level": {}},
            created_by="dg-owner",
            source="delivery",
            artifact_id=artifact.id,
            artifact_sha256=digest,
        )
        s.add(report)
        s.flush()
        s.add(
            DeliveryQaCheck(
                project_id=p,
                artifact_id=artifact.id,
                artifact_sha256=digest,
                status="passed",
                report_type="full",
                report_id=report.id,
                created_by="dg-owner",
            )
        )
        # 里程碑：初始化并把「文件交付」推进到 done（前置条件此刻全部满足）
        wf.seed_default_milestones(s, p, actor={"username": "dg-owner"})
        s.flush()
        # 把前置阶段置 done
        for key in ("registration", "analysis", "decision", "scheme", "commercial", "review", "blind_check", "final_qa"):
            row = s.scalar(
                select(BidMilestone).where(BidMilestone.project_id == p, BidMilestone.key == key)
            )
            if row is not None:
                row.status = "done"
        delivery_row = s.scalar(
            select(BidMilestone).where(BidMilestone.project_id == p, BidMilestone.key == "delivery")
        )
        assert delivery_row is not None
        delivery_row.status = "done"

    final = owner.post(f"/projects/{p}/export", json={"format": "docx", "purpose": "final"})
    assert final.status_code == 200, final.text
    assert final.content[:2] == b"PK"

    # 文件被改一个字节后：final 必须立即 409
    path.write_bytes(data + b"\x00")
    changed = owner.post(f"/projects/{p}/export", json={"format": "docx", "purpose": "final"})
    assert changed.status_code == 409
    status = owner.get(f"/projects/{p}/delivery-quality/status").json()
    assert status["state"] == "blocked"
    assert status["stale"] is True
    # 草稿导出仍可按既有门禁（不受交付质检阻断；项目接入交付质检后仍拦）
    draft_after = owner.post(f"/projects/{p}/export", json={"format": "docx"})
    assert draft_after.status_code == 409  # 已接入交付质检：保持一致状态
    with _scope() as s:
        assert s.scalar(select(AuditLog).where(AuditLog.action == "export.run")) is not None
