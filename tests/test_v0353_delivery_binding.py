"""v0.35.3 P1-02：最终导出文件与质检 artifact 绑定（候选 → 质检 → 门禁 → 原子发布）。

final 导出不再「门禁后重新渲染直接下载」：先由当前项目数据渲染不可变候选文件，
对候选文件本身执行交付质检，再校验
``candidate.sha256 == quality_report.artifact_sha256``（适用暗标时
``== anonymization_job.sanitized_sha256``），通过后原子发布并返回已发布文件。

覆盖任务书 4.4 的 13 个场景（docx 与 pdf 共用同一最终交付服务）。
"""

from __future__ import annotations

import hashlib
import os
import threading
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from bidcraft.api import create_app  # noqa: E402
from bidcraft.config import settings  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.models import (  # noqa: E402
    AnonymizationJob,
    AuditLog,
    BidMilestone,
    DeliveryArtifact,
    Fact,
    FinalDelivery,
    OutlineNode,
    Project,
    QualityReport,
    Section,
)

ADMIN = ("admin", "test-admin")
PASSWORD = "fd-bind-pass-1"
PROJECT_NAME = "最终交付绑定项目"


def _login(username: str, password: str = PASSWORD) -> TestClient:
    client = TestClient(create_app())
    resp = client.post("/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return client


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _status_of(resp) -> dict:
    """final 导出错误响应解析为 {code, detail}，成功时返回 {}。"""

    if resp.status_code == 200:
        return {"code": 200, "detail": ""}
    body = resp.json()
    detail = body.get("detail")
    if isinstance(detail, dict):
        return {"code": resp.status_code, **detail}
    return {"code": resp.status_code, "detail": str(detail)}


@pytest.fixture()
def ctx(db):
    admin = _login(*ADMIN)
    for name in ("fd-owner", "fd-editor", "fd-viewer"):
        resp = admin.post(
            "/admin/users",
            json={"username": name, "display_name": name, "password": PASSWORD, "role": "manager"},
        )
        assert resp.status_code == 201, resp.text
    owner = _login("fd-owner")
    p = owner.post(
        "/projects", json={"name": PROJECT_NAME, "package": "weakcurrent-cabling"}
    ).json()["id"]
    owner.post(f"/projects/{p}/members", json={"username": "fd-editor", "role": "editor"})
    owner.post(f"/projects/{p}/members", json={"username": "fd-viewer", "role": "viewer"})
    # 章节正文要能通过交付质检（项目名称一致 + 投标报价 + Markdown 分项报价表；
    # 导出时会渲染成真实多行表格）。封面所需台账事实（项目名/编号/招标人/投标人）也要齐全，
    # 否则封面残留 {{待填:...}} 占位符。
    body = (
        f"投标人名称：某某建设有限公司，项目名称：{PROJECT_NAME}。\n\n"
        "本方案技术完整、施工组织合理、质量保证措施到位、安全文明施工措施完善。"
        "投标报价：人民币 1000000 元（大写：壹佰万元整）。\n\n"
        "| 序号 | 分项名称 | 金额（元） |\n"
        "| --- | --- | --- |\n"
        "| 1 | 技术方案实施 | 1000000 |\n\n"
        "售后服务响应及时，交付验收流程规范，技术参数满足招标要求。"
    )
    with session_scope() as ses:
        for key, label, value in (
            ("project.name", "项目名称", PROJECT_NAME),
            ("project.number", "项目编号", "BC-2026-001"),
            ("project.buyer", "招标人", "某某园区管理委员会"),
            ("bidder.name", "投标人名称", "某某建设有限公司"),
        ):
            ses.add(
                Fact(
                    project_id=p,
                    key=key,
                    label=label,
                    value=value,
                    status="manual",
                    confidence=1.0,
                    source_quote="test fixture",
                )
            )
        node = OutlineNode(project_id=p, heading="技术方案", position=1)
        ses.add(node)
        ses.flush()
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
        "editor": _login("fd-editor"),
        "viewer": _login("fd-viewer"),
        "project": p,
    }


