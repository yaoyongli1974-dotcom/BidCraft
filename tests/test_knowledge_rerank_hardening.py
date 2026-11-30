"""Reranker hardening: strict score isolation, budgets, diagnostics and probes.

All model traffic in this module is served by local, compatible fakes. The only
real-inference test is skipped unless ``BIDCRAFT_RERANK_PROBE_URL`` is provided;
skipping is an explicit NOT VERIFIED signal, never a simulated success.
"""

from __future__ import annotations

import json
import os
import threading
import time

import httpx
import pytest

from bidcraft.config import settings
from bidcraft.model_config import Endpoint

pytest.importorskip("fastapi")

REASONS = {
    "disabled",
    "offline",
    "not_configured",
    "no_candidates",
    "budget_exceeded",
    "timeout",
    "connection_error",
    "http_error",
    "invalid_response",
    "duplicate_index",
    "out_of_range_index",
    "invalid_score",
    "missing_candidates",
    "unexpected_ordering",
    "internal_error",
}
NINE_FIELDS = {
    "reranker_enabled",
    "reranker_model",
    "reranker_attempted",
    "reranker_succeeded",
    "reranker_fallback",
    "reranker_fallback_reason",
    "candidate_count",
    "reranker_latency_ms",
    "truncated_candidate_count",
}


def _settings(monkeypatch, **overrides):
    values = {
        "kb_rerank_enabled": True,
        "kb_rerank_candidates": 20,
        "kb_rerank_top_n": 0,
        "kb_rerank_max_chars_per_doc": 1200,
        "kb_rerank_max_total_chars": 6000,
        "kb_rerank_max_batch_candidates": 8,
        "kb_rerank_max_concurrency": 2,
        "kb_rerank_connect_timeout": 0.2,
        "kb_rerank_read_timeout": 0.5,
        "kb_rerank_max_request_bytes": 1024 * 1024,
    }
    values.update(overrides)
    for key, value in values.items():
        monkeypatch.setattr(settings, key, value)
    monkeypatch.setattr(settings, "offline", False)


def _endpoint(**options) -> Endpoint:
    return Endpoint(
        model_base_url="http://fake/v1/rerank",
        model_name="rerank-test",
        model_api_key="secret-token",
        model_timeout=0.4,
        model_options=options,
    )


def _passages(
    count: int = 2, *, text: str = "普通候选文本", heading: str = "标题", algo_score: bool = False
):
    from bidcraft.knowledge import Passage

    return [
        Passage(
            kb="kb",
            source=f"doc-{index}",
            text=f"{text}-{index}",
            score=float(count - index),
            heading=f"{heading}-{index}",
            score_components={"algo": float(index)},
            rerank_score=float(count - index) if algo_score else None,
        )
        for index in range(count)
    ]


def _patch_post(monkeypatch, handler) -> None:
    from bidcraft import knowledge

    def fake_post(url, **kwargs):
        kwargs.pop("timeout", None)
        request = httpx.Request("POST", url, **kwargs)
        response = httpx.MockTransport(handler).handle_request(request)
        response.request = request
        return response

    monkeypatch.setattr(knowledge.httpx, "post", fake_post)


def _scored_handler(scores: dict[str, float], *, wrapper: str = "results"):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        results = []
        for index, document in enumerate(body.get("documents") or []):
            score = 0.0
            for needle, value in scores.items():
                if needle in document:
                    score = float(value)
                    break
            results.append({"index": index, "relevance_score": score})
        results.sort(key=lambda item: item["relevance_score"], reverse=True)
        return httpx.Response(200, json={wrapper: results})

    return handler


_UNSET = object()


def _rerank(query="阻燃线缆", count=2, endpoint=_UNSET, details=None, passages=None):
    from bidcraft.knowledge import rerank_with_model

    return rerank_with_model(
        None,
        query,
        passages if passages is not None else _passages(count),
        top_n=count,
        endpoint=_endpoint() if endpoint is _UNSET else endpoint,
        diagnostics=details,
    )


