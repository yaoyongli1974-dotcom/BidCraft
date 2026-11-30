"""Two-stage retrieval: algorithm rerank (layer 1) + model rerank (layer 2).

Layer 1 is the existing :func:`bidcraft.knowledge.rerank_hybrid` (RRF + freshness
signals). Layer 2 is an optional cross-encoder call that must never break the
result when unconfigured, offline, failing, or malformed.
"""

from __future__ import annotations

import json

import httpx
import pytest

from bidcraft.config import settings

pytest.importorskip("fastapi")


class FakeRerankServer:
    """OpenAI/Cohere-compatible ``/rerank`` stand-in keyed by document text."""

    def __init__(self, scores=None, *, status=200, malformed=False, fail_text=None):
        # scores: mapping of substring -> relevance_score (higher = more relevant)
        self.scores = dict(scores or {})
        self.status = status
        self.malformed = malformed
        self.fail_text = fail_text
        self.requests: list[dict] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        self.requests.append(body)
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {"message": "boom"}})
        if self.malformed:
            return httpx.Response(200, json={"unexpected": "shape"})
        documents = list(body.get("documents") or [])
        if self.fail_text is not None and any(self.fail_text in doc for doc in documents):
            return httpx.Response(500, json={"error": {"message": "boom"}})
        results = []
        for index, doc in enumerate(documents):
            score = 0.0
            for needle, value in self.scores.items():
                if needle in doc:
                    score = float(value)
                    break
            results.append({"index": index, "relevance_score": score})
        results.sort(key=lambda item: item["relevance_score"], reverse=True)
        # Some providers wrap results in ``data`` instead of ``results``.
        return httpx.Response(200, json={"results": results, "data": results})


def _patch_rerank(monkeypatch, server: FakeRerankServer) -> None:
    from bidcraft import knowledge

    def fake_post(url, **kwargs):
        kwargs.pop("timeout", None)
        request = httpx.Request("POST", url, **kwargs)
        response = httpx.MockTransport(server.handle).handle_request(request)
        response.request = request
        return response

    monkeypatch.setattr(knowledge.httpx, "post", fake_post)


def _rerank_settings(monkeypatch, **overrides) -> None:
    values = {
        "kb_rerank_enabled": True,
        "kb_rerank_candidates": 20,
        "kb_rerank_top_n": 0,
    }
    values.update(overrides)
    for key, value in values.items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(settings, "offline", False)


def _rerank_config(
    *, name="重排模型", model="rerank-main", is_default=True, enabled=True, base_url="http://fake/v1"
) -> str:
    from bidcraft.db import session_scope
    from bidcraft.models import ModelConfig

    with session_scope() as session:
        row = ModelConfig(
            name=name,
            kind="rerank",
            provider="openai",
            base_url=base_url,
            model=model,
            enabled=enabled,
            is_default=is_default,
        )
        session.add(row)
        session.flush()
        return row.id


def _make_local_kb(tmp_path, texts, *, name="技术库") -> str:
    from bidcraft.db import session_scope
    from bidcraft.knowledge import index_local
    from bidcraft.models import KnowledgeBase

    root = tmp_path / "kb"
    root.mkdir(exist_ok=True)
    for index, text in enumerate(texts):
        (root / f"doc{index}.md").write_text(text, encoding="utf-8")
    with session_scope() as session:
        kb = KnowledgeBase(name=name, kind="local", provider="local", location=str(root))
        session.add(kb)
        session.flush()
        index_local(session, kb)
        return kb.id


def test_resolve_rerank_endpoint_prefers_default_and_respects_offline(db, monkeypatch):
    from datetime import datetime

    from sqlalchemy import select

    from bidcraft.db import session_scope
    from bidcraft.model_config import resolve_rerank_endpoint
    from bidcraft.models import ModelConfig

    _rerank_settings(monkeypatch)
    monkeypatch.setattr(settings, "offline", True)
    with session_scope() as session:
        assert resolve_rerank_endpoint(session) is None

    monkeypatch.setattr(settings, "offline", False)
    _rerank_config(name="旧重排", model="rerank-old", is_default=False, base_url="http://old/v1")
    # Give the older row an earlier updated_at so the non-default fallback is deterministic.
    with session_scope() as session:
        row = session.scalar(select(ModelConfig).where(ModelConfig.model == "rerank-old"))
        row.updated_at = datetime(2026, 1, 1)
    _rerank_config(name="新重排", model="rerank-new", is_default=False, base_url="http://new/v1")
    with session_scope() as session:
        endpoint = resolve_rerank_endpoint(session)
    assert endpoint is not None
    assert endpoint.model_name == "rerank-new"

    _rerank_config(name="默认重排", model="rerank-main", is_default=True, base_url="http://main/v1")
    with session_scope() as session:
        endpoint = resolve_rerank_endpoint(session)
    assert endpoint is not None
    assert endpoint.model_name == "rerank-main"


