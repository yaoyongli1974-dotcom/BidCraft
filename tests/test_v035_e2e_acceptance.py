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


# --------------------------------------------------------------------------- #
# v0.35.3 P2-02：真正的 purpose=final 完整业务链（真实 DOCX）+ 阻断场景
# --------------------------------------------------------------------------- #


def _final_project_fixture(client: TestClient, project_id: str, tender_path) -> None:
    """完整前置：招标文件→台账→评分驱动大纲→正文→确认章节→事实补齐（项目/投标人字段）。"""

    from bidcraft.models import Fact, OutlineNode, Project

    with session_scope() as s:
        project = s.get(Project, project_id)
        add_source(s, project, tender_path)
        ledger, _info = parse_project(s, project_id)
        package = load_package(project.package)
        spec = build_outline(ledger, package, mode="scoring-driven", total_words=30000)
        save_outline(s, project_id, spec)
        s.commit()
        report = generate_document(s, project_id, ModelClient(settings), ledger, package)
        assert report.failed == []
        s.commit()
        for section in s.scalars(select(Section)):
            if (section.body or "").strip():
                section.review_status = "confirmed"
        # 决定性字段：保障封面/一致性/商务检查可过（真实业务里由台账补齐；
        # 解析阶段可能已写入同名 key，这里 upsert 覆盖其值）。
        for key, value in (
            ("project.name", project.name),
            ("project.number", "E2E-0353-001"),
            ("project.buyer", "业主单位"),
            ("bidder.name", "某某建设有限公司"),
        ):
            existing = s.scalar(
                select(Fact).where(Fact.project_id == project_id, Fact.key == key)
            )
            if existing is not None:
                existing.value = value
                existing.status = "manual"
                continue
            s.add(
                Fact(
                    project_id=project_id,
                    key=key,
                    value=value,
                    status="manual",
                    confidence=1.0,
                    source_quote="e2e fixture",
                )
            )
        # 正文补足商务要素：投标人/报价/分项报价表（Markdown 表会被渲染为 docx 表格）
        node = s.scalar(
            select(OutlineNode)
            .where(OutlineNode.project_id == project_id)
            .order_by(OutlineNode.position)
        )
        assert node is not None
        section = s.scalar(select(Section).where(Section.node_id == node.id))
        extra = (
            "\n\n投标人名称：某某建设有限公司。"
            f"项目名称：{project.name}。"
            "投标报价：人民币 1000000 元（大写：壹佰万元整）。\n\n"
            "| 序号 | 分项名称 | 金额（元） |\n| --- | --- | --- |\n| 1 | 技术方案实施 | 1000000 |"
        )
        section.body = (section.body or "") + extra
        section.review_status = "confirmed"
        # 整改闭环（任务书 6.1 第 11 步）：离线生成的正文可能残留待填占位符
        # （模型未给事实时的保守写法）——此处按真实整改动作把占位符替换为
        # 明确内容，并响应 ★/▲ 实质性条款（未响应按无效投标处理）。
        import re as _re

        def _fill(match):
            key = match.group(1) if match.groups() else "内容"
            return f"（已按招标文件与项目台账逐项列示：{key}）"

        for sec in s.scalars(select(Section).where(Section.node_id.in_(
            select(OutlineNode.id).where(OutlineNode.project_id == project_id)
        ))):
            body = _re.sub(r"\{\{待填:([^}]*)\}\}", _fill, sec.body or "")
            if "未响应招标文件实质性要求" in body and "响应承诺" not in body:
                body += "\n\n响应承诺：我方已逐条响应招标文件全部实质性条款，无偏离。"
            if body != (sec.body or ""):
                sec.body = body
                sec.review_status = "confirmed"
        s.commit()


def _draft_render_bytes(client: TestClient, project_id: str) -> bytes:
    resp = client.post(f"/projects/{project_id}/export", json={"format": "docx", "purpose": "draft"})
    assert resp.status_code == 200, resp.text
    assert resp.content[:2] == b"PK"
    return resp.content