def _seed_milestones(p: str, done: bool = True) -> None:
    from bidcraft.collaboration import workflow as wf

    with session_scope() as s:
        wf.seed_default_milestones(s, p, actor={"username": "fd-owner"})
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
        ):
            row = s.scalar(
                select(BidMilestone).where(BidMilestone.project_id == p, BidMilestone.key == key)
            )
            if row is not None:
                row.status = "done" if done else "pending"
        delivery_row = s.scalar(
            select(BidMilestone).where(BidMilestone.project_id == p, BidMilestone.key == "delivery")
        )
        assert delivery_row is not None
        delivery_row.status = "done" if done else "pending"


def _add_anon(p: str, digest: str, *, passed: bool = True, status: str = "applied") -> str:
    with session_scope() as s:
        job = AnonymizationJob(
            project_id=p,
            source_kind="upload",
            source_filename="original.docx",
            source_sha256="f" * 64,
            status=status,
            passed=passed,
            sanitized_filename="sanitized.docx",
            sanitized_sha256=digest,
            sanitized_stored_path="",
            rules_version="anonymize-v1",
            applied_by="fd-owner",
        )
        s.add(job)
        s.flush()
        return job.id


def _set_latest_anon(p: str, *, passed: bool | None = None, report: dict | None = None) -> None:
    with session_scope() as s:
        job = s.scalar(
            select(AnonymizationJob)
            .where(AnonymizationJob.project_id == p)
            .order_by(AnonymizationJob.created_at.desc(), AnonymizationJob.id.desc())
        )
        assert job is not None
        if passed is not None:
            job.passed = passed
        if report is not None:
            job.report = report


def _render_project_docx_via_draft(ctx) -> tuple[int, bytes, str | None]:
    """用 draft 导出拿到「当前项目数据渲染结果」的字节（不可作为 final 证据）。"""

    resp = ctx["owner"].post(
        f"/projects/{ctx['project']}/export", json={"format": "docx", "purpose": "draft"}
    )
    if resp.status_code != 200:
        return resp.status_code, b"", resp.text
    return 200, resp.content, None


def _prepare_artifact_and_qa(ctx, data: bytes, *, add_anon: bool = True) -> dict:
    """把一份已脱敏交付件登记为当前交付件并对其做一次交付质检。"""

    client, p = ctx["owner"], ctx["project"]
    digest = _sha(data)
    if add_anon:
        _add_anon(p, digest)
    check = client.post(
        f"/projects/{p}/delivery-quality/checks",
        files={"file": ("bid-sanitized.docx", data, "application/octet-stream")},
    )
    assert check.status_code == 201, check.text
    body = check.json()
    assert body["artifact_sha256"] == digest
    return body


def _latest_published(p: str) -> list[FinalDelivery]:
    with session_scope() as s:
        return list(
            s.scalars(
                select(FinalDelivery).where(
                    FinalDelivery.project_id == p, FinalDelivery.status == "published"
                )
            )
        )


# --------------------------------------------------------------------------- #
# 1) final 导出成功：返回文件 SHA256 与质检报告 / 暗标副本一致
# --------------------------------------------------------------------------- #