def test_compatible_server_end_to_end_and_diagnostics(monkeypatch):
    _settings(monkeypatch)
    seen: list[dict] = []
    handler = _scored_handler({"闸门": 0.95, "普通": 0.1})

    def capture(request):
        seen.append(json.loads(request.content))
        return handler(request)

    _patch_post(monkeypatch, capture)
    details: dict = {}
    passages = _passages(2, text="普通候选文本", algo_score=True)
    passages[1] = passages[1].__class__(**{**passages[1].__dict__, "text": "电动闸门安装规范"})
    result = _rerank("闸门 安装", endpoint=_endpoint(), details=details, passages=passages)

    assert [item.text for item in result] == ["电动闸门安装规范", "普通候选文本-0"]
    assert result[0].rerank_score == pytest.approx(0.95)
    assert result[0].score_components["algo_rerank"] == pytest.approx(1.0)
    assert seen and seen[0]["model"] == "rerank-test"
    assert seen[0]["top_n"] == 2
    assert set(details) == NINE_FIELDS
    assert details["reranker_enabled"] is True
    assert details["reranker_attempted"] is True
    assert details["reranker_succeeded"] is True
    assert details["reranker_fallback"] is False
    assert details["reranker_fallback_reason"] == ""
    assert details["candidate_count"] == 2
    assert details["reranker_latency_ms"] >= 0
    assert json.dumps(details, ensure_ascii=False).find("secret-token") == -1


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ('{"results":[{"index":0,"relevance_score":NaN},{"index":1,"relevance_score":0.5}]}',
         "invalid_score"),
        ('{"results":[{"index":0,"relevance_score":Infinity},{"index":1,"relevance_score":0.5}]}',
         "invalid_score"),
        ('{"results":[{"index":0,"relevance_score":"high"},{"index":1,"relevance_score":0.5}]}',
         "invalid_score"),
        ('{"results":[{"index":0,"relevance_score":null},{"index":1,"relevance_score":0.5}]}',
         "invalid_score"),
        ('{"results":[{"index":0,"relevance_score":2.5},{"index":1,"relevance_score":0.5}]}',
         "invalid_score"),
        ('{"results":[{"index":0,"relevance_score":-0.1},{"index":1,"relevance_score":0.5}]}',
         "invalid_score"),
    ],
)
def test_invalid_scores_are_isolated(monkeypatch, raw, reason):
    _settings(monkeypatch)
    _patch_post(monkeypatch, lambda request: httpx.Response(200, text=raw))
    details: dict = {}
    original = _passages(2)
    result = _rerank(details=details, passages=original)

    assert [item.text for item in result] == [item.text for item in original]
    assert all(item.rerank_score is None for item in result)
    assert details["reranker_fallback_reason"] == reason
    assert details["reranker_fallback"] is True
    assert details["reranker_succeeded"] is False


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        ({"results": [{"index": 0, "relevance_score": 0.9},
                      {"index": 0, "relevance_score": 0.1}]}, "duplicate_index"),
        ({"results": [{"index": 9, "relevance_score": 0.9},
                      {"index": 1, "relevance_score": 0.1}]}, "out_of_range_index"),
        ({"results": [{"index": True, "relevance_score": 0.9},
                      {"index": 1, "relevance_score": 0.1}]}, "out_of_range_index"),
        ({"results": [{"index": "0", "relevance_score": 0.9},
                      {"index": 1, "relevance_score": 0.1}]}, "out_of_range_index"),
        ({"results": [0, {"index": 1, "relevance_score": 0.1}]}, "invalid_response"),
        ({"unexpected": "shape"}, "invalid_response"),
        ([{"index": 0, "relevance_score": 0.9}], "invalid_response"),
    ],
)
def test_invalid_envelope_and_index_are_isolated(monkeypatch, payload, reason):
    _settings(monkeypatch)
    _patch_post(monkeypatch, lambda request: httpx.Response(200, json=payload))
    details: dict = {}
    original = _passages(2)
    result = _rerank(details=details, passages=original)

    assert [item.text for item in result] == [item.text for item in original]
    assert all(item.rerank_score is None for item in result)
    assert details["reranker_fallback_reason"] == reason


def test_missing_and_partial_candidates_fall_back_as_a_whole(monkeypatch):
    _settings(monkeypatch)
    payload = {"results": [{"index": 0, "relevance_score": 1.0}]}
    _patch_post(monkeypatch, lambda request: httpx.Response(200, json=payload))
    details: dict = {}
    original = _passages(3)
    result = _rerank(count=3, details=details, passages=original)

    assert [item.text for item in result] == [item.text for item in original]
    assert all(item.rerank_score is None for item in result)
    assert details["reranker_fallback_reason"] == "missing_candidates"


@pytest.mark.parametrize(
    ("handler", "reason"),
    [
        (lambda request: (_ for _ in ()).throw(httpx.ReadTimeout("slow")), "timeout"),
        (lambda request: (_ for _ in ()).throw(httpx.ConnectError("down")), "connection_error"),
        (lambda request: httpx.Response(503, json={"error": "boom"}), "http_error"),
        (lambda request: httpx.Response(200, text="not json"), "invalid_response"),
        (lambda request: (_ for _ in ()).throw(ValueError("bad json")), "invalid_response"),
        (lambda request: (_ for _ in ()).throw(RuntimeError("unexpected")), "internal_error"),
    ],
)
def test_transport_failures_fall_back_with_stable_reason(monkeypatch, handler, reason):
    _settings(monkeypatch)
    _patch_post(monkeypatch, handler)
    details: dict = {}
    original = _passages(2)
    result = _rerank(details=details, passages=original)

    assert [item.text for item in result] == [item.text for item in original]
    assert details["reranker_fallback_reason"] == reason
    assert details["reranker_fallback"] is True
    assert details["reranker_attempted"] is True