def test_resolve_rerank_endpoint_has_no_env_fallback(db, monkeypatch):
    from bidcraft.db import session_scope
    from bidcraft.model_config import resolve_rerank_endpoint

    _rerank_settings(monkeypatch)
    monkeypatch.setattr(settings, "model_base_url", "http://env.example/v1")
    monkeypatch.setattr(settings, "model_name", "env-chat")
    with session_scope() as session:
        assert resolve_rerank_endpoint(session) is None


def test_rerank_with_model_reorders_candidates(db, tmp_path, monkeypatch):
    from bidcraft import knowledge
    from bidcraft.db import session_scope

    _rerank_settings(monkeypatch)
    _rerank_config()
    server = FakeRerankServer(scores={"闸门": 0.95, "线缆": 0.1})
    _patch_rerank(monkeypatch, server)
    kb_id = _make_local_kb(tmp_path, ["双绞线缆说明书", "电动闸门安装规范"])

    with session_scope() as session:
        hits = knowledge.search(session, "线缆 闸门 安装 规范", limit=2, kb_ids=[kb_id])

    assert [hit.text for hit in hits] == ["电动闸门安装规范", "双绞线缆说明书"]
    assert server.requests
    body = server.requests[0]
    assert body["model"] == "rerank-main"
    assert body["query"] == "线缆 闸门 安装 规范"
    assert len(body["documents"]) == 2
    # Layer-2 score is recorded without destroying layer-1 diagnostics.
    assert hits[0].rerank_score == pytest.approx(0.95)
    assert hits[0].score_components.get("algo_rerank") is not None


def test_rerank_with_model_respects_top_n_cap(db, tmp_path, monkeypatch):
    from bidcraft import knowledge
    from bidcraft.db import session_scope

    _rerank_settings(monkeypatch, kb_rerank_top_n=1)
    _rerank_config()
    server = FakeRerankServer(scores={"闸门": 1.0})
    _patch_rerank(monkeypatch, server)
    kb_id = _make_local_kb(tmp_path, ["双绞线缆说明书", "电动闸门安装规范"])

    with session_scope() as session:
        hits = knowledge.search(session, "线缆 闸门 安装 规范", limit=2, kb_ids=[kb_id])
    assert len(hits) == 1
    assert hits[0].text == "电动闸门安装规范"


def test_rerank_candidates_limit_controls_model_cost(db, tmp_path, monkeypatch):
    from bidcraft import knowledge
    from bidcraft.db import session_scope

    _rerank_settings(monkeypatch, kb_rerank_candidates=1)
    _rerank_config()
    server = FakeRerankServer(scores={"线缆": 1.0})
    _patch_rerank(monkeypatch, server)
    texts = ["双绞线缆说明书", "电动闸门安装规范", "机柜配线方案"]
    kb_id = _make_local_kb(tmp_path, texts)

    with session_scope() as session:
        knowledge.search(session, "线缆", limit=3, kb_ids=[kb_id])
    assert len(server.requests[0]["documents"]) == 1


def test_rerank_without_model_falls_back_to_algorithm(db, tmp_path, monkeypatch):
    from bidcraft import knowledge
    from bidcraft.db import session_scope

    _rerank_settings(monkeypatch)
    kb_id = _make_local_kb(tmp_path, ["双绞线缆说明书", "电动闸门安装规范"])
    server = FakeRerankServer()
    _patch_rerank(monkeypatch, server)

    with session_scope() as session:
        hits = knowledge.search(session, "线缆", limit=2, kb_ids=[kb_id])
    assert hits
    assert server.requests == []
    assert all(hit.rerank_score is not None for hit in hits)


