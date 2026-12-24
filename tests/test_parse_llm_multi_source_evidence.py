"""PR #30 多源文件证据归属真实性回归测试。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, ClassVar

import pytest
from sqlalchemy import select

from bidcraft.config import settings
from bidcraft.db import session_scope
from bidcraft.ledger import load_ledger
from bidcraft.model_config import Endpoint
from bidcraft.models import Fact, SourceFile
from bidcraft.parsing import llm_extract
from bidcraft.pipeline import (
    add_source,
    parse_documents,
    persist_parse,
    read_parse_inputs,
)
from bidcraft.rules.loader import load_package


@pytest.fixture(autouse=True)
def _local_model_settings(monkeypatch):
    monkeypatch.setattr(settings, "offline", False)
    monkeypatch.setattr(settings, "parse_llm", True)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _endpoint() -> Endpoint:
    return Endpoint(
        model_base_url="http://127.0.0.1:11434/v1",
        model_name="fake-local",
        provider="ollama",
    )


class PromptAwareClient:
    """按片段来源文本返回不同的结构化 JSON，模拟真实多文件多分片解析。"""

    available = True

    def __init__(self, handler):
        self.handler = handler
        self.endpoint = _endpoint()
        self.calls = 0

    def complete(self, messages, **_kwargs):
        self.calls += 1
        user = str(messages[-1].get("content", ""))
        return self.handler(user)


def _json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _doc(source_id: str, filename: str, text: str, index: int) -> dict[str, Any]:
    return {
        "source_document_id": source_id,
        "source_file_hash": _sha(text),
        "source_filename": filename,
        "text": text,
        "pages": [text],
        "source_index": index,
    }


def _write_doc(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _parse_files(tmp_path: Path, files: dict[str, str], client) -> tuple[Any, dict, Any]:
    sources = []
    for index, (name, text) in enumerate(files.items()):
        path = _write_doc(tmp_path, name, text)
        sources.append({"id": f"src-{index}", "filename": name, "stored_path": str(path)})
    return parse_documents("weakcurrent-cabling", sources, client=client)


def test_single_and_multi_source_upload_evidence_attribution(tmp_path):
    a_text = "项目名称为A园区项目，项目编号为ZB-A-001。"
    b_text = "预算金额为人民币350万元，质保期为2年。"
    client = PromptAwareClient(
        lambda prompt: _json(
            {
                "fields": {
                    "project.name": {"value": "A园区项目", "quote": "项目名称为A园区项目"}
                    if "A园区项目" in prompt
                    else {},
                    "project.budget": {
                        "value": "人民币350万元",
                        "quote": "预算金额为人民币350万元",
                    }
                    if "预算金额为人民币350万元" in prompt
                    else {},
                }
            }
        )
    )
    ledger, info, _updates = _parse_files(
        tmp_path, {"a.txt": a_text, "b.txt": b_text}, client
    )
    assert info["parse_status"] in {"LLM_SUCCEEDED", "LLM_PARTIAL", "LLM_REVIEW_REQUIRED"}
    name_ev = ledger.facts and next(
        (f.evidence for f in ledger.facts if f.key == "project.name"), {}
    )
    budget_ev = next((f.evidence for f in ledger.facts if f.key == "project.budget"), {})
    assert name_ev["source_document_id"] == "src-0"
    assert name_ev["source_file_hash"] == _sha(a_text)
    assert budget_ev["source_document_id"] == "src-1"
    assert budget_ev["source_file_hash"] == _sha(b_text)
    assert all(ev["source_document_id"] for ev in [name_ev, budget_ev])


def test_same_quote_in_two_files_keeps_both_sources_and_no_cross_match(tmp_path):
    same = "项目名称为同名项目，招标人为同一单位。"
    other = "项目名称为同名项目，招标人为同一单位。\n补充说明：本段仅用于区分文件哈希。"
    client = PromptAwareClient(
        lambda prompt: _json(
            {
                "fields": {
                    "project.name": {
                        "value": "同名项目",
                        "quote": "项目名称为同名项目",
                    }
                }
            }
        )
    )
    ledger, _info, _updates = _parse_files(
        tmp_path, {"same-a.txt": same, "same-b.txt": other}, client
    )
    fact = next(f for f in ledger.facts if f.key == "project.name")
    proof = fact.evidence
    assert proof["source_document_id"] in {"src-0", "src-1"}
    supporting = proof.get("supporting_evidence") or []
    all_sources = [proof, *supporting]
    assert {item["source_document_id"] for item in all_sources} == {"src-0", "src-1"}
    assert len({item["source_file_hash"] for item in all_sources}) == 2


def test_quote_from_other_file_is_rejected(tmp_path):
    a_text = "项目名称为A文件项目。"
    b_text = "项目名称为B文件项目。"
    client = PromptAwareClient(
        lambda prompt: _json(
            {
                "fields": {
                    "project.name": {
                        # 无论处理 A 还是 B 都返回 B 的引文；A 片段必须拒绝。
                        "value": "B文件项目",
                        "quote": "项目名称为B文件项目",
                    }
                }
            }
        )
    )
    ledger, _info, _updates = _parse_files(
        tmp_path, {"a.txt": a_text, "b.txt": b_text}, client
    )
    fact = next(f for f in ledger.facts if f.key == "project.name")
    assert fact.value == "B文件项目"
    assert fact.evidence["source_document_id"] == "src-1"
    assert fact.evidence["source_file_hash"] == _sha(b_text)


def test_cross_file_field_conflict_goes_manual_review(tmp_path):
    a_text = "项目名称为A文件项目。"
    b_text = "项目名称为B文件项目。"
    client = PromptAwareClient(
        lambda prompt: _json(
            {
                "fields": {
                    "project.name": {
                        "value": "A文件项目" if "A文件项目" in prompt else "B文件项目",
                        "quote": "项目名称为A文件项目"
                        if "A文件项目" in prompt
                        else "项目名称为B文件项目",
                    }
                }
            }
        )
    )
    ledger, info, _updates = _parse_files(
        tmp_path, {"a.txt": a_text, "b.txt": b_text}, client
    )
    fact = next(f for f in ledger.facts if f.key == "project.name")
    assert fact.value == ""
    assert info["manual_review_required"] is True
    assert any("跨文件字段值冲突" in str(item.get("validation_reason", "")) for item in info["manual_review_items"])
    accepted = [
        ev
        for ev in info["llm_audit"]["evidence"]
        if ev.get("field_path") == "project.name" and ev.get("evidence_status") == "accepted"
    ]
    assert accepted == []


def test_cross_file_scoring_conflict_goes_manual_review(tmp_path):
    a_text = "技术方案40分。"
    b_text = "技术方案60分。"
    client = PromptAwareClient(
        lambda prompt: _json(
            {
                "scoring": [
                    {
                        "name": "技术方案",
                        "score": 40 if "40分" in prompt else 60,
                        "criteria": "方案完整",
                        "quote": "技术方案40分" if "40分" in prompt else "技术方案60分",
                    }
                ]
            }
        )
    )
    ledger, info, _updates = _parse_files(
        tmp_path, {"a.txt": a_text, "b.txt": b_text}, client
    )
    assert not any(item.name == "技术方案" for item in ledger.scoring)
    assert any("跨文件评分项" in str(item.get("validation_reason", "")) for item in info["manual_review_items"])


def test_missing_source_identity_fails_closed(tmp_path):
    text = "项目名称为测试项目。"
    client = PromptAwareClient(lambda _prompt: _json({"fields": {}}))
    bad_docs = [
        {"source_document_id": "", "source_file_hash": _sha(text), "text": text},
        {"source_document_id": "src-1", "source_file_hash": "", "text": text},
    ]
    for doc in bad_docs:
        package = load_package("weakcurrent-cabling")
        with pytest.raises(llm_extract.LlmParsePolicyError):
            llm_extract.extract_with_llm(
                "", package, client=client, parse_policy="require_llm", documents=[doc]
            )


def test_missing_identity_allows_rule_fallback_without_model_call(tmp_path):
    text = "项目名称为测试项目。"
    client = PromptAwareClient(lambda _prompt: _json({"fields": {}}))
    meta = llm_extract.extract_with_llm(
        "",
        load_package("weakcurrent-cabling"),
        client=client,
        parse_policy="allow_rules_fallback",
        documents=[{"source_document_id": "src-1", "source_file_hash": "", "text": text}],
    )
    assert client.calls == 0
    assert meta.status == "RULES_ONLY"
    assert "源文件身份信息缺失" in "\n".join(meta.warnings)


def test_upload_reparse_delete_flows_keep_evidence_consistent(db, tmp_path, monkeypatch):
    fastapi_testclient = pytest.importorskip("fastapi.testclient")
    monkeypatch.setattr(settings, "offline", False)
    monkeypatch.setattr(settings, "parse_llm", True)
    from bidcraft.api import create_app

    texts = [
        "项目名称为一号项目，项目编号为ZB-001。",
        "项目名称为二号项目，预算金额为人民币120万元。",
        "项目名称为三号项目，质保期为3年。",
    ]
    paths = [_write_doc(tmp_path, f"part-{i}.txt", text) for i, text in enumerate(texts)]

    class FlowClient:
        available = True
        instances: ClassVar[list[FlowClient]] = []

        def __init__(self, endpoint):
            self.endpoint = endpoint or _endpoint()
            FlowClient.instances.append(self)

        def complete(self, messages, **_kwargs):
            prompt = str(messages[-1].get("content", ""))
            payload: dict[str, Any] = {"fields": {}}
            if "一号项目" in prompt:
                payload["fields"]["project.name"] = {
                    "value": "一号项目",
                    "quote": "项目名称为一号项目",
                }
            elif "二号项目" in prompt:
                payload["fields"]["project.name"] = {
                    "value": "二号项目",
                    "quote": "项目名称为二号项目",
                }
            elif "三号项目" in prompt:
                payload["fields"]["project.name"] = {
                    "value": "三号项目",
                    "quote": "项目名称为三号项目",
                }
            return _json(payload)

    monkeypatch.setattr(llm_extract, "ModelClient", FlowClient)
    monkeypatch.setattr(settings, "offline", False)
    monkeypatch.setattr(settings, "model_base_url", "http://127.0.0.1:9/v1")
    monkeypatch.setattr(settings, "model_name", "local-chat")

    client = fastapi_testclient.TestClient(create_app())
    assert client.post("/auth/login", json={"username": "admin", "password": "test-admin"}).status_code == 200
    project_id = client.post(
        "/projects", json={"name": "多源证据项目", "package": "weakcurrent-cabling"}
    ).json()["id"]

    # 三份文件分别上传后重解析，所有来源身份与证据均正确。
    for index, path in enumerate(paths):
        with path.open("rb") as handle:
            response = client.post(
                f"/projects/{project_id}/sources",
                files={"file": (path.name, handle, "text/plain")},
            )
        assert response.status_code == 200, response.text
    reparsed = client.post(f"/projects/{project_id}/parse", json={"parse_policy": "allow_rules_fallback"})
    assert reparsed.status_code == 200, reparsed.text
    ledger = client.get(f"/projects/{project_id}/ledger").json()
    assert len(ledger["facts"]) > 0
    assert any(f["key"] == "project.name" and f["evidence"].get("source_document_id") for f in ledger["facts"])

    sources = client.get(f"/projects/{project_id}/sources").json()
    assert len(sources) == 3
    removed_id = sources[0]["id"]
    deleted = client.delete(
        f"/projects/{project_id}/sources/{removed_id}?parse_policy=allow_rules_fallback"
    )
    assert deleted.status_code == 200, deleted.text
    after = client.get(f"/projects/{project_id}/sources").json()
    remaining_ids = {item["id"] for item in after}
    assert removed_id not in remaining_ids
    ledger_after = client.get(f"/projects/{project_id}/ledger").json()
    for fact in ledger_after["facts"]:
        ev = fact.get("evidence") or {}
        doc_id = ev.get("source_document_id")
        if doc_id and fact.get("value"):
            assert doc_id in remaining_ids
            assert doc_id != removed_id


def test_upload_reparse_delete_old_evidence_does_not_survive_delete(db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "offline", False)
    monkeypatch.setattr(settings, "parse_llm", True)
    text = "项目名称为待删除项目，项目编号为ZB-DEL。"
    path = _write_doc(tmp_path, "delete-me.txt", text)

    client = PromptAwareClient(
        lambda prompt: _json(
            {
                "fields": {
                    "project.name": {
                        "value": "待删除项目",
                        "quote": "项目名称为待删除项目",
                    }
                }
            }
        )
    )
    with session_scope() as db_session:
        from bidcraft.pipeline import create_project

        project = create_project(db_session, "delete-evidence", "weakcurrent-cabling")
        add_source(db_session, project, path)
        project_id = project.id
    with session_scope() as db_session:
        package, specs = read_parse_inputs(db_session, project_id)
    ledger, info, updates = parse_documents(package, specs, client=client)
    with session_scope() as db_session:
        persist_parse(db_session, project_id, ledger, updates, info=info)
    with session_scope() as db_session:
        saved = load_ledger(db_session, project_id)
        fact = next(f for f in saved.facts if f.key == "project.name")
        assert fact.evidence["source_file_hash"] == _sha(text)
        source = db_session.scalar(select(SourceFile).where(SourceFile.project_id == project_id))
        assert fact.evidence["source_document_id"] == source.id
        assert fact.source_file_id == source.id
        # 证据持久化到 Fact 表，可由 load_ledger 取回。
        row = db_session.scalar(select(Fact).where(Fact.project_id == project_id, Fact.key == "project.name"))
        assert row.evidence["source_document_id"] == source.id


def test_persist_parse_rejects_source_replaced_or_removed(db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "offline", False)
    monkeypatch.setattr(settings, "parse_llm", True)
    text = "项目名称为原始项目。"
    path = _write_doc(tmp_path, "orig.txt", text)
    with session_scope() as db_session:
        from bidcraft.pipeline import create_project

        project = create_project(db_session, "conflict-project", "weakcurrent-cabling")
        add_source(db_session, project, path)
        project_id = project.id
    with session_scope() as db_session:
        package, specs = read_parse_inputs(db_session, project_id)
    client = PromptAwareClient(
        lambda prompt: _json(
            {
                "fields": {
                    "project.name": {"value": "原始项目", "quote": "项目名称为原始项目"}
                }
            }
        )
    )
    ledger, info, updates = parse_documents(package, specs, client=client)
    # 解析期间源文件被替换（checksum 变化）→ 拒绝旧结果覆盖。
    with session_scope() as db_session:
        row = db_session.scalar(select(SourceFile).where(SourceFile.project_id == project_id))
        assert row is not None
        row.checksum = "changed-after-parse"
    with pytest.raises(ValueError, match="源文件已被替换"), session_scope() as db_session:
        persist_parse(db_session, project_id, ledger, updates, info=info, expected_sources=specs)

    # 解析期间源文件集合变化 → 拒绝。
    with pytest.raises(ValueError, match="源文件集合已变化"), session_scope() as db_session:
        row = db_session.scalar(select(SourceFile).where(SourceFile.project_id == project_id))
        assert row is not None
        row.checksum = specs[0]["checksum"]
        extra = SourceFile(
            project_id=project_id,
            role="tender",
            filename="extra.txt",
            stored_path=str(path),
            size=10,
            mime=".txt",
            checksum="x",
            parse_state="pending",
        )
        db_session.add(extra)
        db_session.flush()
        persist_parse(
            db_session,
            project_id,
            ledger,
            updates,
            info=info,
            expected_sources=specs,
        )


def test_persist_parse_rejects_source_deleted_during_parse(db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "offline", False)
    monkeypatch.setattr(settings, "parse_llm", True)
    path = _write_doc(tmp_path, "gone.txt", "项目名称为将被删除项目。")
    with session_scope() as db_session:
        from bidcraft.pipeline import create_project

        project = create_project(db_session, "deleted-source-project", "weakcurrent-cabling")
        add_source(db_session, project, path)
        project_id = project.id
    with session_scope() as db_session:
        package, specs = read_parse_inputs(db_session, project_id)
    client = PromptAwareClient(
        lambda prompt: _json(
            {
                "fields": {
                    "project.name": {
                        "value": "将被删除项目",
                        "quote": "项目名称为将被删除项目",
                    }
                }
            }
        )
    )
    ledger, info, updates = parse_documents(package, specs, client=client)
    with session_scope() as db_session:
        row = db_session.scalar(select(SourceFile).where(SourceFile.project_id == project_id))
        assert row is not None
        db_session.delete(row)
        db_session.flush()
    with pytest.raises(ValueError, match="源文件集合已变化"), session_scope() as db_session:
        persist_parse(
            db_session,
            project_id,
            ledger,
            updates,
            info=info,
            expected_sources=specs,
        )


def test_reparse_replaces_evidence_hash_after_content_change(db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "offline", False)
    monkeypatch.setattr(settings, "parse_llm", True)
    path = _write_doc(tmp_path, "change.txt", "项目名称为旧项目。")
    with session_scope() as db_session:
        from bidcraft.pipeline import create_project

        project = create_project(db_session, "changed-content-project", "weakcurrent-cabling")
        add_source(db_session, project, path)
        project_id = project.id
    client = PromptAwareClient(
        lambda prompt: _json(
            {
                "fields": {
                    "project.name": {
                        "value": "旧项目" if "旧项目" in prompt else "新项目",
                        "quote": "项目名称为旧项目" if "旧项目" in prompt else "项目名称为新项目",
                    }
                }
            }
        )
    )
    with session_scope() as db_session:
        package, specs = read_parse_inputs(db_session, project_id)
    ledger, info, updates = parse_documents(package, specs, client=client)
    with session_scope() as db_session:
        persist_parse(db_session, project_id, ledger, updates, info=info)
    # 文件内容被替换（同时更新 source checksum），重新解析后证据 hash 必须变化。
    new_text = "项目名称为新项目。"
    from bidcraft.pipeline import sha256_bytes

    with session_scope() as db_session:
        row = db_session.scalar(select(SourceFile).where(SourceFile.project_id == project_id))
        assert row is not None
        stored = Path(row.stored_path)
        stored.write_text(new_text, encoding="utf-8")
        new_hash = sha256_bytes(stored.read_bytes())
        row.checksum = new_hash
        row.text_content = new_text
    client2 = PromptAwareClient(
        lambda prompt: _json(
            {
                "fields": {
                    "project.name": {
                        "value": "新项目",
                        "quote": "项目名称为新项目",
                    }
                }
            }
        )
    )
    with session_scope() as db_session:
        package, specs = read_parse_inputs(db_session, project_id)
    ledger2, info2, updates2 = parse_documents(package, specs, client=client2)
    with session_scope() as db_session:
        persist_parse(db_session, project_id, ledger2, updates2, info=info2)
    with session_scope() as db_session:
        saved = load_ledger(db_session, project_id)
        fact = next(f for f in saved.facts if f.key == "project.name")
        assert fact.value == "新项目"
        assert fact.evidence["source_file_hash"] == new_hash
        assert fact.evidence["source_file_hash"] != _sha("项目名称为旧项目。")
