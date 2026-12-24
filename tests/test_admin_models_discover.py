"""管理端模型参数发现：读取模型 ID、名称与上下文/输出限制。"""

from __future__ import annotations

import json

import httpx
import pytest

pytest.importorskip("fastapi")


def _authorize_discovery(monkeypatch, *endpoints: str) -> None:
    from bidcraft.config import settings

    monkeypatch.setattr(settings, "offline", False)
    monkeypatch.setattr(settings, "model_discovery_allow_external", True)
    monkeypatch.setattr(settings, "model_discovery_allowed_providers", "openai,ollama")
    monkeypatch.setattr(
        settings,
        "model_discovery_allowed_endpoints",
        ",".join(endpoints or ("https://api.example.com/v1",)),
    )


def _mock_discovery(monkeypatch, handler):
    """Route discovery through a pinned mock client without touching real DNS/HTTP."""
    from bidcraft import model_config as model_config_module

    class _Adapter:
        resolve = staticmethod(
            lambda host, port: [(10, 1, 6, "", ("127.0.0.1", port))]
        )

        @staticmethod
        def client(addresses, request_timeout):
            return httpx.Client(
                transport=httpx.MockTransport(handler),
                follow_redirects=False,
                timeout=request_timeout,
            )

    monkeypatch.setattr(model_config_module, "DiscoveryNetworkAdapter", _Adapter)


def _client():
    from fastapi.testclient import TestClient

    from bidcraft.api import create_app

    client = TestClient(create_app())
    assert (
        client.post("/auth/login", json={"username": "admin", "password": "test-admin"}).status_code
        == 200
    )
    return client