def test_long_chinese_text_is_budgeted_without_dropping_candidates(monkeypatch):
    _settings(monkeypatch, kb_rerank_max_chars_per_doc=120, kb_rerank_max_total_chars=300,
              kb_rerank_max_batch_candidates=2)
    bodies: list[dict] = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return _scored_handler({"阻燃": 0.9})(request)

    _patch_post(monkeypatch, handler)
    long_text = ("前缀说明" * 200) + "阻燃线缆施工要求" + ("补充说明" * 200)
    passages = _passages(3, text=long_text, heading="线缆章节")
    details: dict = {}
    result = _rerank("阻燃线缆", count=3, details=details, passages=passages)

    documents = [document for body in bodies for document in body["documents"]]
    assert len(result) == 3
    assert len(documents) == 3  # 分批但不静默删除任何候选
    assert len(bodies) == 2  # 2 + 1
    assert all(len(document) <= 120 for document in documents)
    assert all(document.startswith("线缆章节-") for document in documents)
    assert any("阻燃" in document for document in documents)
    assert all(document.encode("utf-8").decode("utf-8") == document for document in documents)
    assert "…" in "".join(documents)
    assert details["truncated_candidate_count"] == 3
    assert details["reranker_succeeded"] is True


def test_per_candidate_byte_budget_exceeded_falls_back(monkeypatch):
    _settings(monkeypatch)
    calls: list[dict] = []
    _patch_post(monkeypatch, lambda request: calls.append(json.loads(request.content)))
    details: dict = {}
    passages = _passages(1, text="阻燃" * 400)
    result = _rerank(endpoint=_endpoint(max_chars_per_candidate=1000, max_request_bytes=1024),
                     details=details, passages=passages)

    assert [item.text for item in result] == [item.text for item in passages]
    assert calls == []
    assert details["reranker_fallback_reason"] == "budget_exceeded"


def test_model_options_score_range_and_wrapper_are_honoured(monkeypatch):
    _settings(monkeypatch)
    def handler(request):
        count = len(json.loads(request.content).get("documents") or [])
        data = [{"index": index, "relevance_score": 5.0 - index} for index in range(count)]
        return httpx.Response(200, json={"data": data})

    _patch_post(monkeypatch, handler)
    details: dict = {}
    result = _rerank(endpoint=_endpoint(score_min=0, score_max=10, max_batch_candidates=1),
                     details=details)

    assert result[0].rerank_score == pytest.approx(5.0)
    assert details["reranker_succeeded"] is True


def test_concurrent_requests_are_bounded(monkeypatch):
    _settings(monkeypatch, kb_rerank_max_concurrency=2)
    lock = threading.Lock()
    active = 0
    peak = 0

    def handler(request):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        return _scored_handler({"普通": 0.5})(request)

    _patch_post(monkeypatch, handler)
    errors: list[BaseException] = []

    def run():
        try:
            details: dict = {}
            result = _rerank(details=details)
            assert len(result) == 2
        except Exception as exc:  # noqa: BLE001 - 线程内异常需上报主线程
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert peak <= 2


@pytest.mark.parametrize(
    ("enabled", "offline", "endpoint", "reason"),
    [
        (False, False, True, "disabled"),
        (True, True, True, "offline"),
        (True, False, False, "not_configured"),
        (True, False, None, "not_configured"),
    ],
)
def test_switch_consistency_falls_back_without_attempt(
    monkeypatch, enabled, offline, endpoint, reason
):
    _settings(monkeypatch, kb_rerank_enabled=enabled)
    monkeypatch.setattr(settings, "offline", offline)
    calls: list[dict] = []
    _patch_post(monkeypatch, lambda request: calls.append(json.loads(request.content)))
    details: dict = {}
    target = (_endpoint() if endpoint is True else
              Endpoint(model_name="rerank-test") if endpoint is False else None)
    original = _passages(2)
    result = _rerank(endpoint=target, details=details, passages=original)

    assert [item.text for item in result] == [item.text for item in original]
    assert calls == []
    assert details["reranker_attempted"] is False
    assert details["reranker_fallback"] is True
    assert details["reranker_fallback_reason"] == reason
    assert details["candidate_count"] == 2


