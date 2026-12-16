"""v0.35.0 P1-01：多模式编制（quick / scoring-driven / custom / history）回归。

全部走既有离线路径（``settings.offline = True``，无模型、无网络）：
* 服务层：``build_outline`` / ``save_outline`` / ``generate_document`` 复用既有
  事实台账、评分覆盖、企业知识检索与可信度分档、章节规划与预算；
* HTTP：``GET /projects/{ref}/authoring/modes`` 与
  ``POST /projects/{ref}/outline``（mode=quick|custom|history|scoring-driven）；
* 门禁不变量：权限（viewer 只读）、必填事实门禁、评分去重、生成预算/字数。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from sqlalchemy import select  # noqa: E402

from bidcraft.db import session_scope  # noqa: E402
from bidcraft.generation.agent import ModelClient  # noqa: E402
from bidcraft.generation.authoring import (  # noqa: E402
    AUTHORING_MODES,
    MODE_IDS,
    history_references,
    modes_payload,
)
from bidcraft.generation.outline import (  # noqa: E402
    build_outline,
    load_outline,
    save_outline,
)
from bidcraft.generation.writer import (  # noqa: E402
    generate_document,
    outline_advisory_text,
)
from bidcraft.models import AuditLog, Project  # noqa: E402
from bidcraft.pipeline import create_project  # noqa: E402
from bidcraft.rules.engine import ledger_gate  # noqa: E402
from bidcraft.rules.loader import load_package  # noqa: E402
from bidcraft.schemas import (  # noqa: E402
    FactItem,
    FactLedger,
    RequirementItem,
    ScoringItemModel,
)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _ledger(**overrides) -> FactLedger:
    base: dict[str, object] = {
        "package": "weakcurrent-cabling",
        "project": {"name": "某园区智能化工程（一期）"},
        "facts": [
            FactItem(
                key="project.name",
                label="项目名称",
                value="某园区智能化工程（一期）",
                status="confirmed",
                required=True,
            ),
            FactItem(
                key="project.number",
                label="项目编号",
                value="ZB-2026-0412",
                status="confirmed",
                required=True,
            ),
            FactItem(
                key="project.duration",
                label="工期",
                value="90 日历天",
                status="confirmed",
            ),
            FactItem(
                key="project.warranty",
                label="质保期",
                value="2 年",
                status="confirmed",
            ),
        ],
        "scoring": [
            ScoringItemModel(name="技术方案", score=40, criteria="方案完整、响应招标要求"),
            ScoringItemModel(name="售后服务", score=10, criteria="响应时限与备件"),
            ScoringItemModel(name="投标报价", score=30, criteria="低价优先"),
        ],
        "requirements": [
            RequirementItem(
                text="★提供电子与智能化工程专业承包二级资质", mandatory=True
            )
        ],
    }
    base.update(overrides)
    return FactLedger(**base)


def _client():
    from fastapi.testclient import TestClient

    from bidcraft.api import create_app

    return TestClient(create_app())


def _login(username: str, password: str):
    client = _client()
    response = client.post(
        "/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return client


def _admin():
    return _login("admin", "test-admin")


def _make_user(admin, username: str, role: str = "manager") -> dict:
    response = admin.post(
        "/admin/users",
        json={
            "username": username,
            "display_name": username,
            "password": "mode-pass-1",
            "role": role,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _parsed_project(client, tender_path, name: str = "多模式项目") -> str:
    created = client.post(
        "/projects", json={"name": name, "package": "weakcurrent-cabling"}
    )
    assert created.status_code == 201, created.text
    project_id = created.json()["id"]
    with tender_path.open("rb") as handle:
        uploaded = client.post(
            f"/projects/{project_id}/sources",
            files={"file": ("tender.txt", handle, "text/plain")},
        )
    assert uploaded.status_code == 200, uploaded.text
    return project_id


def _publish_enterprise_doc(
    client, enterprise_id: str, *, source: str, content: str, kind: str = "performance",
    valid_to: str = "",
) -> dict:
    payload = {"source": source, "content": content, "kind": kind}
    if valid_to:
        payload["valid_to"] = valid_to
    created = client.post(f"/enterprise/{enterprise_id}/documents", json=payload)
    assert created.status_code == 201, created.text
    document_id = created.json()["id"]
    # 审核状态机：draft -> review -> approved -> published
    for action in ("review", "approve", "publish"):
        reviewed = client.post(
            f"/enterprise/{enterprise_id}/assets/{document_id}/review",
            json={"decision": action},
        )
        assert reviewed.status_code == 200, reviewed.text
    return created.json()


# --------------------------------------------------------------------------- #
# 服务层：既有模式不回归
# --------------------------------------------------------------------------- #
def test_existing_modes_unchanged_by_authoring_modes():
    ledger = _ledger()
    package = load_package("weakcurrent-cabling")

    auto = build_outline(ledger, package, mode="auto")
    assert auto.mode == "package"
    assert [item.heading for item in auto.items] == [
        item.heading for item in build_outline(ledger, package, mode="package").items
    ]
    scoring = build_outline(ledger, package, mode="scoring")
    assert scoring.mode == "scoring"
    assert any("投标函" in item.heading for item in scoring.items)
    # 评分导向仍按总分分配篇幅：40 分的技术方案应长于 10 分的售后服务
    by_heading = {item.heading: item for item in scoring.items}
    assert by_heading["技术方案"].target_words > by_heading["售后服务"].target_words
    assert build_outline(ledger, package, mode="tender-format").mode == "tender-format"


# --------------------------------------------------------------------------- #
# (A) quick
# --------------------------------------------------------------------------- #
def test_quick_mode_builds_compact_outline_from_needs_and_facts():
    ledger = _ledger()
    package = load_package("weakcurrent-cabling")
    spec = build_outline(ledger, package, mode="quick")
    assert spec.mode == "quick"
    headings = [item.heading for item in spec.items]
    assert len(headings) == 4
    assert "项目理解与采购需求响应" in headings
    assert "技术方案与实施安排" in headings
    # 章节意图来自项目事实/需求，而不是编造
    first = spec.items[0]
    assert "某园区智能化工程（一期）" in first.intent or "需求" in first.intent
    assert "90 日历天" in spec.items[1].intent
    # 章节 needs 来自规则包事实字段（复用既有 _needs_for）
    assert "project.name" in first.needs


def test_quick_mode_scales_to_requested_words_and_notes_missing_facts():
    ledger = _ledger(facts=[FactItem(key="project.name", label="项目名称", value="", required=True)])
    package = load_package("weakcurrent-cabling")
    spec = build_outline(ledger, package, mode="quick", total_words=4000)
    total = sum(item.target_words for item in spec.items)
    assert 3900 <= total <= 4100
    # 必填缺失提醒存在，且 fact ledger gate 仍阻断生成
    assert any("必填" in note or "待补" in note for note in spec.notes)
    assert ledger_gate(ledger) != []


def test_quick_outline_generates_fallback_body_without_model(db):
    """离线模型路径：quick 大纲可直接用既有离线 writer 生成（不新建引擎）。"""
    from bidcraft.config import settings

    assert settings.offline is True
    ledger = _ledger()
    package = load_package("weakcurrent-cabling")
    with session_scope() as session:
        project = create_project(session, "quick 离线项目")
        spec = build_outline(ledger, package, mode="quick")
        save_outline(session, project.id, spec)
        session.commit()
        project_id = project.id

    with session_scope() as session:
        client = ModelClient(settings)
        assert not client.available
        report = generate_document(session, project_id, client, ledger, package)
        assert report.failed == []
        assert len(report.written) == len(spec.items)
        assert set(report.fallback) == set(report.written)
        assert len(report.verification) == len(spec.items)
        session.commit()
        nodes = load_outline(session, project_id)
        assert all(node["body"] for node in nodes)


# --------------------------------------------------------------------------- #
# (B) scoring-driven
# --------------------------------------------------------------------------- #
def test_scoring_driven_maps_chapters_to_scoring_items_and_prioritises_high_score():
    ledger = _ledger()
    package = load_package("weakcurrent-cabling")
    spec = build_outline(ledger, package, mode="scoring-driven", total_words=30000)
    assert spec.mode == "scoring-driven"
    headings = [item.heading for item in spec.items]
    for name in ("技术方案", "售后服务", "投标报价"):
        assert name in headings
    by_heading = {item.heading: item for item in spec.items}
    # 高分项优先：技术方案（40 分）篇幅 > 售后服务（10 分）
    assert by_heading["技术方案"].target_words > by_heading["售后服务"].target_words
    assert "评分为 40 分" in by_heading["技术方案"].intent
    # 复用既有评分导向：必备商务章节仍在
    assert any("投标函" in heading for heading in headings)
    # 与 scoring 共用同一评分去重策略：同名评分项不翻倍
    dup = _ledger(
        scoring=[
            ScoringItemModel(name="技术方案", score=20, criteria="方案完整"),
            ScoringItemModel(name="技术方案", score=20, criteria="响应招标要求"),
        ]
    )
    scored = build_outline(dup, package, mode="scoring-driven", total_words=12000)
    assert sum(1 for item in scored.items if item.heading == "技术方案") == 1


def test_scoring_driven_without_scoring_falls_back_to_package():
    ledger = _ledger(scoring=[])
    package = load_package("weakcurrent-cabling")
    spec = build_outline(ledger, package, mode="scoring-driven")
    assert spec.mode == "scoring-driven"
    assert [item.heading for item in spec.items] == [
        item.heading for item in build_outline(ledger, package, mode="package").items
    ]


# --------------------------------------------------------------------------- #
# (C) custom
# --------------------------------------------------------------------------- #
def test_custom_mode_accepts_user_chapters_and_constraints():
    ledger = _ledger()
    package = load_package("weakcurrent-cabling")
    spec = build_outline(
        ledger,
        package,
        mode="custom",
        instructions="全文不得出现未经证实的价格承诺",
        custom_chapters=[
            {
                "heading": "总体实施方案",
                "requirements": "说明施工组织与进度控制",
                "target_words": 2000,
                "technical_focus": "综合布线子系统",
                "constraints": "不新增无依据量化承诺",
            },
            {
                "heading": "售后服务方案",
                "intent": "响应质保期 2 年",
                "target_words": 1200,
            },
        ],
    )
    assert spec.mode == "custom"
    assert [item.heading for item in spec.items] == ["总体实施方案", "售后服务方案"]
    first = spec.items[0]
    assert "说明施工组织与进度控制" in first.intent
    assert "技术要点：综合布线子系统" in first.intent
    assert "约束：不新增无依据量化承诺" in first.intent
    assert first.target_words == 2000
    assert "全局要求：全文不得出现未经证实的价格承诺" in first.intent
    # needs 来自规则包字段推断（复用 _needs_for）
    assert "project.name" in first.needs


def test_custom_mode_without_chapters_falls_back_to_package():
    ledger = _ledger()
    package = load_package("weakcurrent-cabling")
    spec = build_outline(ledger, package, mode="custom", custom_chapters=[])
    assert spec.mode == "custom"
    assert len(spec.items) == len(build_outline(ledger, package, mode="package").items)
    assert any("自定义章节" in note or "回退" in note for note in spec.notes)


# --------------------------------------------------------------------------- #
# (D) history
# --------------------------------------------------------------------------- #
def _seed_history_refs(ledger: FactLedger) -> list[dict[str, object]]:
    """真实历史引用形状：来源/范围/可信度/有效期/引用位置都在。"""

    return [
        {
            "id": "chunk-1",
            "document_id": "doc-1",
            "kb_id": "kb-1",
            "source": "历史业绩-某园区.pdf",
            "title": "历史业绩-某园区.pdf",
            "heading": "技术方案",
            "snippet": "历史项目采用同型号布线系统并一次验收通过",
            "kind": "performance",
            "scope": {"project_id": "p1", "package_id": "", "document_id": "doc-1"},
            "score": 0.82,
            "rerank_score": None,
            "trust_tier": "full",
            "degraded": False,
            "credibility": {"tier": "full", "ok": True, "reason": "", "review_status": "published"},
            "validity": {"valid_to": "2030-01-01", "expired": False, "state": "dated"},
            "citation": {"trace": "文档 doc-1 · 页码 2 · 标题 技术方案", "page": 2,
                         "chunk_index": 0, "heading": "技术方案"},
            "reference_only": True,
        }
    ]


def test_history_mode_attaches_traceable_references_without_fact_injection():
    ledger = _ledger()
    package = load_package("weakcurrent-cabling")
    refs = _seed_history_refs(ledger)
    spec = build_outline(ledger, package, mode="history", references=refs)
    assert spec.mode == "history"
    assert len(spec.items) == len(build_outline(ledger, package, mode="package").items)
    # 参考挂在章节意图里且明确要求按台账核实
    assert any("可参考历史资料" in item.intent for item in spec.items)
    assert any("按台账核实" in item.intent for item in spec.items)
    assert spec.references[0]["reference_only"] is True
    assert spec.references[0]["trust_tier"] == "full"
    assert spec.references[0]["validity"]["valid_to"] == "2030-01-01"
    assert spec.references[0]["citation"]["trace"].startswith("文档 doc-1")
    # 不得注入事实台账：notes 明确非核实；章节 needs 不含历史资产
    assert any("未核实" in note for note in spec.notes)
    assert all("doc-1" not in item.needs for item in spec.items)


def test_history_advisory_text_marks_references_as_unverified():
    with session_scope() as session:
        project = create_project(session, "advisory 项目")
        project.meta = {
            "outline_notes": ["历史资料为未核实参考"],
            "outline_references": _seed_history_refs(_ledger()),
        }
        session.flush()
        text = outline_advisory_text(project)
    assert "未核实" in text
    assert "历史业绩-某园区.pdf" in text
    assert "可信度 full" in text
    assert "引用位置 文档 doc-1" in text


def test_history_references_from_enterprise_knowledge_assets(db, tender_path):
    """history 模式从企业知识资产推荐，带来源/范围/可信度/有效期/引用位置。"""
    admin = _admin()
    _make_user(admin, "modes-owner")
    owner = _login("modes-owner", "mode-pass-1")
    enterprise = owner.post("/enterprise", json={"name": "模式复用企业"}).json()
    _publish_enterprise_doc(
        owner,
        enterprise["id"],
        source="历史方案-综合布线.pdf",
        content=(
            "历史方案-综合布线\n"
            "项目名称：某园区智能化工程（一期）\n"
            "技术方案：综合布线系统采用 Cat6A 线缆，信息点位 480 个。\n"
            "报价：投标报价 320 万元。\n"
        ),
        kind="performance",
        valid_to="2030-01-01",
    )
    project = owner.post(
        "/projects", json={"name": "历史复用项目", "package": "weakcurrent-cabling"}
    ).json()
    with tender_path.open("rb") as handle:
        owner.post(
            f"/projects/{project['id']}/sources",
            files={"file": ("tender.txt", handle, "text/plain")},
        )

    with session_scope() as session:
        from bidcraft.generation.outline import build_outline as _build
        from bidcraft.ledger import load_ledger

        loaded = load_ledger(session, project["id"])
        proj = session.get(Project, project["id"])
        user_id = owner.get("/auth/me").json()["user"]["id"]
        references = history_references(session, proj, loaded, user_id=user_id)
        assert references, "企业知识资产应能命中历史方案"
        ref = references[0]
        for key in (
            "source",
            "scope",
            "trust_tier",
            "credibility",
            "validity",
            "citation",
        ):
            assert key in ref, key
        assert ref["source"] == "历史方案-综合布线.pdf"
        assert ref["scope"]["project_id"] == project["id"]
        assert ref["credibility"]["review_status"] == "published"
        assert ref["validity"]["valid_to"] == "2030-01-01"
        assert ref["validity"]["expired"] is False
        assert ref["citation"]["trace"]
        assert ref["reference_only"] is True
        # 再次确认拟合成的大纲不把历史资料并入事实台账
        spec = _build(
            loaded,
            load_package(project["package"]),
            mode="history",
            references=references,
        )
        assert spec.references
        assert all(item.needs.count(ref["id"]) == 0 for item in spec.items)


def test_history_references_never_leak_between_users(db, tender_path):
    """非企业成员看不到企业知识库的 history 推荐（企业库需显式授权）。"""
    admin = _admin()
    _make_user(admin, "modes-owner2")
    _make_user(admin, "modes-other")
    owner = _login("modes-owner2", "mode-pass-1")
    other = _login("modes-other", "mode-pass-1")
    enterprise = owner.post("/enterprise", json={"name": "隔离企业"}).json()
    _publish_enterprise_doc(
        owner,
        enterprise["id"],
        source="私有历史方案.pdf",
        content="私有历史方案：综合布线技术方案与实施安排。",
    )
    project = owner.post(
        "/projects", json={"name": "隔离项目", "package": "weakcurrent-cabling"}
    ).json()
    # 非成员对项目不可见（404）
    assert other.get(f"/projects/{project['id']}/authoring/modes").status_code == 404
    with session_scope() as session:
        from bidcraft.generation.outline import build_outline as _build
        from bidcraft.ledger import load_ledger

        loaded = load_ledger(session, project["id"])
        proj = session.get(Project, project["id"])
        owner_id = owner.get("/auth/me").json()["user"]["id"]
        other_id = other.get("/auth/me").json()["user"]["id"]
        owner_refs = history_references(session, proj, loaded, user_id=owner_id)
        other_refs = history_references(session, proj, loaded, user_id=other_id)
        assert owner_refs
        assert other_refs == []
        assert _build(
            loaded, load_package(project["package"]), mode="history", references=other_refs
        ).references == []


# --------------------------------------------------------------------------- #
# 服务层：就绪度 / 模式元数据
# --------------------------------------------------------------------------- #
def test_authoring_modes_metadata_service():
    assert {"quick", "scoring-driven", "custom", "history"} <= MODE_IDS
    assert {"auto", "package", "scoring", "tender-format"} <= MODE_IDS
    with session_scope() as session:
        project = create_project(session, "元数据项目")
        ledger = _ledger()
        payload = modes_payload(
            session, project, ledger, load_package("weakcurrent-cabling"),
            current_node_count=0,
        )
    ids = [row["id"] for row in payload["modes"]]
    assert ids == [row["id"] for row in AUTHORING_MODES]
    assert payload["readiness"]["ready"] is True
    assert payload["scoring_item_count"] == 3
    by_id = {row["id"]: row for row in payload["modes"]}
    quick = by_id["quick"]
    assert quick["title"] and quick["description"]
    assert quick["recommended_structure"]
    assert quick["chapter_count"] == len(quick["recommended_structure"])
    assert all(
        {"heading", "intent", "target_words"} <= set(item)
        for item in quick["recommended_structure"]
    )
    assert by_id["custom"]["requires_chapters"] is True
    assert by_id["custom"]["ready"] is False
    assert any("custom_chapters" in hint for hint in by_id["custom"]["hints"])


def test_authoring_modes_readiness_reports_missing_required():
    with session_scope() as session:
        project = create_project(session, "缺失项目")
        ledger = _ledger(
            facts=[FactItem(key="project.name", label="项目名称", value="", required=True)]
        )
        payload = modes_payload(
            session, project, ledger, load_package("weakcurrent-cabling"),
            current_node_count=2,
        )
    readiness = payload["readiness"]
    assert readiness["ready"] is False
    assert readiness["missing_required"][0]["key"] == "project.name"
    assert payload["current_chapters"] == 2
    # 未就绪时每个模式都给出提示
    assert any(row["hints"] for row in payload["modes"])


# --------------------------------------------------------------------------- #
# HTTP 端点
# --------------------------------------------------------------------------- #
def test_http_authoring_modes_and_outline_modes(db, tender_path):
    admin = _admin()
    _make_user(admin, "modes-writer", role="manager")
    _make_user(admin, "modes-viewer", role="viewer")
    writer = _login("modes-writer", "mode-pass-1")
    viewer = _login("modes-viewer", "mode-pass-1")
    project_id = _parsed_project(writer, tender_path)
    added = writer.post(
        f"/projects/{project_id}/members", json={"username": "modes-viewer", "role": "viewer"}
    )
    assert added.status_code == 201, added.text

    # GET modes：viewer 可读，返回模式/就绪度/评分项数/结构预览
    modes = viewer.get(f"/projects/{project_id}/authoring/modes")
    assert modes.status_code == 200, modes.text
    payload = modes.json()
    assert payload["project_id"] == project_id
    assert {"quick", "scoring-driven", "custom", "history"} <= {
        row["id"] for row in payload["modes"]
    }
    assert payload["scoring_item_count"] >= 1
    assert "missing_required" in payload["readiness"]
    assert all("recommended_structure" in row for row in payload["modes"])

    # viewer 不能改大纲（写权限门禁）
    denied = viewer.post(f"/projects/{project_id}/outline", json={"mode": "quick"})
    assert denied.status_code == 403

    # quick
    quick = writer.post(f"/projects/{project_id}/outline", json={"mode": "quick"})
    assert quick.status_code == 200, quick.text
    body = quick.json()
    assert body["mode"] == "quick"
    assert len(body["chapters"]) == 4
    assert "notes" in body and "references" in body

    # scoring-driven
    scored = writer.post(
        f"/projects/{project_id}/outline",
        json={"mode": "scoring-driven", "words": 30000},
    )
    assert scored.status_code == 200, scored.text
    assert scored.json()["mode"] == "scoring-driven"
    assert len(scored.json()["chapters"]) >= 4

    # custom（含要求/技术要点/约束/全局指令）
    custom = writer.post(
        f"/projects/{project_id}/outline",
        json={
            "mode": "custom",
            "instructions": "遵循招标文件口径",
            "custom_chapters": [
                {
                    "heading": "自定义技术方案",
                    "intent": "响应技术需求",
                    "target_words": 1800,
                    "technical_focus": "布线子系统",
                    "constraints": "不编造参数",
                },
                {"heading": "自定义服务方案", "target_words": 1000},
            ],
        },
    )
    assert custom.status_code == 200, custom.text
    assert custom.json()["mode"] == "custom"
    assert [row["heading"] for row in custom.json()["chapters"]] == [
        "自定义技术方案",
        "自定义服务方案",
    ]

    # history（无企业资产时也有空推荐，不报错，模式仍落库）
    history = writer.post(f"/projects/{project_id}/outline", json={"mode": "history"})
    assert history.status_code == 200, history.text
    assert history.json()["mode"] == "history"
    assert history.json()["references"] == []


def test_http_outline_mode_persisted_in_project_meta_and_audited(db, tender_path):
    admin = _admin()
    _make_user(admin, "modes-meta", role="manager")
    writer = _login("modes-meta", "mode-pass-1")
    project_id = _parsed_project(writer, tender_path, name="meta 项目")

    response = writer.post(f"/projects/{project_id}/outline", json={"mode": "quick"})
    assert response.status_code == 200, response.text
    with session_scope() as session:
        project = session.get(Project, project_id)
        assert (project.meta or {}).get("outline_mode") == "quick"
        actions = [
            row.action
            for row in session.scalars(
                select(AuditLog).where(AuditLog.project_id == project_id)
            )
        ]
    assert "outline.save" in actions


def test_http_outline_validation_still_rejects_bad_payloads(db, tender_path):
    admin = _admin()
    _make_user(admin, "modes-validate", role="manager")
    writer = _login("modes-validate", "mode-pass-1")
    project_id = _parsed_project(writer, tender_path)

    assert (
        writer.post(f"/projects/{project_id}/outline", json={"words": 999}).status_code == 422
    )
    too_many = [
        {"heading": f"章{i}", "target_words": 1200} for i in range(41)
    ]
    assert (
        writer.post(
            f"/projects/{project_id}/outline",
            json={"mode": "custom", "custom_chapters": too_many},
        ).status_code
        == 422
    )


# --------------------------------------------------------------------------- #
# 门禁不变量：事实台账 / 评分 / 预算 / 章节规划复用
# --------------------------------------------------------------------------- #
def test_generation_gates_and_budget_intact_for_quick_outline(db, tender_path):
    """quick 大纲之后：缺必填事实仍阻断、章节规划门禁仍生效、预算仍受限。"""
    from bidcraft.api import create_app  # noqa: F401 - 确保路由可导入
    from bidcraft.generation.writer import count_words

    admin = _admin()
    _make_user(admin, "modes-gate", role="manager")
    writer = _login("modes-gate", "mode-pass-1")
    project_id = _parsed_project(writer, tender_path)

    quick = writer.post(f"/projects/{project_id}/outline", json={"mode": "quick"})
    assert quick.status_code == 200

    # 缺必填事实 → generate 仍被 409 拦截（gate 不受新模式影响）
    with session_scope() as session:
        from bidcraft.models import Fact

        fact = session.scalar(
            select(Fact).where(
                Fact.project_id == project_id, Fact.key == "project.name"
            )
        )
        original = (fact.value, fact.status)
        fact.value = ""
        fact.status = "missing"
        session.flush()
    blocked = writer.post(f"/projects/{project_id}/generate", json={})
    assert blocked.status_code == 409, blocked.text
    assert "missing_required" in blocked.json()["detail"]
    with session_scope() as session:
        fact = session.scalar(
            select(Fact).where(
                Fact.project_id == project_id, Fact.key == "project.name"
            )
        )
        fact.value, fact.status = original
        session.flush()

    # 章节规划门禁：未确认的规划仍阻断单章生成（既有口径不变）
    chapter_id = quick.json()["chapters"][0]["id"]
    with session_scope() as session:
        node = session.get(
            __import__("bidcraft.models", fromlist=["OutlineNode"]).OutlineNode,
            chapter_id,
        )
        heading = node.heading
        session.flush()
    planned = writer.post(
        f"/projects/{project_id}/chapters/{chapter_id}/plan/generate", json={}
    )
    assert planned.status_code == 200, planned.text
    gate = writer.post(f"/projects/{project_id}/chapters/{chapter_id}/generate")
    assert gate.status_code == 409, gate.text
    assert "确认" in str(gate.json()["detail"])

    # 生成预算：token 预算被尊重（build_chapter_context 既有测试已覆盖），
    # 这里验证 quick 大纲下章节字数受目标字数约束、可生成正文
    assert heading
    with session_scope() as session:
        from bidcraft.ledger import load_ledger

        loaded = load_ledger(session, project_id)
        nodes = load_outline(session, project_id)
        assert all(int(node["target_words"] or 0) > 0 for node in nodes)
        total_words = sum(int(node["target_words"] or 0) for node in nodes)
        assert total_words > 0
        client = ModelClient(__import__("bidcraft.config", fromlist=["settings"]).settings)
        report = generate_document(
            session, project_id, client, loaded, load_package("weakcurrent-cabling"),
            only_node=None, force=True,
        )
        assert report.failed == []
        written = count_words("".join(
            "".join(row["body"]) for row in load_outline(session, project_id)
        ))
        assert written > 0


def test_save_outline_persists_history_refs_in_project_meta(db):
    from bidcraft.models import Project

    ledger = _ledger()
    package = load_package("weakcurrent-cabling")
    refs = _seed_history_refs(ledger)
    with session_scope() as session:
        project = create_project(session, "history 落库项目")
        spec = build_outline(ledger, package, mode="history", references=refs)
        save_outline(session, project.id, spec)
        session.commit()
        project_id = project.id
    with session_scope() as session:
        project = session.get(Project, project_id)
        assert project.meta["outline_mode"] == "history"
        assert project.meta["outline_references"][0]["citation"]["trace"].startswith("文档 doc-1")
        assert any("未核实" in note for note in project.meta["outline_notes"])
        # 历史引用不存在于事实台账（OutlineNode.needs 不含其 id）
        nodes = load_outline(session, project_id)
        assert all("chunk-1" not in (node["needs"] or []) for node in nodes)


def test_custom_mode_saved_nodes_keep_intent_and_needs(db):
    ledger = _ledger()
    package = load_package("weakcurrent-cabling")
    spec = build_outline(
        ledger,
        package,
        mode="custom",
        custom_chapters=[
            {
                "heading": "质保服务",
                "requirements": "响应质保期",
                "target_words": 900,
                "technical_focus": "运维巡检",
                "constraints": "不得夸大承诺",
            }
        ],
    )
    with session_scope() as session:
        project = create_project(session, "custom 落库项目")
        save_outline(session, project.id, spec)
        session.commit()
        nodes = load_outline(session, project.id)
        assert len(nodes) == 1
        assert nodes[0]["heading"] == "质保服务"
        assert "技术要点：运维巡检" in nodes[0]["intent"]
        assert nodes[0]["target_words"] == 900
        project_meta = session.get(Project, project.id).meta
        assert project_meta["outline_mode"] == "custom"


def test_outline_notes_and_refs_never_enter_fact_ledger_numbers():
    """历史参考里的数字不得被当作正文白名单来源（advisory 与台账严格隔离）。"""
    ledger = _ledger()
    package = load_package("weakcurrent-cabling")
    refs = _seed_history_refs(ledger)
    spec = build_outline(ledger, package, mode="history", references=refs)
    with session_scope() as session:
        project = create_project(session, "隔离数字项目")
        project.meta = {
            "outline_notes": spec.notes,
            "outline_references": spec.references,
        }
        session.flush()
        advisory = outline_advisory_text(project)
    assert advisory and "未核实" in advisory
    # advisory 不进 fact ledger：ledger facts 未被修改
    assert all("未核实" not in (item.value or "") for item in ledger.facts)
