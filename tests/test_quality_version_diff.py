"""P0-03：质量报告多版本差异（不可变快照、可复现差异、禁止标题级判修复）。"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from bidcraft.api import create_app  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.evaluation.version_diff import report_diff  # noqa: E402
from bidcraft.models import QualityFinding, QualityReport  # noqa: E402

ADMIN = ("admin", "test-admin")
PASSWORD = "qvd-pass-1"


def _login(username: str, password: str = PASSWORD) -> TestClient:
    client = TestClient(create_app())
    resp = client.post("/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return client


def _seed_report(
    project_id: str,
    version: int,
    findings: list[dict],
    *,
    score: float = 70.0,
    grade: str = "C",
    verdict: str = "warn",
    previous_id: str | None = None,
) -> str:
    with session_scope() as db:
        report = QualityReport(
            project_id=project_id,
            report_version=version,
            overall_score=score,
            grade=grade,
            verdict=verdict,
            dimensions=[
                {"key": "coverage", "label": "覆盖", "score": score, "weight": 0.5},
                {"key": "risk", "label": "风险", "score": 80.0, "weight": 0.5},
            ],
            summary={},
            risk_summary={},
            created_by="tester",
            previous_report_id=previous_id,
        )
        db.add(report)
        db.flush()
        for item in findings:
            db.add(
                QualityFinding(
                    report_id=report.id,
                    category=item.get("category", "核对项"),
                    level=item.get("level", "major"),
                    title=item["title"],
                    description=item.get("description", ""),
                    evidence=item.get("evidence", {}),
                    recommendation="",
                    status=item.get("status", "open"),
                    node_id=item.get("node_id"),
                    requirement_id=item.get("requirement_id"),
                )
            )
        return report.id


def _project(client: TestClient, name: str) -> str:
    resp = client.post("/projects", json={"name": name, "package": "weakcurrent-cabling"})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def test_diff_classifies_buckets_and_is_reproducible(db):
    admin = _login(*ADMIN)
    p = _project(admin, "差异项目")
    fp_missing = {"fingerprint": "REQ-001", "location": "p1#t1", "page": 1}
    fp_same = {"fingerprint": "REQ-002", "location": "p2#t2", "page": 2}
    fp_up = {"fingerprint": "REQ-003", "location": "p3", "page": 3}
    a = _seed_report(
        p,
        1,
        [
            {"title": "缺失评分项响应", "level": "major", "evidence": fp_missing, "status": "open"},
            {"title": "未填写报价", "level": "major", "evidence": fp_same, "status": "handled"},
            {"title": "风险等级低", "level": "minor", "evidence": fp_up},
            {"title": "仅标题问题", "level": "major", "evidence": {}},
        ],
    )
    b = _seed_report(
        p,
        2,
        [
            {"title": "未填写报价", "level": "major", "evidence": fp_same, "status": "handled"},
            {"title": "风险等级低", "level": "blocking", "evidence": fp_up},
            {"title": "仅标题问题", "level": "major", "evidence": {}},
            {"title": "新增格式问题", "level": "major", "evidence": {"rule_id": "FMT-9", "location": "p9"}},
        ],
        score=82.0,
        grade="B",
        verdict="pass",
        previous_id=a,
    )
    diff = _diff(p, a, b)
    summary = diff["summary"]
    assert summary["total_from"] == 4 and summary["total_to"] == 4
    assert summary["added"] == 1
    assert summary["fixed"] == 1
    assert summary["persisting"] == 1
    assert summary["reopened"] == 0  # status handled 结转后在 B 中仍是 handled
    assert summary["escalated"] == 1
    assert summary["deescalated"] == 0
    # 无指纹/无位置的项只能进入 unmatched，绝不能按标题判「已修复」
    assert summary["unmatched_from"] == 1 and summary["unmatched_to"] == 1
    assert diff["findings"]["fixed"][0]["title"] == "缺失评分项响应"
    assert diff["findings"]["escalated"][0]["level_from"] == "minor"
    assert diff["findings"]["escalated"][0]["level_to"] == "blocking"
    assert diff["lineage"]["directly_linked"] is True
    assert diff["summary"]["score_delta"] == 12.0
    assert {row["key"] for row in diff["dimensions"]} == {"coverage", "risk"}
    # 差异只读且可复现：同一对报告两次结果与 digest 完全一致
    again = _diff(p, a, b)
    assert again == diff and again["digest"] == diff["digest"]


def _diff(project_id: str, from_id: str, to_id: str) -> dict:
    with session_scope() as session:
        return report_diff(session, project_id, from_id, to_id)


def test_reopened_and_deescalated(db):
    admin = _login(*ADMIN)
    p = _project(admin, "重开项目")
    a = _seed_report(
        p,
        1,
        [
            {
                "title": "报价缺页",
                "level": "blocking",
                "evidence": {"fingerprint": "PRICE-1", "location": "q1"},
                "status": "handled",
            },
            {
                "title": "人员证书过期",
                "level": "critical",
                "evidence": {"fingerprint": "CERT-1", "location": "c1"},
                "status": "open",
            },
        ],
    )
    b = _seed_report(
        p,
        2,
        [
            {
                "title": "报价缺页",
                "level": "blocking",
                "evidence": {"fingerprint": "PRICE-1", "location": "q1"},
                "status": "open",
            },
            {
                "title": "人员证书过期",
                "level": "major",
                "evidence": {"fingerprint": "CERT-1", "location": "c1"},
            },
        ],
        previous_id=a,
    )
    diff = _diff(p, a, b)
    assert diff["summary"]["reopened"] == 1
    assert diff["summary"]["deescalated"] == 1
    assert diff["findings"]["reopened"][0]["status_from"] == "handled"
    assert diff["findings"]["reopened"][0]["status_to"] == "open"


def test_diff_api_permissions_and_immutability(db):
    admin = _login(*ADMIN)
    for name in ("qvd-owner", "qvd-outsider"):
        resp = admin.post(
            "/admin/users",
            json={"username": name, "display_name": name, "password": PASSWORD, "role": "manager"},
        )
        assert resp.status_code == 201, resp.text
    owner = _login("qvd-owner")
    outsider = _login("qvd-outsider")
    p = _project(owner, "API差异项目")
    a = _seed_report(p, 1, [{"title": "问题A", "evidence": {"fingerprint": "A"}}])
    b = _seed_report(p, 2, [], previous_id=a)

    resp = owner.get(f"/projects/{p}/evaluation/reports/diff?from={a}&to={b}")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["summary"]["fixed"] == 1
    assert data["findings"]["fixed"][0]["title"] == "问题A"

    # 相同报告比较 / 跨项目 / 不存在 一律拒绝
    assert owner.get(f"/projects/{p}/evaluation/reports/diff?from={a}&to={a}").status_code == 400
    other = _project(owner, "另一个项目")
    assert owner.get(f"/projects/{other}/evaluation/reports/diff?from={a}&to={b}").status_code == 404
    assert owner.get(f"/projects/{p}/evaluation/reports/diff?from={a}&to=nope").status_code == 404
    # 非成员不可见
    assert outsider.get(f"/projects/{p}/evaluation/reports/diff?from={a}&to={b}").status_code == 404

    # 历史报告不可变：比较前后旧报告与其 finding 完整不变
    detail_before = owner.get(f"/projects/{p}/evaluation/reports/{a}").json()
    with session_scope() as s:
        rows_before = [
            (row.id, row.title, row.level, row.status)
            for row in s.scalars(
                select(QualityFinding).where(QualityFinding.report_id == a).order_by(QualityFinding.id)
            )
        ]
    _diff(p, a, b)
    detail_after = owner.get(f"/projects/{p}/evaluation/reports/{a}").json()
    assert detail_after == detail_before
    with session_scope() as s:
        rows_after = [
            (row.id, row.title, row.level, row.status)
            for row in s.scalars(
                select(QualityFinding).where(QualityFinding.report_id == a).order_by(QualityFinding.id)
            )
        ]
    assert rows_after == rows_before
    # 没有任何删除 finding/报告的写接口
    paths = {
        (route.path, method)
        for route in create_app().routes
        for method in (getattr(route, "methods", None) or set())
    }
    assert not any(
        ("findings" in path and method == "DELETE") or ("reports" in path and method == "DELETE")
        for path, method in paths
        if isinstance(path, str)
    )
    assert not any(
        isinstance(path, str) and "evaluation" in path and method in {"DELETE", "PUT"}
        for path, method in paths
    )