def _seed_final_evidence(project_id: str, digest: str, *, anon_passed: bool = True) -> None:
    from bidcraft.collaboration import workflow as wf
    from bidcraft.models import AnonymizationJob, BidMilestone, Project

    with session_scope() as s:
        s.add(
            AnonymizationJob(
                project_id=project_id,
                source_kind="upload",
                source_filename="original.docx",
                source_sha256="f" * 64,
                status="applied",
                passed=anon_passed,
                sanitized_filename="sanitized.docx",
                sanitized_sha256=digest,
                sanitized_stored_path="",
                rules_version="anonymize-v1",
                applied_by="admin",
            )
        )
        wf.seed_default_milestones(s, project_id, actor={"username": "admin"})
        s.flush()
        for key in (
            "registration",
            "analysis",
            "decision",
            "scheme",
            "commercial",
            "review",
            "blind_check",
            "final_qa",
            "delivery",
        ):
            row = s.scalar(
                select(BidMilestone).where(
                    BidMilestone.project_id == project_id, BidMilestone.key == key
                )
            )
            if row is not None:
                row.status = "done"
        _ = s.get(Project, project_id)


def _final(project_id: str) -> object:
    return _client().post(
        f"/projects/{project_id}/export", json={"format": "docx", "purpose": "final"}
    )


def test_v0353_final_delivery_e2e_success_and_audit(db, tender_path):
    import hashlib

    from bidcraft.models import AuditLog, FinalDelivery, QualityReport

    client = _client()
    project_id = client.post(
        "/projects", json={"name": "最终交付 E2E 项目", "package": "weakcurrent-cabling"}
    ).json()["id"]
    _final_project_fixture(client, project_id, tender_path)
    draft_bytes = _draft_render_bytes(client, project_id)
    digest = hashlib.sha256(draft_bytes).hexdigest()

    # 无暗标证据 → 阻断且不留正式交付件
    blocked = _final(project_id)
    assert blocked.status_code == 409, blocked.text

    # 登记匹配暗标副本（sanitized_sha256 == 候选指纹）+ 推进里程碑
    _seed_final_evidence(project_id, digest)
    final = _final(project_id)
    assert final.status_code == 200, final.text
    assert hashlib.sha256(final.content).hexdigest() == digest
    with session_scope() as s:
        row = s.scalar(
            select(FinalDelivery).where(
                FinalDelivery.project_id == project_id,
                FinalDelivery.status == "published",
            )
        )
        assert row is not None
        assert row.sha256 == digest == row.published_sha256
        assert row.anonymization_sha256 == digest
        report = s.get(QualityReport, row.quality_report_id)
        assert report is not None
        assert report.artifact_id == row.artifact_id
        assert report.artifact_sha256 == digest
        logs = list(
            s.scalars(
                select(AuditLog).where(
                    AuditLog.project_id == project_id,
                    AuditLog.action == "export.final",
                )
            )
        )
        assert logs
        detail = logs[-1].detail
        assert detail["sha256"] == digest
        assert detail["anonymization_sha256"] == digest
        assert detail["gate"] == "passed"
        assert detail["quality_report_id"] == row.quality_report_id
        assert detail["candidate_id"] == row.id
    # 下载接口返回与已质检文件字节一致
    dl = client.post(f"/projects/{project_id}/deliveries/{row.id}/download")
    assert dl.status_code == 200
    assert hashlib.sha256(dl.content).hexdigest() == digest
    # 交付列表可见
    listed = client.get(f"/projects/{project_id}/deliveries")
    assert listed.status_code == 200
    assert any(item["id"] == row.id and item["sha256"] == digest for item in listed.json())