def test_discover_openai_compatible_models_returns_metadata_without_key(db, monkeypatch):

    seen: dict = {}

    def handler(request: httpx.Request):
        seen["url"] = str(request.url)
        seen["headers"] = dict(request.headers)
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "acme-chat",
                        "name": "Acme Chat",
                        "context_length": "128k",
                        "max_completion_tokens": 8192,
                        "owned_by": "acme",
                    },
                    {
                        "id": "acme-long",
                        "top_provider": {
                            "context_length": 32000,
                            "max_completion_tokens": 4096,
                        },
                        "owned_by": "acme",
                    },
                ]
            },
        )

    _authorize_discovery(monkeypatch)
    _mock_discovery(monkeypatch, handler)
    client = _client()
    secret = "sk-discover-super-secret"
    response = client.post(
        "/admin/models/discover",
        json={
            "base_url": "https://api.example.com/v1",
            "api_key": secret,
            "provider": "openai",
            "kind": "chat",
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is True
    assert seen["url"] == "https://api.example.com/v1/models"
    assert seen["headers"]["authorization"] == f"Bearer {secret}"
    assert secret not in response.text
    first = payload["models"][0]
    assert first["id"] == "acme-chat"
    assert first["name"] == "Acme Chat"
    assert first["context_length"] == 128000
    assert first["max_output_tokens"] == 8192
    assert first["owned_by"] == "acme"
    assert first["metadata_source"] == "endpoint_metadata"
    assert first["context_length_status"] == "REPORTED"
    assert first["metadata"]["owned_by"] == "acme"
    assert payload["models"][1]["context_length"] == 32000
    assert payload["models"][1]["max_output_tokens"] == 4096


def test_discover_ollama_probes_show_for_context_length(db, monkeypatch):

    seen_posts: list[dict] = []

    def handler(request: httpx.Request):
        url = str(request.url)
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": "qwen3:32b",
                            "display_name": "Qwen 3 32B",
                            "details": {
                                "family": "qwen3",
                                "parameter_size": "32B",
                                "quantization_level": "Q4_K_M",
                            },
                        }
                    ]
                },
            )
        seen_posts.append({"url": url, "json": json.loads(request.content)})
        if url.endswith("/api/show"):
            return httpx.Response(
                200,
                json={
                    "model_info": {"qwen3.context_length": 131072},
                    "capabilities": ["completion", "tools"],
                },
            )
        raise AssertionError(f"unexpected POST {url}")

    _authorize_discovery(monkeypatch, "http://127.0.0.1:11434/v1")
    _mock_discovery(monkeypatch, handler)
    client = _client()
    response = client.post(
        "/admin/models/discover",
        json={
            "base_url": "http://127.0.0.1:11434/v1",
            "provider": "ollama",
            "kind": "chat",
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is True
    assert payload["models"][0]["id"] == "qwen3:32b"
    assert payload["models"][0]["name"] == "Qwen 3 32B"
    assert payload["models"][0]["context_length"] == 131072
    assert payload["models"][0]["metadata"]["family"] == "qwen3"
    assert payload["models"][0]["metadata"]["capabilities"] == ["completion", "tools"]
    assert payload["models"][0]["context_length_status"] == "REPORTED"
    assert payload["models"][0]["max_output_tokens_status"] == "UNKNOWN"
    assert seen_posts == [
        {"url": "http://127.0.0.1:11434/api/show", "json": {"name": "qwen3:32b"}}
    ]


def test_discover_can_reuse_saved_key_only_for_same_endpoint(db, monkeypatch):

    captured: list[dict] = []

    def handler(request: httpx.Request):
        captured.append({"url": str(request.url), "headers": dict(request.headers)})
        return httpx.Response(200, json={"data": [{"id": "saved-model"}]})

    client = _client()
    secret = "sk-saved-model-secret"
    created = client.post(
        "/admin/models",
        json={
            "name": "已保存密钥模型",
            "kind": "chat",
            "provider": "openai",
            "base_url": "https://saved.example.com/v1",
            "model": "saved-model",
            "api_key": secret,
        },
    )
    assert created.status_code == 201, created.text
    config_id = created.json()["id"]

    _authorize_discovery(monkeypatch, "https://saved.example.com/v1")
    _mock_discovery(monkeypatch, handler)
    ok = client.post(
        "/admin/models/discover",
        json={
            "base_url": "https://saved.example.com/v1/",
            "provider": "openai",
            "kind": "chat",
            "config_id": config_id,
        },
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["ok"] is True
    assert captured[0]["headers"]["authorization"] == f"Bearer {secret}"
    assert secret not in ok.text

    # A changed endpoint must not receive the previously saved credential.
    changed = client.post(
        "/admin/models/discover",
        json={
            "base_url": "https://evil.example.net/v1",
            "provider": "openai",
            "kind": "chat",
            "config_id": config_id,
        },
    )
    assert changed.status_code == 400
    assert "重新填写 API Key" in changed.json()["detail"]

    from sqlalchemy import select

    from bidcraft.db import session_scope
    from bidcraft.models import AuditLog

    with session_scope() as session:
        rows = list(
            session.scalars(
                select(AuditLog)
                .where(AuditLog.action == "model.discover")
                .order_by(AuditLog.id)
            )
        )
    assert rows
    assert all(secret not in json.dumps(row.detail, ensure_ascii=False) for row in rows)


def test_discover_auth_failure_and_empty_result_are_explicit(db, monkeypatch):

    client = _client()
    secret = "sk-auth-failure-secret"
    _authorize_discovery(monkeypatch)
    _mock_discovery(
        monkeypatch,
        lambda request: httpx.Response(401, json={"error": "bad key"}),
    )
    denied = client.post(
        "/admin/models/discover",
        json={
            "base_url": "https://api.example.com/v1",
            "api_key": secret,
            "provider": "openai",
            "kind": "chat",
        },
    )
    assert denied.status_code == 200, denied.text
    assert denied.json()["ok"] is False
    assert "鉴权失败（HTTP 401）" in denied.json()["message"]
    assert secret not in denied.text

    _mock_discovery(
        monkeypatch,
        lambda request: httpx.Response(200, json={"data": []}),
    )
    empty = client.post(
        "/admin/models/discover",
        json={
            "base_url": "https://api.example.com/v1",
            "provider": "openai",
            "kind": "chat",
        },
    )
    assert empty.status_code == 200, empty.text
    assert empty.json()["ok"] is False
    assert "未返回可用模型" in empty.json()["message"]


def test_discover_requires_admin_and_valid_base_url(db, monkeypatch):
    from fastapi.testclient import TestClient

    from bidcraft.api import create_app

    admin = _client()
    created = admin.post(
        "/admin/users",
        json={
            "username": "discover-viewer",
            "display_name": "只读同事",
            "password": "viewer-pass-1",
            "role": "viewer",
        },
    )
    assert created.status_code == 201, created.text
    viewer = TestClient(create_app())
    login = viewer.post(
        "/auth/login", json={"username": "discover-viewer", "password": "viewer-pass-1"}
    )
    assert login.status_code == 200

    called = False

    def handler(request):
        nonlocal called
        called = True
        return httpx.Response(200, json={"data": [{"id": "should-not-run"}]})

    _authorize_discovery(monkeypatch, "https://x/v1")
    _mock_discovery(monkeypatch, handler)
    assert viewer.post("/admin/models/discover", json={"base_url": "https://x/v1"}).status_code == 403

    assert (
        admin.post(
            "/admin/models/discover",
            json={"base_url": "", "provider": "openai", "kind": "chat"},
        ).status_code
        == 400
    )
    invalid = admin.post(
        "/admin/models/discover",
        json={"base_url": "file:///etc/passwd", "provider": "openai", "kind": "chat"},
    )
    assert invalid.status_code == 200
    assert invalid.json()["ok"] is False
    assert called is False
