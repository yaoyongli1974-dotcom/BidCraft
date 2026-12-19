"""企业经营数据分析（v0.35.0 P1-05）：真实数据口径与分布拆分。

覆盖：

* 空企业：全部指标为 null / 空序列 + ``measured`` 标记，绝不伪造 0%；
* 项目统计（total / compiled / delivered）与结果统计（won/lost/failed/cancelled）
  全部来自真实业务行（大纲正文、Delivery/交付件、BidOutcome）；
* 未登记结果的项目计入 ``outcomes.unrecorded``，绝不推断为中标或未中标；
* 分布拆分 by_industry / by_project_type / by_region / by_customer / by_month；
* 效率指标：编制时长、生成耗时（ai_usage 优先 / 任务墙钟回退）、finding
  整改时长、人工修订（只认 change_type='edit'）、企业资产复用率。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from bidcraft.api import create_app  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.enterprise import assets  # noqa: E402
from bidcraft.models import (  # noqa: E402
    BidOutcome,
    Delivery,
    Job,
    JobEvent,
    KbChunk,
    KbDocument,
    KnowledgeBase,
    OutlineNode,
    Project,
    QualityFinding,
    QualityReport,
    Section,
    SectionRevision,
    User,
)

PASSWORD = "metrics-pass-1"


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
    for username in ("met-owner", "met-member", "met-outsider"):
        created = admin.post(
            "/admin/users",
            json={
                "username": username,
                "display_name": username,
                "password": PASSWORD,
                "role": "manager",
            },
        )
        assert created.status_code == 201, created.text
    owner = _login("met-owner")
    enterprise = owner.post("/enterprise", json={"name": "指标企业"}).json()
    assert owner.post(
        f"/enterprise/{enterprise['id']}/members",
        json={"username": "met-member", "role": "member"},
    ).status_code == 201
    owner_id = owner.get("/auth/me").json()["user"]["id"]
    return {
        "admin": admin,
        "owner": owner,
        "member": _login("met-member"),
        "outsider": _login("met-outsider"),
        "enterprise_id": enterprise["id"],
        "owner_id": owner_id,
    }


def _metrics(client, enterprise_id: str) -> dict:
    response = client.get(f"/enterprise/{enterprise_id}/metrics")
    assert response.status_code == 200, response.text
    return response.json()


def _seed_project(
    db,
    owner_id: str,
    enterprise_id: str,
    *,
    name: str,
    package: str = "weakcurrent-cabling",
    buyer: str = "某建设单位",
    meta: dict | None = None,
    created_at: datetime | None = None,
) -> Project:
    project = Project(
        name=name,
        package=package,
        owner_id=owner_id,
        buyer=buyer,
        meta={"enterprise_id": enterprise_id, **(meta or {})},
        created_at=created_at or datetime(2026, 3, 1, 0, 0, 0),
    )
    db.add(project)
    db.flush()
    return project


def _seed_compiled(db, project: Project, *, body: str = "本章正文内容", heading: str = "总体方案"):
    node = OutlineNode(project_id=project.id, heading=heading, position=1)
    db.add(node)
    db.flush()
    db.add(Section(node_id=node.id, body=body, words=len(body), status="drafted"))
    db.flush()
    return node


def test_empty_enterprise_metrics_are_null_not_zero(team):
    """没有任何项目时：所有比率为 null、序列为空、measured 全 False。"""

    body = _metrics(team["owner"], team["enterprise_id"])
    assert body["enterprise_id"] == team["enterprise_id"]
    assert body["projects"] == {"total": 0, "compiled": 0, "delivered": 0}
    outcomes = body["outcomes"]
    assert outcomes["recorded"] == 0
    assert outcomes["unrecorded"] == 0
    assert outcomes["win_rate"] is None
    assert outcomes["measured"] is False
    for key in ("by_industry", "by_project_type", "by_region", "by_customer", "by_month",
                "loss_reasons"):
        assert body[key] == []
    efficiency = body["efficiency"]
    assert efficiency["avg_compilation_seconds"] is None
    assert efficiency["avg_generation_seconds"] is None
    assert efficiency["avg_rectification_hours"] is None
    assert efficiency["manual_edits"] == {
        "revisions": 0, "edits": 0, "editors": 0, "edit_ratio": None
    }
    assert efficiency["asset_reuse"]["references"] == 0
    assert efficiency["asset_reuse"]["rate"] is None
    assert not any(body["measured"].values())


def test_projects_without_outcomes_never_infer_win_or_loss(team):
    """未登记结果的项目：unrecorded 计数，win_rate 仍为 null（不推断）。"""

    with session_scope() as db:
        owner = db.scalar(select(User).where(User.username == "met-owner"))
        enterprise = assets.get_enterprise(db, {"id": owner.id}, team["enterprise_id"])
        p1 = _seed_project(
            db, owner.id, enterprise.id, name="未录结果项目A", meta={"region": "北京"}
        )
        _seed_compiled(db, p1)
        p2 = _seed_project(db, owner.id, enterprise.id, name="未录结果项目B")
        db.add(Delivery(project_id=p2.id, file_format="docx", status="done"))
        db.flush()

    body = _metrics(team["owner"], team["enterprise_id"])
    assert body["projects"]["total"] == 2
    assert body["projects"]["compiled"] == 1  # 只有 p1 有完整正文
    assert body["projects"]["delivered"] == 1  # 只有 p2 有交付记录
    outcomes = body["outcomes"]
    assert outcomes["recorded"] == 0
    assert outcomes["unrecorded"] == 2
    assert outcomes["won"] == 0 and outcomes["lost"] == 0
    assert outcomes["decided"] == 0
    assert outcomes["win_rate"] is None
    assert outcomes["measured"] is False
    # 未登记结果的项目仍参与分布拆分（项目数真实），但分组中标率也为 null。
    regions = {row["key"]: row for row in body["by_region"]}
    assert regions["北京"]["projects"] == 1
    assert regions["北京"]["outcomes"] == 0
    assert regions["北京"]["win_rate"] is None
    assert regions["未填写"]["projects"] == 1


def test_outcome_counts_and_breakdowns_from_real_rows(team):
    """结果统计与按行业/类型/地区/客户/月份的分布来自真实项目与结果行。"""

    with session_scope() as db:
        owner = db.scalar(select(User).where(User.username == "met-owner"))
        enterprise = assets.get_enterprise(db, {"id": owner.id}, team["enterprise_id"])
        p1 = _seed_project(
            db, owner.id, enterprise.id, name="项目一", buyer="客户甲",
            meta={"region": "上海"},
            created_at=datetime(2026, 1, 10, 0, 0, 0),
        )
        p2 = _seed_project(
            db, owner.id, enterprise.id, name="项目二", package="fire-protection",
            buyer="客户乙", meta={"region": "北京"},
            created_at=datetime(2026, 2, 12, 0, 0, 0),
        )
        p3 = _seed_project(
            db, owner.id, enterprise.id, name="项目三", package="fire-protection",
            buyer="客户甲", created_at=datetime(2026, 2, 20, 0, 0, 0),
        )
        p4 = _seed_project(
            db, owner.id, enterprise.id, name="项目四", meta={"region": "上海"},
            created_at=datetime(2026, 2, 22, 0, 0, 0),
        )
        db.add_all(
            [
                BidOutcome(project_id=p1.id, enterprise_id=enterprise.id, result="won",
                           recorded_by="met-owner"),
                BidOutcome(project_id=p2.id, enterprise_id=enterprise.id, result="lost",
                           reason_code="price", reason_text="报价偏高", recorded_by="met-owner"),
                BidOutcome(project_id=p3.id, enterprise_id=enterprise.id, result="failed",
                           recorded_by="met-owner"),
                BidOutcome(project_id=p4.id, enterprise_id=enterprise.id, result="cancelled",
                           reason_code="qualification", recorded_by="met-owner"),
            ]
        )
        db.flush()

    body = _metrics(team["member"], team["enterprise_id"])
    outcomes = body["outcomes"]
    assert outcomes["recorded"] == 4
    assert outcomes["unrecorded"] == 0
    assert outcomes["won"] == 1
    assert outcomes["lost"] == 1
    assert outcomes["failed"] == 1
    assert outcomes["cancelled"] == 1
    # 中标率 = won / (won + lost)；流标/废标不进入分母。
    assert outcomes["decided"] == 2
    assert outcomes["win_rate"] == 0.5
    assert outcomes["measured"] is True

    # by_industry: 规则包 project_type_label（fire-protection = 消防工程）
    industries = {row["key"]: row for row in body["by_industry"]}
    assert industries["弱电智能化"]["projects"] == 2
    # p1 won + p4 cancelled：废标不进入该分组的分母
    assert industries["弱电智能化"]["won"] == 1
    assert industries["弱电智能化"]["cancelled"] == 1
    assert industries["弱电智能化"]["decided"] == 1
    assert industries["弱电智能化"]["win_rate"] == 1.0
    assert industries["消防工程"]["projects"] == 2
    # p2 lost + p3 failed：流标不进入分母，但 lost 会 → 真实 0%
    assert industries["消防工程"]["lost"] == 1 and industries["消防工程"]["failed"] == 1
    assert industries["消防工程"]["decided"] == 1
    assert industries["消防工程"]["win_rate"] == 0.0

    # 按项目类型（规则包 title）：综合布线技术标 2 个项目（p1、p4）
    types = {row["key"]: row for row in body["by_project_type"]}
    assert types["综合布线技术标"]["projects"] == 2

    regions = {row["key"]: row for row in body["by_region"]}
    assert regions["上海"]["projects"] == 2
    assert regions["上海"]["won"] == 1 and regions["上海"]["cancelled"] == 1
    assert regions["北京"]["projects"] == 1
    assert regions["未填写"]["projects"] == 1

    customers = {row["key"]: row for row in body["by_customer"]}
    assert customers["客户甲"]["projects"] == 2
    assert customers["客户甲"]["won"] == 1 and customers["客户甲"]["failed"] == 1
    assert customers["客户乙"]["lost"] == 1

    months = {row["month"]: row for row in body["by_month"]}
    assert set(months) == {"2026-01", "2026-02"}
    assert months["2026-01"]["projects"] == 1
    assert months["2026-01"]["win_rate"] == 1.0
    assert months["2026-02"]["projects"] == 3
    # 2 月 won=0 lost=1 → 0.0（分母非 0 是真实 0）
    assert months["2026-02"]["decided"] == 1
    assert months["2026-02"]["win_rate"] == 0.0

    # 失标原因分布：lost + failed + cancelled 的 reason_code，空值记「未填写」。
    reasons = {row["reason_code"]: row["count"] for row in body["loss_reasons"]}
    assert reasons == {"price": 1, "qualification": 1, "未填写": 1}


def test_region_falls_back_to_project_location_fact(team):
    """地区画像：meta.region 缺失时回退台账事实 project.location。"""

    with session_scope() as db:
        from bidcraft.models import Fact
        owner = db.scalar(select(User).where(User.username == "met-owner"))
        enterprise = assets.get_enterprise(db, {"id": owner.id}, team["enterprise_id"])
        project = _seed_project(db, owner.id, enterprise.id, name="有地点事实项目")
        db.add(Fact(project_id=project.id, key="project.location", value="广东省深圳市"))
        db.flush()

    body = _metrics(team["owner"], team["enterprise_id"])
    regions = {row["key"]: row for row in body["by_region"]}
    assert regions["广东省深圳市"]["projects"] == 1


def test_efficiency_metrics_from_real_rows(team):
    """编制时长 / 生成耗时 / 整改时长 / 人工修订 / 资产复用率均有真实依据。"""

    with session_scope() as db:
        from bidcraft.models import Fact  # noqa: F401

        owner = db.scalar(select(User).where(User.username == "met-owner"))
        enterprise = assets.get_enterprise(db, {"id": owner.id}, team["enterprise_id"])
        created = datetime(2026, 4, 1, 0, 0, 0)
        project = _seed_project(
            db, owner.id, enterprise.id, name="效率项目", created_at=created
        )
        node = _seed_compiled(db, project)

        # 编制时长：created_at → Delivery.created_at = 10 小时
        db.add(
            Delivery(
                project_id=project.id,
                file_format="docx",
                status="done",
                created_at=created + timedelta(hours=10),
            )
        )
        # 质量报告 + 两条 finding：一条已处置（报告时间 +2 小时），一条未处置不计
        report = QualityReport(
            project_id=project.id, created_at=created + timedelta(hours=5)
        )
        db.add(report)
        db.flush()
        resolved_at = (created + timedelta(hours=5)).replace(tzinfo=UTC)
        db.add_all(
            [
                QualityFinding(
                    report_id=report.id,
                    title="已处置问题",
                    status="handled",
                    evidence={
                        "resolved_at": (resolved_at + timedelta(hours=2)).isoformat(),
                        "resolved_by": "met-owner",
                    },
                ),
                QualityFinding(report_id=report.id, title="未处置问题", status="open"),
            ]
        )
        # 生成耗时：ai_usage 事件 duration_seconds=120；另有一条无 duration 的忽略
        job = Job(project_id=project.id, kind="generate", status="done",
                  created_at=created, updated_at=created + timedelta(hours=1))
        db.add(job)
        db.flush()
        db.add(JobEvent(job_id=job.id, kind="ai_usage", data={"duration_seconds": 120.0}))
        db.add(JobEvent(job_id=job.id, kind="ai_usage", data={"prompt_tokens": 10}))
        # 人工修订：2 条 edit + 1 条 generate → edits=2, revisions=3, editors=1
        db.add_all(
            [
                SectionRevision(project_id=project.id, node_id=node.id, revision=1,
                                changed_by="met-owner", change_type="edit"),
                SectionRevision(project_id=project.id, node_id=node.id, revision=2,
                                changed_by="met-owner", change_type="edit"),
                SectionRevision(project_id=project.id, node_id=node.id, revision=3,
                                changed_by="system", change_type="generate"),
            ]
        )
        db.flush()
        project_id = project.id
        enterprise_id = enterprise.id

    # 企业知识库 + 章节规划引用：2 条企业引用 + 1 条非企业引用（个人/共享）
    with session_scope() as db:
        from bidcraft.models import ChapterPlan

        kb_ent = KnowledgeBase(
            name="指标企业知识库",
            kind="local",
            provider="local",
            options={"enterprise_id": enterprise_id},
        )
        kb_other = KnowledgeBase(
            name="其他共享知识库",
            kind="local",
            provider="local",
            options={"enterprise_id": "other-enterprise"},
        )
        db.add_all([kb_ent, kb_other])
        db.flush()
        doc_ent = KbDocument(kb_id=kb_ent.id, source="企业业绩.md")
        chunk_ent = KbChunk(kb_id=kb_ent.id, text="企业业绩", document_id=doc_ent.id,
                            chunk_index=0)
        doc_other = KbDocument(kb_id=kb_other.id, source="其他.md")
        db.add_all([doc_ent, doc_other, chunk_ent])
        db.flush()
        node = db.scalar(
            select(OutlineNode).where(OutlineNode.project_id == project_id)
        )
        db.add(
            ChapterPlan(
                project_id=project_id,
                node_id=node.id,
                version=1,
                status="confirmed",
                knowledge_refs=[
                    {"id": chunk_ent.id, "chunk_id": chunk_ent.id, "kb_id": kb_ent.id},
                    {"id": doc_ent.id, "document_id": doc_ent.id, "kb_id": kb_ent.id},
                    {"id": doc_other.id, "document_id": doc_other.id, "kb_id": kb_other.id},
                ],
            )
        )
        db.flush()

    body = _metrics(team["owner"], team["enterprise_id"])
    efficiency = body["efficiency"]
    # 最早完成信号：质量报告 +5 小时（早于交付文件 +10 小时）
    assert efficiency["avg_compilation_seconds"] == 18000.0
    assert efficiency["compilation_samples"] == 1
    assert efficiency["avg_generation_seconds"] == 120.0
    assert efficiency["generation_samples"] == 1
    assert efficiency["generation_source"] == "ai_usage"
    assert efficiency["avg_rectification_hours"] == 2.0
    assert efficiency["rectification_samples"] == 1
    assert efficiency["manual_edits"] == {
        "revisions": 3,
        "edits": 2,
        "editors": 1,
        "edit_ratio": 0.6667,
    }
    reuse = efficiency["asset_reuse"]
    assert reuse["references"] == 3
    assert reuse["enterprise_references"] == 2
    assert reuse["rate"] == 0.6667
    assert reuse["enterprise_knowledge_bases"] == 1
    assert body["measured"] == {
        "win_rate": False,
        "avg_compilation_seconds": True,
        "avg_generation_seconds": True,
        "avg_rectification_hours": True,
        "manual_edits": True,
        "asset_reuse": True,
    }


def test_generation_duration_falls_back_to_job_wall_clock(team):
    """无 ai_usage 事件时，生成耗时回退到已完成 generate 任务的墙钟时长并标注来源。"""

    with session_scope() as db:
        owner = db.scalar(select(User).where(User.username == "met-owner"))
        enterprise = assets.get_enterprise(db, {"id": owner.id}, team["enterprise_id"])
        project = _seed_project(db, owner.id, enterprise.id, name="墙钟回退项目")
        start = datetime(2026, 5, 1, 0, 0, 0)
        db.add(Job(project_id=project.id, kind="generate", status="done",
                   created_at=start, updated_at=start + timedelta(seconds=90)))
        # 未完成的任务不计
        db.add(Job(project_id=project.id, kind="generate", status="failed",
                   created_at=start, updated_at=start + timedelta(seconds=500)))
        db.flush()

    body = _metrics(team["owner"], team["enterprise_id"])
    efficiency = body["efficiency"]
    assert efficiency["avg_generation_seconds"] == 90.0
    assert efficiency["generation_samples"] == 1
    assert efficiency["generation_source"] == "job_wall_clock"


def test_templates_are_excluded_from_metrics(team):
    """模板项目（is_template）不是真实投标，不计入任何统计。"""

    with session_scope() as db:
        owner = db.scalar(select(User).where(User.username == "met-owner"))
        enterprise = assets.get_enterprise(db, {"id": owner.id}, team["enterprise_id"])
        template = _seed_project(db, owner.id, enterprise.id, name="模板项目")
        template.is_template = True
        real = _seed_project(db, owner.id, enterprise.id, name="真实项目")
        db.add(BidOutcome(project_id=template.id, result="won", recorded_by="met-owner"))
        db.add(BidOutcome(project_id=real.id, result="lost", recorded_by="met-owner"))
        db.flush()

    body = _metrics(team["owner"], team["enterprise_id"])
    assert body["projects"]["total"] == 1
    assert body["outcomes"]["recorded"] == 1
    assert body["outcomes"]["won"] == 0
    assert body["outcomes"]["lost"] == 1
    assert body["outcomes"]["win_rate"] == 0.0


def test_enterprise_metrics_query_form_matches_path_form(team):
    """两种 URL 形式返回同一份数据；不存在的企业 404。"""

    via_path = _metrics(team["owner"], team["enterprise_id"])
    response = team["owner"].get(
        "/enterprise/metrics", params={"enterprise_id": team["enterprise_id"]}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    for key in ("enterprise_id", "projects", "outcomes", "by_industry", "by_month",
                "efficiency", "measured"):
        assert body[key] == via_path[key]
    assert team["owner"].get(
        "/enterprise/no-such-enterprise/metrics"
    ).status_code == 404
    assert team["outsider"].get(
        "/enterprise/metrics", params={"enterprise_id": team["enterprise_id"]}
    ).status_code == 404