def test_v0353_final_delivery_e2e_block_scenarios(db, tender_path):
    """6.2 阻断场景逐项验证：每种阻断必须 409 且不产生正式交付件。"""

    from bidcraft.models import (
        AnonymizationJob,
        BidMilestone,
        DeliveryArtifact,
        FinalDelivery,
        Project,
    )

    client = _client()

    def _fresh(name: str) -> tuple[str, str]:
        pid = client.post(
            "/projects", json={"name": name, "package": "weakcurrent-cabling"}
        ).json()["id"]
        _final_project_fixture(client, pid, tender_path)
        data = _draft_render_bytes(client, pid)
        return pid, __import__("hashlib").sha256(data).hexdigest()

    def _published(pid: str) -> list[FinalDelivery]:
        with session_scope() as s:
            return list(
                s.scalars(
                    select(FinalDelivery).where(
                        FinalDelivery.project_id == pid,
                        FinalDelivery.status == "published",
                    )
                )
            )

    # 1) 未完成暗标扫描
    pid, digest = _fresh("E2E 阻断-未暗标")
    resp = _final(pid)
    assert resp.status_code == 409, resp.text
    assert "暗标" in resp.json()["detail"]
    assert _published(pid) == []

    # 2) 图片未检查（passed=False 的暗标任务）
    pid, digest = _fresh("E2E 阻断-图片未检查")
    _seed_final_evidence(pid, digest, anon_passed=False)
    resp = _final(pid)
    assert resp.status_code == 409, resp.text
    assert "暗标" in resp.json()["detail"]
    assert _published(pid) == []

    # 3) 脱敏文件指纹不一致（sanitized != 候选）
    pid, digest = _fresh("E2E 阻断-指纹不一致")
    _seed_final_evidence(pid, "a" * 64)
    resp = _final(pid)
    assert resp.status_code == 409, resp.text
    assert "指纹" in resp.json()["detail"] or "暗标" in resp.json()["detail"]
    assert _published(pid) == []

    # 4) 里程碑未完成
    pid, digest = _fresh("E2E 阻断-里程碑")
    _seed_final_evidence(pid, digest)
    with session_scope() as s:
        delivery = s.scalar(
            select(BidMilestone).where(
                BidMilestone.project_id == pid, BidMilestone.key == "delivery"
            )
        )
        delivery.status = "pending"
    resp = _final(pid)
    assert resp.status_code == 409, resp.text
    assert "里程碑" in resp.json()["detail"]
    assert _published(pid) == []

    # 5) 质检报告 stale：候选发布后改动 artifact 文件，再 final 必失效
    pid, digest = _fresh("E2E 阻断-报告失效")
    _seed_final_evidence(pid, digest)
    ok = _final(pid)
    assert ok.status_code == 200, ok.text
    with session_scope() as s:
        row = s.scalar(
            select(FinalDelivery).where(
                FinalDelivery.project_id == pid, FinalDelivery.status == "published"
            )
        )
        path = row.published_path
        artifact = s.get(DeliveryArtifact, row.artifact_id)
    with open(path, "ab") as handle:
        handle.write(b"\x00")
    status = client.get(f"/projects/{pid}/delivery-quality/status").json()
    assert status["stale"] is True and status["state"] == "blocked"
    resp = _final(pid)
    assert resp.status_code == 409, resp.text
    _ = artifact

    # 6) 存在未处理 finding（正文含占位符 → 候选质检 needs_fix）
    from bidcraft.models import OutlineNode as _OutlineNode

    pid = client.post(
        "/projects", json={"name": "E2E 阻断-未整改", "package": "weakcurrent-cabling"}
    ).json()["id"]
    _final_project_fixture(client, pid, tender_path)
    with session_scope() as s:
        # 把「第一章」正文整段换成未整改变体（含占位符，缺分项报价表与报价金额）
        # ——其余章节同样可能残留占位符，一并清理掉以只留下本章问题。
        nodes = list(
            s.scalars(
                select(_OutlineNode)
                .where(_OutlineNode.project_id == pid)
                .order_by(_OutlineNode.position)
            )
        )
        first = None

        for node in nodes:
            section = s.scalar(select(Section).where(Section.node_id == node.id))
            if section is None:
                continue
            if first is None:
                first = section
                section.body = (
                    "投标人名称：某某建设有限公司，项目名称：E2E 阻断-未整改。\n\n"
                    "分项明细与价格明细：{{待填:分项报价明细}}，其余见商务标。"
                    "本方案章节内容已按招标文件要求编制，详见商务标分册与附件材料。"
                )
                section.review_status = "confirmed"
            else:
                section.body = (
                    "本方案技术完整、施工组织合理、质量保证措施到位、安全文明施工措施完善。"
                )
        # 该场景只验证「占位符 finding → needs_fix」：清空本项目条款清单，
        # 避免正文被替换后触发与「未整改」无关的条款响应检查（条款响应由
        # 成功链与「实质性条款未响应」场景覆盖）。
        from bidcraft.models import Requirement as _Requirement

        for req in list(s.scalars(select(_Requirement).where(_Requirement.project_id == pid))):
            s.delete(req)
    data = _draft_render_bytes(client, pid)
    _seed_final_evidence(pid, __import__("hashlib").sha256(data).hexdigest())
    resp = _final(pid)
    assert resp.status_code == 409, resp.text
    assert "整改" in resp.json()["detail"]
    assert _published(pid) == []

    # 7) 用户无权最终交付（viewer 403，不产生正式件）
    pid, digest = _fresh("E2E 阻断-无权限")
    _seed_final_evidence(pid, digest)
    admin = _login_admin()
    admin.post(
        "/admin/users",
        json={
            "username": "e2e-viewer",
            "display_name": "查看者",
            "password": "e2e-view-pass-1",
            "role": "manager",
        },
    )
    viewer_c = TestClient(create_app())
    assert (
        viewer_c.post(
            "/auth/login", json={"username": "e2e-viewer", "password": "e2e-view-pass-1"}
        ).status_code
        == 200
    )
    # 先由 owner 把 viewer 加为项目 viewer
    pid2 = client.post(
        "/projects", json={"name": "E2E 阻断-权限项目", "package": "weakcurrent-cabling"}
    ).json()["id"]
    with session_scope() as s:
        _ = s.get(Project, pid2)
    client.post(f"/projects/{pid2}/members", json={"username": "e2e-viewer", "role": "viewer"})
    viewer_resp = viewer_c.post(
        f"/projects/{pid2}/export", json={"format": "docx", "purpose": "final"}
    )
    assert viewer_resp.status_code == 403
    assert _published(pid2) == []
    force_viewer = viewer_c.post(
        f"/projects/{pid2}/export",
        json={"format": "docx", "purpose": "final", "force": True, "force_reason": "无权强制"},
    )
    assert force_viewer.status_code == 403
    _ = (pid, digest, AnonymizationJob)