def test_diagnostics_reason_is_normalised_and_sanitized():
    from bidcraft.knowledge import rerank_diagnostics

    details = rerank_diagnostics(reason="数据库密码是 secret-token", model="rerank-test")
    assert set(details) == NINE_FIELDS
    assert details["reranker_fallback_reason"] == "internal_error"
    assert details["reranker_fallback_reason"] in REASONS
    assert "secret" not in json.dumps(details, ensure_ascii=False)


@pytest.mark.parametrize("reversed_order", [False, True])
def test_probe_validates_real_inference_direction(db, monkeypatch, reversed_order):
    from bidcraft.db import session_scope
    from bidcraft.knowledge import probe_rerank_inference
    from bidcraft.models import ModelConfig

    _settings(monkeypatch)
    scores = {"会议": 0.9, "阻燃": 0.1} if reversed_order else {"阻燃": 0.9, "会议": 0.1}
    _patch_post(monkeypatch, _scored_handler(scores))
    with session_scope() as session:
        row = ModelConfig(
            name="探针模型", kind="rerank", provider="openai",
            base_url="http://fake/v1", model="rerank-probe", is_default=True,
        )
        session.add(row)
        session.flush()
        model_id = row.id

    with session_scope() as session:
        report = probe_rerank_inference(session, model_id=model_id)

    assert report["mode"] == "real_inference"
    assert report["candidate_count"] == 2
    assert report["model"] == "rerank-probe"
    if reversed_order:
        assert report["ok"] is False
        assert report["ordering_confirmed"] is False
        assert report["failure_reason"] == "unexpected_ordering"
    else:
        assert report["ok"] is True
        assert report["ordering_confirmed"] is True
        assert report["failure_reason"] == ""
        assert report["returned_count"] == 2
    assert "secret" not in json.dumps(report, ensure_ascii=False)


def test_admin_probe_route_requires_rerank_model(db, monkeypatch):
    from fastapi.testclient import TestClient

    from bidcraft.api import create_app
    from bidcraft.db import session_scope
    from bidcraft.models import ModelConfig

    _settings(monkeypatch)
    _patch_post(monkeypatch, _scored_handler({"阻燃": 0.9}))
    client = TestClient(create_app())
    assert client.post(
        "/auth/login", json={"username": "admin", "password": "test-admin"}
    ).status_code == 200

    with session_scope() as session:
        rerank = ModelConfig(
            name="路由探针重排", kind="rerank", provider="openai",
            base_url="http://fake/v1", model="rerank-probe",
        )
        chat = ModelConfig(
            name="路由探针聊天", kind="chat", provider="openai",
            base_url="http://fake/v1", model="chat-probe",
        )
        session.add_all([rerank, chat])
        session.flush()
        rerank_id, chat_id = rerank.id, chat.id

    response = client.post(f"/admin/models/{rerank_id}/rerank-probe")
    assert response.status_code == 200, response.text
    assert response.json()["ok"] is True
    assert client.post(f"/admin/models/{chat_id}/rerank-probe").status_code == 400
    assert client.post("/admin/models/not-exists/rerank-probe").status_code == 404


def test_search_level_diagnostics_match_direct_switch(db, tmp_path, monkeypatch):
    from bidcraft import knowledge
    from bidcraft.db import session_scope

    _settings(monkeypatch, kb_rerank_enabled=False)
    with session_scope() as session:
        result = knowledge.search(session, "线缆", limit=2, with_diagnostics=True)
    assert set(result.diagnostics["rerank"]) == NINE_FIELDS
    assert result.diagnostics["rerank"]["reranker_fallback_reason"] == "disabled"


def test_real_inference_not_executed_is_explicitly_not_verified(monkeypatch):
    url = os.environ.get("BIDCRAFT_RERANK_PROBE_URL", "").strip()
    if not url:
        pytest.skip("NOT VERIFIED: 未提供 BIDCRAFT_RERANK_PROBE_URL，未执行真实模型推理；"
                    "禁止以模拟分数冒充效果证据")
    _settings(monkeypatch)
    endpoint = Endpoint(
        model_base_url=url,
        model_name=os.environ.get("BIDCRAFT_RERANK_PROBE_MODEL", ""),
        model_api_key=os.environ.get("BIDCRAFT_RERANK_PROBE_KEY", ""),
    )
    details: dict = {}
    passages = _passages(2, text="普通候选文本")
    passages[1] = passages[1].__class__(**{**passages[1].__dict__, "text": "阻燃线缆技术规范"})
    result = _rerank("阻燃线缆", endpoint=endpoint, details=details, passages=passages)
    assert details["reranker_attempted"] is True
    if details["reranker_succeeded"]:
        assert result[0].text == "阻燃线缆技术规范"
    else:
        pytest.fail(f"真实推理失败: {details['reranker_fallback_reason']}")
