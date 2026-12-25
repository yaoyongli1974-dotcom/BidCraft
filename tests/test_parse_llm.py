"""大模型参与的招标文件解析测试：补全、溯源校验、失败回退、上传/重解析链路。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import ClassVar

import pytest

from bidcraft.config import settings
from bidcraft.parsing import llm_extract


@pytest.fixture(autouse=True)
def _enable_local_test_model_settings(monkeypatch):
    """测试使用 loopback 假模型或显式授权用例；避免其他用例的 db fixture 把 offline 遗留为 True。"""

    monkeypatch.setattr(settings, "offline", False)
    monkeypatch.setattr(settings, "parse_llm", True)
from bidcraft.pipeline import parse_documents


class FakeModelClient:
    """按预设 JSON 应答的假对话模型，记录构造时收到的端点。"""

    available = True
    calls = 0
    instances: ClassVar[list[FakeModelClient]] = []

    def __init__(self, endpoint):
        if endpoint is None:
            from bidcraft.model_config import Endpoint
            endpoint = Endpoint(
                model_base_url="http://127.0.0.1:11434/v1",
                model_name="fake-local",
                provider="ollama",
            )
        self.endpoint = endpoint
        self.calls = 0
        FakeModelClient.instances.append(self)
        FakeModelClient.calls += 1

    def complete(self, messages, **_kwargs):
        self.calls += 1
        return self.response


PROSE = (
    "本项目名称为智慧园区综合布线工程一期，项目编号为ZB-2026-0412，"
    "招标人为某科技园区管理委员会，预算金额为人民币350万元，"
    "投标截止时间为2026年12月20日09:30，工期为90日历天，质保期为2年。"
    "投标人须具备电子与智能化工程专业承包二级及以上资质。技术方案40分。"
)


def _payload() -> dict:
    return {
        "fields": {
            "project.name": {
                "value": "智慧园区综合布线工程一期",
                "quote": "本项目名称为智慧园区综合布线工程一期",
            },
            "project.number": {"value": "ZB-2026-0412", "quote": "项目编号为ZB-2026-0412"},
            "project.buyer": {
                "value": "某科技园区管理委员会",
                "quote": "招标人为某科技园区管理委员会",
            },
            "project.budget": {
                "value": "人民币350万元",
                "quote": "预算金额为人民币350万元",
            },
            "project.bid_deadline": {
                "value": "2026年12月20日09:30",
                "quote": "投标截止时间为2026年12月20日09:30",
            },
            "project.duration": {"value": "90日历天", "quote": "工期为90日历天"},
            "project.warranty": {"value": "2年", "quote": "质保期为2年"},
            # 原文没有“999万元”，应被溯源校验丢弃。
            "project.deposit": {"value": "999万元", "quote": "投标保证金999万元"},
        },
        "requirements": [
            {
                "kind": "qualification",
                "text": "投标人须具备电子与智能化工程专业承包二级及以上资质",
                "mandatory": True,
                "marker": "★",
                "quote": "投标人须具备电子与智能化工程专业承包二级及以上资质",
            }
        ],
        "risks": [
            {
                "level": "blocking",
                "text": "工期为90日历天，逾期将承担违约责任",
                "quote": "工期为90日历天",
            }
        ],
        "scoring": [
            {"name": "技术方案", "score": 40, "criteria": "方案完整", "quote": "技术方案40分"}
        ],
    }


def test_llm_extraction_fills_missing_fields_and_rejects_ungrounded(tmp_path):
    path = tmp_path / "prose.txt"
    path.write_text(PROSE, encoding="utf-8")
    client = FakeModelClient(None)
    client.response = "```json\n" + json.dumps(_payload(), ensure_ascii=False) + "\n```"

    ledger, info, _updates = parse_documents(
        "weakcurrent-cabling",
        [{"id": "s1", "filename": "prose.txt", "stored_path": str(path)}],
        client=client,
    )

    assert client.calls >= 1
    assert info["llm"]["used"] is True
    assert info["llm"]["fields_added"] >= 4
    assert info["llm"]["rejected"] >= 1
    assert any("大模型解析完成" in note for note in info["notes"])
    assert ledger.value("project.name") == "智慧园区综合布线工程一期"
    assert ledger.value("project.number") == "ZB-2026-0412"
    assert ledger.value("project.budget") == "人民币350万元"
    assert ledger.value("project.deposit") == ""
    assert any("资质" in item.text for item in ledger.requirements)
    assert any("工期" in item.text for item in ledger.risks)
    assert any(item.name == "技术方案" and item.score == 40 for item in ledger.scoring)


def test_llm_failure_falls_back_to_rule_extraction(tmp_path):
    source = Path(__file__).parent / "fixtures" / "tender_cabling.txt"

    class FailingClient:
        available = True
        from bidcraft.model_config import Endpoint as _Endpoint
        endpoint = _Endpoint(
            model_base_url="http://127.0.0.1:11434/v1", model_name="fake-local", provider="ollama"
        )

        def complete(self, messages, **_kwargs):
            raise RuntimeError("upstream timeout")

    ledger, info, _updates = parse_documents(
        "weakcurrent-cabling",
        [{"id": "s1", "filename": "tender.txt", "stored_path": str(source)}],
        client=FailingClient(),
    )

    assert info["llm"]["used"] is False
    assert any("模型调用失败" in note for note in info["notes"])
    assert ledger.value("project.name")
    assert sum(1 for fact in ledger.facts if fact.value) >= 20


def test_upload_and_reparse_use_configured_llm(db, tmp_path, monkeypatch):
    fastapi_testclient = pytest.importorskip("fastapi.testclient")
    from bidcraft.api import create_app

    class Client(FakeModelClient):
        response = json.dumps(_payload(), ensure_ascii=False)

    monkeypatch.setattr(llm_extract, "ModelClient", Client)
    FakeModelClient.instances = []
    FakeModelClient.calls = 0

    client = fastapi_testclient.TestClient(create_app())
    login = client.post("/auth/login", json={"username": "admin", "password": "test-admin"})
    assert login.status_code == 200
    project_id = client.post(
        "/projects", json={"name": "LLM 解析项目", "package": "weakcurrent-cabling"}
    ).json()["id"]

    # 1) 上传时配置了模型：必须走大模型解析并补齐原文明确内容。
    monkeypatch.setattr(settings, "offline", False)
    monkeypatch.setattr(settings, "model_base_url", "http://localhost:9/v1")
    monkeypatch.setattr(settings, "model_name", "fake-chat")
    source = tmp_path / "prose.txt"
    source.write_text(PROSE, encoding="utf-8")
    with source.open("rb") as handle:
        uploaded = client.post(
            f"/projects/{project_id}/sources",
            files={"file": ("prose.txt", handle, "text/plain")},
        )
    assert uploaded.status_code == 200, uploaded.text
    body = uploaded.json()
    assert body["parse_mode"] == "llm"
    assert body["llm_used"] is True
    assert any("大模型解析完成" in note for note in body["notes"])
    ledger = client.get(f"/projects/{project_id}/ledger").json()
    name_fact = next(fact for fact in ledger["facts"] if fact["key"] == "project.name")
    assert name_fact["value"] == "智慧园区综合布线工程一期"

    # 2) 重解析：短读事务解析出的端点需经上下文传入纯解析阶段。
    FakeModelClient.instances = []
    reparsed = client.post(f"/projects/{project_id}/parse")
    assert reparsed.status_code == 200, reparsed.text
    reparsed_body = reparsed.json()
    assert reparsed_body["parse_mode"] == "llm"
    assert reparsed_body["llm_used"] is True
    assert any("大模型解析完成" in note for note in reparsed_body["notes"])
    assert FakeModelClient.instances
    assert FakeModelClient.instances[0].endpoint.model_name == "fake-chat"


def test_upload_reports_rule_parse_when_model_not_configured(db, tmp_path):
    fastapi_testclient = pytest.importorskip("fastapi.testclient")
    from bidcraft.api import create_app

    client = fastapi_testclient.TestClient(create_app())
    login = client.post("/auth/login", json={"username": "admin", "password": "test-admin"})
    assert login.status_code == 200
    health = client.get("/health").json()
    assert health["model_configured"] is False
    assert health["parse_llm"] is True
    project_id = client.post(
        "/projects", json={"name": "规则解析项目", "package": "weakcurrent-cabling"}
    ).json()["id"]
    source = tmp_path / "rule.txt"
    source.write_text(PROSE, encoding="utf-8")
    with source.open("rb") as handle:
        uploaded = client.post(
            f"/projects/{project_id}/sources",
            files={"file": ("rule.txt", handle, "text/plain")},
        )
    assert uploaded.status_code == 200, uploaded.text
    body = uploaded.json()
    assert body["parse_mode"] == "rule"
    assert body["llm_used"] is False
    assert body["llm"] is None
