"""v0.35.0 业务端到端验收链（真实 DOCX，离线生成）：

招标文件 → 解析 → 评分驱动大纲 → 生成正文 → 导出 DOCX → 独立交付质检 →
整改闭环 → 暗标扫描/确认/生成脱敏副本 → 二次质检 → 人工豁免/最终导出 → 审计。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from bidcraft.api import create_app  # noqa: E402
from bidcraft.config import settings  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.export.docx import export_docx  # noqa: E402
from bidcraft.generation.agent import ModelClient  # noqa: E402
from bidcraft.generation.outline import build_outline, load_outline, save_outline  # noqa: E402
from bidcraft.generation.writer import generate_document  # noqa: E402
from bidcraft.ledger import load_ledger  # noqa: E402
from bidcraft.models import AuditLog, Section  # noqa: E402
from bidcraft.pipeline import add_source, parse_project  # noqa: E402
from bidcraft.rules.loader import load_package  # noqa: E402

ADMIN = ("admin", "test-admin")


def _client() -> TestClient:
    client = TestClient(create_app())
    resp = client.post("/auth/login", json={"username": ADMIN[0], "password": ADMIN[1]})
    assert resp.status_code == 200, resp.text
    return client


def test_v035_business_chain_with_real_docx(db, tender_path):
    client = _client()
    project_id = client.post(
        "/projects", json={"name": "园区智能化工程（一期）", "package": "weakcurrent-cabling"}
    ).json()["id"]
    with session_scope() as s:
        project = s.get(
            __import__("bidcraft.models", fromlist=["Project"]).Project, project_id
        )
        add_source(s, project, tender_path)
        ledger, _info = parse_project(s, project_id)
        package = load_package(project.package)
        # 2) 评分驱动大纲（v0.35 多模式入口之一，复用既有引擎）
        spec = build_outline(ledger, package, mode="scoring-driven", total_words=30000)
        save_outline(s, project_id, spec)
        s.commit()
        # 3) 生成正文（离线 fallback 路径，不依赖模型）
        report = generate_document(s, project_id, ModelClient(settings), ledger, package)
        assert report.failed == []
        assert len(report.written) >= 1
        s.commit()
        # 人工确认所有章节，满足导出章节门禁
        for section in s.scalars(select(Section)):
            if (section.body or "").strip():
                section.review_status = "confirmed"
        s.commit()
        nodes = load_outline(s, project_id)
        assert nodes and all(node["body"] for node in nodes)
        ledger = load_ledger(s, project_id)

    # 4) 用真实导出的 DOCX 作为最终交付文件
    out_path = settings.project_dir(project_id) / "output" / "bid.docx"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    export_docx(out_path, ledger, nodes)
    docx_bytes = out_path.read_bytes()
    assert docx_bytes[:2] == b"PK"

    # 5) 最终交付文件独立质检（解析真实 DOCX 字节流）
    check = client.post(
        f"/projects/{project_id}/delivery-quality/checks",
        files={"file": ("bid.docx", docx_bytes, "application/octet-stream")},
    )
    assert check.status_code == 201, check.text
    check_body = check.json()
    assert check_body["artifact_sha256"]
    assert check_body["report"]["source"] == "delivery"
    assert "report_version" in check_body["report"]

    # 6) 整改闭环：对交付质检 finding 指派、传证据、处置
    findings = check_body["findings"]
    if findings:
        finding_id = findings[0]["id"]
        assign = client.post(
            f"/projects/{project_id}/evaluation/findings/{finding_id}/assignment",
            json={"assignee": "admin", "due_at": "2026-12-31"},
        )
        assert assign.status_code == 200, assign.text
        evidence = client.post(
            f"/projects/{project_id}/evaluation/findings/{finding_id}/evidence",
            files={"file": ("整改说明.txt", b"revised evidence", "text/plain")},
        )
        assert evidence.status_code == 201, evidence.text
        handled = client.patch(
            f"/projects/{project_id}/evaluation/findings/{finding_id}",
            json={"status": "handled", "note": "已整改"},
        )
        assert handled.status_code == 200
        assert handled.json()["status"] == "handled"

    # 7) 暗标扫描：真实 DOCX → 发现敏感信息 → 确认 → 生成脱敏副本
    scan = client.post(
        f"/projects/{project_id}/anonymization/scan",
        files={"file": ("bid.docx", docx_bytes, "application/octet-stream")},
    )
    assert scan.status_code == 201, scan.text
    job = scan.json()
    job_id = job["id"]
    source_sha_before = job["source_sha256"]
    assert source_sha_before
    high_pending = [
        item
        for item in job.get("findings", [])
        if item.get("risk") == "high" and item.get("verdict") == "pending"
    ]
    if high_pending:
        confirm = client.post(
            f"/projects/{project_id}/anonymization/{job_id}/confirm",
            json={
                "verdicts": [
                    {"id": item.get("id") or item.get("finding_id"), "verdict": "confirmed"} for item in high_pending
                ]
            },
        )
        assert confirm.status_code == 200, confirm.text
    applied = client.post(
        f"/projects/{project_id}/anonymization/{job_id}/apply", json={"note": "e2e"}
    )
    assert applied.status_code in {200, 409}, applied.text
    if applied.status_code == 200:
        sanitized = applied.json()
        assert sanitized.get("sanitized_sha256") or sanitized.get("status") == "failed"
    report_md = client.get(
        f"/projects/{project_id}/anonymization/{job_id}/report?format=markdown"
    )
    assert report_md.status_code == 200

    # 8) 二次质检（对脱敏副本再跑独立质检）
    applied_body = applied.json() if applied.status_code == 200 else {}
    sanitized_path = applied_body.get("sanitized_stored_path") or ""
    if sanitized_path and __import__("pathlib").Path(sanitized_path).is_file():
        with open(sanitized_path, "rb") as handle:
            second = client.post(
                f"/projects/{project_id}/delivery-quality/checks",
                files={"file": ("bid-anonymized.docx", handle.read(), "application/octet-stream")},
            )
        assert second.status_code == 201, second.text

    # 9) 最终导出门禁：存在未通过交付质检时被拦；owner(admin) 豁免后导出成功
    blocked = client.post(f"/projects/{project_id}/export", json={"format": "docx"})
    assert blocked.status_code in {200, 409}
    if blocked.status_code == 409:
        status = client.get(f"/projects/{project_id}/delivery-quality/status").json()
        latest = client.get(f"/projects/{project_id}/delivery-quality/checks").json()[0]
        if status.get("state") in {"needs_fix", "blocked"} and latest:
            waive = client.post(
                f"/projects/{project_id}/delivery-quality/checks/{latest['id']}/waive",
                json={"reason": "端到端验收演示：线下确认交付"},
            )
            assert waive.status_code == 200, waive.text
            blocked = client.post(f"/projects/{project_id}/export", json={"format": "docx"})
        assert blocked.status_code == 200, blocked.text
    assert blocked.content[:2] == b"PK"

    # 10) 项目过程质量报告多版本 + 差异
    run1 = client.post(f"/projects/{project_id}/evaluation/run", json={"note": "v1"})
    assert run1.status_code == 201, run1.text
    run2 = client.post(f"/projects/{project_id}/evaluation/run", json={"note": "v2"})
    assert run2.status_code == 201, run2.text
    diff = client.get(
        f"/projects/{project_id}/evaluation/reports/diff",
        params={"from": run1.json()["id"], "to": run2.json()["id"]},
    )
    assert diff.status_code == 200, diff.text
    assert diff.json()["digest"]
    # 历史报告不可变
    assert (
        client.get(f"/projects/{project_id}/evaluation/reports/{run1.json()['id']}")
        .json()["summary"]["note"]
        == "v1"
    )

    # 11) 全过程审计留存
    with session_scope() as s:
        actions = set(s.scalars(select(AuditLog.action).where(AuditLog.project_id == project_id)))
    assert {"quality.run.http", "export.run", "authoring.modes"} & actions or "export.run" in actions
    assert any("anonymization" in action for action in actions)
    assert any("delivery_qa" in action for action in actions), actions
    assert "quality.finding_assign.http" in actions or "quality.finding.http" in actions