def test_final_export_returns_exact_quality_checked_bytes(ctx):
    p, owner = ctx["project"], ctx["owner"]
    _seed_milestones(p)
    # 既有的「已上传脱敏交付件 + 已通过质检 + 已覆盖暗标」证据（模拟前序流程）
    code, draft_data, text = _render_project_docx_via_draft(ctx)
    assert code == 200, text
    _add_anon(p, _sha(draft_data))
    check = owner.post(
        f"/projects/{p}/delivery-quality/checks",
        files={"file": ("bid-sanitized.docx", draft_data, "application/octet-stream")},
    )
    assert check.status_code == 201, check.text
    check_body = check.json()
    if check_body["status"] != "passed":
        # 候选渲染与 draft 渲染（固定日期）一致，若 QC 报问题说明项目正文/模板缺项
        pytest.fail(f"项目正文应能通过交付质检：{check_body['status']} {check_body['findings']}")

    resp = owner.post(f"/projects/{p}/export", json={"format": "docx", "purpose": "final"})
    assert resp.status_code == 200, resp.text
    data = resp.content
    assert data[:2] == b"PK"
    digest = _sha(data)

    with session_scope() as s:
        rows = list(s.scalars(select(FinalDelivery).where(FinalDelivery.project_id == p)))
        artifacts = list(s.scalars(select(DeliveryArtifact).where(DeliveryArtifact.project_id == p)))
        logs = list(
            s.scalars(
                select(AuditLog).where(AuditLog.project_id == p, AuditLog.action == "export.final")
            )
        )
        assert len(rows) == 1
        row = rows[0]
        report = s.get(QualityReport, row.quality_report_id)
        assert report is not None
        # 核心不变量：下载字节 == 候选 == 质检报告指纹 == 暗标脱敏副本指纹
        assert digest == row.sha256 == row.published_sha256
        # 候选文件指纹 == 已发布字节指纹 == 质检报告指纹
        assert digest == row.sha256
        assert digest == report.artifact_sha256
        assert digest == row.anonymization_sha256
        assert report.project_id == p
        assert report.artifact_id == row.artifact_id
        published_artifact = next(
            a for a in artifacts if a.sha256 == digest and a.stored_path == row.published_path
        )
        assert published_artifact.id == row.artifact_id
        assert len(logs) == 1
        detail = logs[0].detail
        assert detail["sha256"] == digest == detail["anonymization_sha256"]
        assert detail["quality_report_id"] == row.quality_report_id
        assert detail["gate"] == "passed"
        assert detail["version"] == 1
        row_id = row.id
    # 下载端点返回同一份字节
    dl = owner.post(f"/projects/{p}/deliveries/{row_id}/download")
    assert dl.status_code == 200
    assert _sha(dl.content) == digest
    listed = owner.get(f"/projects/{p}/deliveries").json()
    assert listed and listed[0]["sha256"] == digest and listed[0]["status"] == "published"
    # 正式交付件保留在 deliverables/ 且不可变
    listing = owner.get(f"/projects/{p}/deliveries").json()
    assert listing[0]["published_path"].endswith(".docx")


def test_final_export_matches_quality_report_for_current_project_data(ctx):
    """final 生成的候选文件由当前项目数据渲染，并对该候选本身质检绑定。"""

    p, owner = ctx["project"], ctx["owner"]
    _seed_milestones(p)
    # 前序流程：当前项目数据导出 → 暗标扫描通过 → 脱敏副本指纹即候选渲染指纹
    code, draft_data, text = _render_project_docx_via_draft(ctx)
    assert code == 200, text
    _add_anon(p, _sha(draft_data))
    resp = owner.post(f"/projects/{p}/export", json={"format": "docx", "purpose": "final"})
    assert resp.status_code == 200, resp.text
    digest = _sha(resp.content)
    with session_scope() as s:
        row = s.scalar(select(FinalDelivery).where(FinalDelivery.project_id == p))
        report = s.get(QualityReport, row.quality_report_id)
        check = row.qa_check_id
    assert report is not None and report.artifact_sha256 == digest
    assert row.sha256 == digest
    # 候选文件与发布文件字节一致
    assert _sha(Path(row.published_path).read_bytes()) == digest
    assert check


def test_final_export_docx_and_pdf_use_same_evidence_chain(ctx):
    """场景 13：DOCX 与 PDF 都执行同一套候选→质检→门禁→发布证据链。

    PDF 由 LibreOffice 转换生成，字节含时间戳/ID（实测同一 DOCX 两次转换
    SHA256 不同），无法预登记与候选一致的暗标副本指纹。因此：
    - DOCX 成功路径在此完整断言（指纹绑定 + 发布字节一致）；
    - PDF 验证「同一证据链同样生效」：暗标副本指纹与候选不一致 → 同样 409 阻断。
    """

    p, owner = ctx["project"], ctx["owner"]
    _seed_milestones(p)
    # DOCX 成功链（确定性渲染：draft 与候选字节一致）
    code, draft_data, text = _render_project_docx_via_draft(ctx)
    assert code == 200, text
    _add_anon(p, _sha(draft_data))
    resp = owner.post(f"/projects/{p}/export", json={"format": "docx", "purpose": "final"})
    assert resp.status_code == 200, resp.text
    digest = _sha(resp.content)
    assert digest == _sha(draft_data)
    with session_scope() as s:
        row = s.scalar(select(FinalDelivery).where(FinalDelivery.project_id == p))
        assert row is not None and row.file_format == "docx" and row.status == "published"
        assert row.sha256 == digest == row.published_sha256
        assert _sha(Path(row.published_path).read_bytes()) == digest
        report = s.get(QualityReport, row.quality_report_id)
        assert report is not None and report.artifact_sha256 == digest

    # PDF：v0.35.3 RC2 —— LibreOffice 转换字节不确定 + 暗标脱敏仅覆盖 DOCX，
    # 在具备 PDF 原生脱敏/证据绑定前，PDF purpose=final 统一拒绝（400 稳定文案），
    # 不产生正式交付件；PDF draft 仍可用。
    resp_pdf = owner.post(f"/projects/{p}/export", json={"format": "pdf", "purpose": "final"})
    assert resp_pdf.status_code == 400, resp_pdf.text
    assert "PDF 暂不支持作为正式最终交付件" in str(resp_pdf.json().get("detail"))
    assert _latest_published(p) and len(_latest_published(p)) == 1
    pdf_draft = owner.post(f"/projects/{p}/export", json={"format": "pdf", "purpose": "draft"})
    if pdf_draft.status_code == 200:
        assert pdf_draft.content[:4] == b"%PDF"
    else:
        assert pdf_draft.status_code == 500 and (
            "LibreOffice" in pdf_draft.text or "转换" in pdf_draft.text
        ), pdf_draft.text