def test_rerank_offline_falls_back(db, tmp_path, monkeypatch):
    from bidcraft import knowledge
    from bidcraft.db import session_scope

    _rerank_settings(monkeypatch)
    monkeypatch.setattr(settings, "offline", True)
    _rerank_config()
    server = FakeRerankServer()
    _patch_rerank(monkeypatch, server)
    kb_id = _make_local_kb(tmp_path, ["双绞线缆说明书", "电动闸门安装规范"])

    with session_scope() as session:
        hits = knowledge.search(session, "线缆", limit=2, kb_ids=[kb_id])
    assert hits
    assert server.requests == []


def test_rerank_failure_falls_back_to_algorithm_order(db, tmp_path, monkeypatch):
    from bidcraft import knowledge
    from bidcraft.db import session_scope

    _rerank_settings(monkeypatch)
    _rerank_config()
    kb_id = _make_local_kb(tmp_path, ["双绞线缆说明书", "网线面板"])

    server = FakeRerankServer(fail_text="双绞")
    _patch_rerank(monkeypatch, server)
    with session_scope() as session:
        baseline = [hit.text for hit in knowledge.search(session, "网线", limit=2, kb_ids=[kb_id])]

    server = FakeRerankServer(status=503)
    _patch_rerank(monkeypatch, server)
    with session_scope() as session:
        degraded = [hit.text for hit in knowledge.search(session, "网线", limit=2, kb_ids=[kb_id])]
    assert degraded == baseline

    server = FakeRerankServer(malformed=True)
    _patch_rerank(monkeypatch, server)
    with session_scope() as session:
        malformed = [hit.text for hit in knowledge.search(session, "网线", limit=2, kb_ids=[kb_id])]
    assert malformed == baseline


def test_rerank_disabled_skips_model(db, tmp_path, monkeypatch):
    from bidcraft import knowledge
    from bidcraft.db import session_scope

    _rerank_settings(monkeypatch, kb_rerank_enabled=False)
    _rerank_config()
    server = FakeRerankServer()
    _patch_rerank(monkeypatch, server)
    kb_id = _make_local_kb(tmp_path, ["双绞线缆说明书", "电动闸门安装规范"])

    with session_scope() as session:
        hits = knowledge.search(session, "线缆", limit=2, kb_ids=[kb_id])
    assert hits
    assert server.requests == []


def test_admin_accepts_rerank_kind_and_rejects_ollama():
    from fastapi.testclient import TestClient

    from bidcraft.api import create_app

    client = TestClient(create_app())
    assert client.post("/auth/login", json={"username": "admin", "password": "test-admin"}).status_code == 200
    created = client.post(
        "/admin/models",
        json={
            "name": "管理端重排模型",
            "kind": "rerank",
            "provider": "openai",
            "base_url": "http://fake/v1",
            "model": "rerank-main",
            "is_default": True,
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["kind"] == "rerank"
    rejected = client.post(
        "/admin/models",
        json={
            "name": "Ollama 重排",
            "kind": "rerank",
            "provider": "ollama",
            "base_url": "http://fake",
            "model": "bge-reranker",
        },
    )
    assert rejected.status_code == 400


def test_test_model_rerank_uses_rerank_endpoint(db, monkeypatch):
    from bidcraft import model_config as model_config_module
    from bidcraft.config import settings
    from bidcraft.db import session_scope
    from bidcraft.model_config import test_model
    from bidcraft.models import ModelConfig

    monkeypatch.setattr(settings, "offline", False)
    server = FakeRerankServer()
    _patch_rerank(monkeypatch, server)
    # test_model probes GET /models first; a 404 falls through to the kind-specific test.
    monkeypatch.setattr(
        model_config_module.httpx,
        "get",
        lambda *args, **kwargs: httpx.Response(404),
    )

    with session_scope() as session:
        row = ModelConfig(
            name="重排",
            kind="rerank",
            provider="openai",
            base_url="http://fake/v1/rerank",
            model="rerank-main",
        )
        session.add(row)
        session.flush()
        ok, message, _ = test_model(row)
    assert ok is True, message
    assert "重排接口" in message
    assert server.requests