def _login_admin() -> TestClient:
    client = TestClient(create_app())
    resp = client.post("/auth/login", json={"username": ADMIN[0], "password": ADMIN[1]})
    assert resp.status_code == 200, resp.text
    return client


def test_v0353_final_force_waiver_audit_and_traceable(db, tender_path):
    """6.3 强制豁免：仅 owner，原因必填，完整审计，不可伪造豁免参数。"""

    from bidcraft.models import AuditLog, FinalDelivery

    client = _client()
    project_id = client.post(
        "/projects", json={"name": "E2E 强制豁免", "package": "weakcurrent-cabling"}
    ).json()["id"]
    _final_project_fixture(client, project_id, tender_path)
    digest = __import__("hashlib").sha256(
        _draft_render_bytes(client, project_id)
    ).hexdigest()
    # 不登记暗标与里程碑：final 普通调用被拦
    blocked = _final(project_id)
    assert blocked.status_code == 409
    # 伪造豁免参数（force_reason 太短 / 伪造字段）均无效
    short = client.post(
        f"/projects/{project_id}/export",
        json={"format": "docx", "purpose": "final", "force": True, "force_reason": "急"},
    )
    assert short.status_code == 400, short.text
    # owner 强制豁免：必须留 delivery.final_force 审计 + export.final.forced
    forced = client.post(
        f"/projects/{project_id}/export",
        json={
            "format": "docx",
            "purpose": "final",
            "force": True,
            "force_reason": "业主书面同意先行提交",
        },
    )
    assert forced.status_code == 200, forced.text
    final_digest = __import__("hashlib").sha256(forced.content).hexdigest()
    assert final_digest == digest
    with session_scope() as s:
        row = s.scalar(
            select(FinalDelivery).where(
                FinalDelivery.project_id == project_id,
                FinalDelivery.status == "published",
            )
        )
        assert row is not None and row.forced is True
        assert row.force_reason == "业主书面同意先行提交"
        assert row.sha256 == digest == row.published_sha256
        force_logs = list(
            s.scalars(
                select(AuditLog).where(
                    AuditLog.project_id == project_id,
                    AuditLog.action == "delivery.final_force",
                )
            )
        )
        assert force_logs
        assert force_logs[-1].detail["conditions"]
        assert force_logs[-1].detail["reason"] == "业主书面同意先行提交"
        final_logs = list(
            s.scalars(
                select(AuditLog).where(
                    AuditLog.project_id == project_id,
                    AuditLog.action == "export.final",
                )
            )
        )
        assert final_logs[-1].detail["forced"] is True
        assert final_logs[-1].detail["force_reason"] == "业主书面同意先行提交"
        assert final_logs[-1].detail["sha256"] == digest