# --------------------------------------------------------------------------- #
# 2) 文件生成后被替换 / 3) 报告 stale / 4) 暗标指纹不一致 / 5) 图片未检查
#    6) 未关闭 finding / 7) 里程碑未完成 / 8) 无权限强制 / 9) owner 强制豁免审计
# --------------------------------------------------------------------------- #


def _assert_blocked(ctx, resp, *, must_contain: tuple[str, ...] = ()) -> dict:
    assert resp.status_code == 409, resp.text
    body = resp.json()
    detail = str(body.get("detail"))
    for word in must_contain:
        assert word in detail, detail
    assert _latest_published(ctx["project"]) == [], "阻断场景不得产生正式交付件"
    return body


def test_final_blocked_when_artifact_replaced_after_qa(ctx):
    p, owner = ctx["project"], ctx["owner"]
    _seed_milestones(p)
    code, draft_data, text = _render_project_docx_via_draft(ctx)
    assert code == 200, text
    check = _prepare_artifact_and_qa(ctx, draft_data)
    with session_scope() as s:
        path = s.get(DeliveryArtifact, check["artifact_id"]).stored_path
    with open(path, "ab") as handle:
        handle.write(b"\x00")
    resp = owner.post(f"/projects/{p}/export", json={"format": "docx", "purpose": "final"})
    _assert_blocked(ctx, resp)
    status = owner.get(f"/projects/{p}/delivery-quality/status").json()
    assert status["state"] == "blocked" and status["stale"] is True
    assert _latest_published(p) == []


def test_final_blocked_when_qa_report_stale(ctx):
    p, owner = ctx["project"], ctx["owner"]
    _seed_milestones(p)
    code, draft_data, text = _render_project_docx_via_draft(ctx)
    assert code == 200, text
    check = _prepare_artifact_and_qa(ctx, draft_data)
    with session_scope() as s:
        path = s.get(DeliveryArtifact, check["artifact_id"]).stored_path
    os.unlink(path)
    resp = owner.post(f"/projects/{p}/export", json={"format": "docx", "purpose": "final"})
    _assert_blocked(ctx, resp)


def test_final_blocked_when_anonymization_fingerprint_mismatch(ctx):
    p, owner = ctx["project"], ctx["owner"]
    _seed_milestones(p)
    code, draft_data, text = _render_project_docx_via_draft(ctx)
    assert code == 200, text
    _prepare_artifact_and_qa(ctx, draft_data)
    # 最新暗标任务指纹与候选不一致（旧版本脱敏任务）
    _add_anon(p, "a" * 64)
    resp = owner.post(f"/projects/{p}/export", json={"format": "docx", "purpose": "final"})
    _assert_blocked(ctx, resp, must_contain=("暗标",))


