"""PostgreSQL 下多源文件证据归属与 evidence JSON 持久化验证（真实 PG）。"""

from __future__ import annotations

import hashlib
import json

import pytest
from sqlalchemy import select

from bidcraft.config import settings
from bidcraft.db import session_scope
from bidcraft.ledger import load_ledger
from bidcraft.model_config import Endpoint
from bidcraft.models import Fact, SourceFile
from bidcraft.pipeline import (
    add_source,
    create_project,
    parse_documents,
    persist_parse,
    read_parse_inputs,
)

pytest.importorskip("psycopg")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_pg_multi_source_evidence_json_roundtrip(pg_engine, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "offline", False)
    monkeypatch.setattr(settings, "parse_llm", True)
    text_a = "项目名称为A项目，项目编号为ZB-PG-A。"
    text_b = "预算金额为人民币120万元，质保期为2年。"
    a_path = tmp_path / "a.txt"
    b_path = tmp_path / "b.txt"
    a_path.write_text(text_a, encoding="utf-8")
    b_path.write_text(text_b, encoding="utf-8")

    class PgClient:
        available = True
        endpoint = Endpoint(
            model_base_url="http://127.0.0.1:11434/v1",
            model_name="fake-local",
            provider="ollama",
        )

        def complete(self, messages, **_kwargs):
            prompt = str(messages[-1].get("content", ""))
            if "A项目" in prompt:
                return json.dumps(
                    {
                        "fields": {
                            "project.name": {
                                "value": "A项目",
                                "quote": "项目名称为A项目",
                            }
                        }
                    },
                    ensure_ascii=False,
                )
            return json.dumps(
                {
                    "fields": {
                        "project.budget": {
                            "value": "人民币120万元",
                            "quote": "预算金额为人民币120万元",
                        }
                    }
                },
                ensure_ascii=False,
            )

    with session_scope() as db:
        project = create_project(db, "多源 PG 证据项目", "weakcurrent-cabling")
        add_source(db, project, a_path)
        add_source(db, project, b_path)
        project_id = project.id
    with session_scope() as db:
        package, specs = read_parse_inputs(db, project_id)
    ledger, info, updates = parse_documents(package, specs, client=PgClient())
    with session_scope() as db:
        persist_parse(db, project_id, ledger, updates, info=info)
    with session_scope() as db:
        saved = load_ledger(db, project_id)
        name_fact = next(f for f in saved.facts if f.key == "project.name")
        budget_fact = next(f for f in saved.facts if f.key == "project.budget")
        assert name_fact.evidence["source_file_hash"] == _sha(text_a)
        assert budget_fact.evidence["source_file_hash"] == _sha(text_b)
        assert name_fact.evidence["source_document_id"] != budget_fact.evidence["source_document_id"]
        source_ids = set(db.scalars(select(SourceFile.id).where(SourceFile.project_id == project_id)))
        assert name_fact.evidence["source_document_id"] in source_ids
        assert budget_fact.evidence["source_document_id"] in source_ids
        facts = list(db.scalars(select(Fact).where(Fact.project_id == project_id)))
        for fact in facts:
            if fact.value:
                assert isinstance(fact.evidence, dict)
                assert fact.evidence.get("source_document_id")
                assert fact.evidence.get("source_file_hash")