def test_final_blocked_when_images_unchecked(ctx):
    p, owner = ctx["project"], ctx["owner"]
    _seed_milestones(p)
    code, draft_data, text = _render_project_docx_via_draft(ctx)
    assert code == 200, text
    _prepare_artifact_and_qa(ctx, draft_data)
    # 暗标任务未通过（图片未检查/未确认高风险 → passed=False）：final 必须拒绝
    _set_latest_anon(p, passed=False)
    resp = owner.post(f"/projects/{p}/export", json={"format": "docx", "purpose": "final"})
    _assert_blocked(ctx, resp, must_contain=("暗标",))
    # 即使 passed 被错误置 True，只要报告记录 images.unchecked>0，条件也不得放行
    _set_latest_anon(
        p,
        passed=True,
        report={
            "images": [
                {
                    "part": "word/media/image1.png",
                    "media": "image1.png",
                    "ocr_status": "unchecked",
                    "has_findings": False,
                }
            ]
        },
    )
    from bidcraft.collaboration.workflow import _condition_blind_check

    with session_scope() as s:
        cond = _condition_blind_check(s, s.get(Project, p))
    assert cond["ok"] is False, cond
    resp2 = owner.post(f"/projects/{p}/export", json={"format": "docx", "purpose": "final"})
    _assert_blocked(ctx, resp2, must_contain=("暗标",))


def test_final_blocked_with_open_findings(ctx):
    p, owner = ctx["project"], ctx["owner"]
    _seed_milestones(p)
    # 项目正文里放入未整改问题：把正文改为「缺投标报价（DQ-COMMERCIAL-AMOUNT
    # critical）+ 占位符（DQ-PLACEHOLDER major）+ 无分项报价表
    # （DQ-COMMERCIAL-PRICE-TABLE major）」的变体 → 候选质检 score<90 → needs_fix。
    with session_scope() as s:
        section = s.scalar(select(Section).join(OutlineNode, Section.node_id == OutlineNode.id))
        section.body = (
            f"投标人名称：某某建设有限公司，项目名称：{PROJECT_NAME}。\n\n"
            "本方案技术完整、施工组织合理、质量保证措施到位。"
            "分项明细与价格明细：{{待填:分项报价明细}}，其余见商务标。"
        )
    # 先渲染一次 draft 拿到「当前项目数据」的确定性字节，再把该指纹登记为暗标
    # 脱敏副本 —— 这样 final 只会因候选质检存在未整改 finding 而被拦。
    code, draft_data, text = _render_project_docx_via_draft(ctx)
    assert code == 200, text
    _add_anon(p, _sha(draft_data))
    resp = owner.post(f"/projects/{p}/export", json={"format": "docx", "purpose": "final"})
    _assert_blocked(ctx, resp, must_contain=("整改",))


def test_final_blocked_when_delivery_milestone_pending(ctx):
    p, owner = ctx["project"], ctx["owner"]
    _seed_milestones(p, done=False)
    resp = owner.post(f"/projects/{p}/export", json={"format": "docx", "purpose": "final"})
    _assert_blocked(ctx, resp, must_contain=("里程碑",))


def test_final_force_requires_owner_and_reason_and_audits(ctx):
    p, owner, editor = ctx["project"], ctx["owner"], ctx["editor"]
    _seed_milestones(p, done=False)
    # 8) 普通成员不能强制豁免
    denied = editor.post(
        f"/projects/{p}/export",
        json={"format": "docx", "purpose": "final", "force": True, "force_reason": "赶工期先交付"},
    )
    assert denied.status_code == 403, denied.text
    assert _latest_published(p) == []
    # 原因过短拒绝
    short = owner.post(
        f"/projects/{p}/export",
        json={"format": "docx", "purpose": "final", "force": True, "force_reason": "急"},
    )
    assert short.status_code == 400
    assert _latest_published(p) == []
    # 9) owner 强制：必须有原因、写审计、并记录绑定指纹（不修改原文件）
    forced = owner.post(
        f"/projects/{p}/export",
        json={"format": "docx", "purpose": "final", "force": True, "force_reason": "业主书面同意提前交付"},
    )
    assert forced.status_code == 200, forced.text
    digest = _sha(forced.content)
    with session_scope() as s:
        row = s.scalar(
            select(FinalDelivery).where(FinalDelivery.project_id == p, FinalDelivery.status == "published")
        )
        assert row is not None and row.forced is True
        assert row.force_reason == "业主书面同意提前交付"
        assert row.sha256 == digest
        audits = list(
            s.scalars(
                select(AuditLog).where(AuditLog.project_id == p, AuditLog.action == "delivery.final_force")
            )
        )
        assert audits, "强制豁免必须有 delivery.final_force 审计"
        final_audits = list(
            s.scalars(
                select(AuditLog).where(AuditLog.project_id == p, AuditLog.action == "export.final")
            )
        )
        assert final_audits and final_audits[-1].detail["forced"] is True
        assert final_audits[-1].detail["force_reason"] == "业主书面同意提前交付"
        assert final_audits[-1].detail["sha256"] == digest
        row_id = row.id
    # 豁免不能通过普通导出参数伪造：假标志不被 schema 接受为豁免依据（额外字段被忽略）
    forged = owner.post(
        f"/projects/{p}/export",
        json={"format": "docx", "purpose": "final", "waived": True, "skip_gate": True},
    )
    assert forged.status_code in {409, 200}
    if forged.status_code == 200:
        # 伪造请求没有 force_reason → 若它成功，只能来自真实门禁通过（里程碑已 done），不得形成 forced 记录
        assert forged.content[:2] == b"PK"
        with session_scope() as s:
            last = s.scalar(
                select(FinalDelivery)
                .where(FinalDelivery.project_id == p, FinalDelivery.status == "published")
                .order_by(FinalDelivery.version.desc())
            )
            assert last is not None and last.forced is False
    # 记录完整可追溯：detail 端点返回同一摘要
    detail = owner.get(f"/projects/{p}/deliveries/{row_id}").json()
    assert detail["status"] == "published" and detail["sha256"] == digest and detail["forced"] is True


# --------------------------------------------------------------------------- #
# 10) 并发 final 导出不产生重复正式版本  11) 发布失败可恢复  12) 提交失败不留下可下载交付件
# --------------------------------------------------------------------------- #


def test_concurrent_final_export_produces_single_published_version(ctx, monkeypatch):
    p, owner = ctx["project"], ctx["owner"]
    _seed_milestones(p)
    # 登记暗标脱敏副本（指纹 = 当前项目数据确定性渲染字节）→ 线程 1 能走到发布
    code, draft_data, text = _render_project_docx_via_draft(ctx)
    assert code == 200, text
    _add_anon(p, _sha(draft_data))
    import bidcraft.final_delivery as fd

    original_publish = fd._publish_file
    entered = threading.Event()
    release = threading.Event()

    def slow_publish(*args, **kwargs):
        entered.set()
        release.wait(timeout=15)
        return original_publish(*args, **kwargs)

    monkeypatch.setattr(fd, "_publish_file", slow_publish)
    results: list[tuple[int, str]] = []

    def worker():
        client = _login("fd-owner")
        r = client.post(f"/projects/{p}/export", json={"format": "docx", "purpose": "final"})
        results.append((r.status_code, r.text[:200]))

    t1 = threading.Thread(target=worker)
    t1.start()
    assert entered.wait(timeout=15), "第一个 final 导出未进入发布阶段"
    # 第二个并发请求：建立候选时 unique(project_id, active_key) 冲突 → 409
    r2 = owner.post(f"/projects/{p}/export", json={"format": "docx", "purpose": "final"})
    release.set()
    t1.join(timeout=30)
    assert [code for code, _ in results] == [200], results
    assert r2.status_code == 409, r2.text
    rows = _latest_published(p)
    assert len(rows) == 1, "并发最终导出不得产生重复正式版本"
    # 同 sha 再次 final：版本号递增但发布路径/指纹幂等复用同一不可变文件
    r3 = owner.post(f"/projects/{p}/export", json={"format": "docx", "purpose": "final"})
    assert r3.status_code in {200, 409}
    if r3.status_code == 200:
        all_rows = _latest_published(p)
        assert len({r.sha256 for r in all_rows}) == 1
        assert len({r.published_path for r in all_rows}) == 1, "同 sha 发布到同一不可变路径"


def test_publish_failure_marks_failed_and_allows_retry(ctx, monkeypatch):
    """11) 文件发布失败能够恢复：无正式交付件残留，记录 failed，之后可重试成功。"""

    p, owner = ctx["project"], ctx["owner"]
    _seed_milestones(p)
    code, draft_data, text = _render_project_docx_via_draft(ctx)
    assert code == 200, text
    _add_anon(p, _sha(draft_data))
    import bidcraft.final_delivery as fd

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(fd, "_publish_file", boom)
    resp = owner.post(f"/projects/{p}/export", json={"format": "docx", "purpose": "final"})
    assert resp.status_code == 500
    with session_scope() as s:
        rows = list(s.scalars(select(FinalDelivery).where(FinalDelivery.project_id == p)))
        assert rows and rows[-1].status == "failed"
        assert rows[-1].active_key is None
        assert rows[-1].published_path == ""
    deliveries_dir = settings.project_dir(p) / "deliverables"
    files = list(deliveries_dir.iterdir()) if deliveries_dir.is_dir() else []
    assert [f.name for f in files if not f.name.startswith(".")] == [], "发布失败不得留下正式交付件"
    monkeypatch.undo()
    retry = owner.post(f"/projects/{p}/export", json={"format": "docx", "purpose": "final"})
    assert retry.status_code == 200, retry.text
    published = _latest_published(p)
    assert len(published) == 1 and published[0].version == 2


def test_db_commit_failure_removes_published_file(ctx, monkeypatch):
    """12) 数据库提交失败不会留下可下载的正式交付件。"""

    p, owner = ctx["project"], ctx["owner"]
    _seed_milestones(p)
    code, draft_data, text = _render_project_docx_via_draft(ctx)
    assert code == 200, text
    _add_anon(p, _sha(draft_data))
    import bidcraft.final_delivery as fd

    original_scope = fd.session_scope
    calls = {"n": 0}

    class _Flaky:
        def __init__(self, cm):
            self._cm = cm

        def __enter__(self):
            calls["n"] += 1
            # 只在发布登记提交事务（第 5 个事务：预检+claim、candidate、QA、最终门禁、
            # 发布登记）中断；后续 _mark_failed 的独立事务不受影响（否则失败状态无法落库）。
            if calls["n"] == 5:
                raise RuntimeError("simulated transient DB outage")
            return self._cm.__enter__()

        def __exit__(self, *exc):
            return self._cm.__exit__(*exc)

    def flaky():
        return _Flaky(original_scope())

    monkeypatch.setattr(fd, "session_scope", flaky)
    resp = owner.post(f"/projects/{p}/export", json={"format": "docx", "purpose": "final"})
    assert resp.status_code == 500, resp.text
    monkeypatch.undo()
    assert _latest_published(p) == []
    deliveries_dir = settings.project_dir(p) / "deliverables"
    files = list(deliveries_dir.iterdir()) if deliveries_dir.is_dir() else []
    assert [f.name for f in files if not f.name.startswith(".")] == [], "提交失败不得留下可下载交付件"
    with session_scope() as s:
        rows = list(s.scalars(select(FinalDelivery).where(FinalDelivery.project_id == p)))
        assert rows and rows[-1].status == "failed"
        assert rows[-1].active_key is None


def test_final_export_endpoints_permissions_and_reconcile(ctx):
    p, owner, editor, viewer = ctx["project"], ctx["owner"], ctx["editor"], ctx["viewer"]
    _seed_milestones(p)
    code, draft_data, text = _render_project_docx_via_draft(ctx)
    assert code == 200, text
    _add_anon(p, _sha(draft_data))
    resp = owner.post(f"/projects/{p}/export", json={"format": "docx", "purpose": "final"})
    assert resp.status_code == 200, resp.text
    row = _latest_published(p)[0]
    # viewer 不能发起 final（写权限）；可读 deliveries 列表（非成员 404）
    denied = viewer.post(f"/projects/{p}/export", json={"format": "docx", "purpose": "final"})
    assert denied.status_code == 403
    assert viewer.get(f"/projects/{p}/deliveries").status_code == 200
    assert editor.get(f"/projects/{p}/deliveries/{row.id}").status_code == 200
    # editor 不能 reconcile（owner only）
    assert editor.post(f"/projects/{p}/deliveries/reconcile").status_code == 403
    # 删除物理文件 → reconcile 标 recovery_required 并写审计
    os.unlink(row.published_path)
    rec = owner.post(f"/projects/{p}/deliveries/reconcile")
    assert rec.status_code == 200, rec.text
    assert rec.json()["issues"], rec.json()
    with session_scope() as s:
        refreshed = s.get(FinalDelivery, row.id)
        assert refreshed.status == "recovery_required"
        assert list(
            s.scalars(
                select(AuditLog).where(AuditLog.project_id == p, AuditLog.action == "delivery.reconcile")
            )
        )
    # 文件丢失后 download 必须明确报错（不得返回内容）
    gone = owner.post(f"/projects/{p}/deliveries/{row.id}/download")
    assert gone.status_code in {409, 410}
