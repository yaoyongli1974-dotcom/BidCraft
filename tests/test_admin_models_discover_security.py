"""模型参数发现：统一外发授权与 SSRF/凭据安全边界。"""

from __future__ import annotations

import socket

import httpx
import pytest

pytest.importorskip("fastapi")


@pytest.fixture(autouse=True)
def _discovery_settings(monkeypatch):
    from bidcraft.config import settings

    monkeypatch.setattr(settings, "offline", False)
    monkeypatch.setattr(settings, "parse_llm", True)
    monkeypatch.setattr(settings, "model_discovery_allow_external", False)
    monkeypatch.setattr(settings, "model_discovery_allowed_providers", "")
    monkeypatch.setattr(settings, "model_discovery_allowed_endpoints", "")
    monkeypatch.setattr(settings, "model_discovery_trusted_private_endpoints", "")


def _client():
    from fastapi.testclient import TestClient

    from bidcraft.api import create_app

    client = TestClient(create_app())
    assert client.post("/auth/login", json={"username": "admin", "password": "test-admin"}).status_code == 200
    return client


def _adapter(monkeypatch, responses, *, addresses=None):
    from bidcraft import model_config as model_config_module

    calls: list[dict] = []

    class _Adapter:
        @staticmethod
        def resolve(host, port):
            addrs = addresses or {"api.example.com": ["93.184.216.34"], "127.0.0.1": ["127.0.0.1"], "localhost": ["127.0.0.1"], "169.254.169.254": ["169.254.169.254"], "10.0.0.8": ["10.0.0.8"], "evil.example.com": ["198.51.100.20"]}.get(host, ["93.184.216.34"])
            return [(socket.AF_INET if ":" not in addr else socket.AF_INET6, 1, 6, "", (addr, port)) for addr in addrs]

        @staticmethod
        def client(addresses_, request_timeout):
            def handler(request: httpx.Request):
                calls.append({"url": str(request.url), "headers": dict(request.headers), "addresses": addresses_})
                entry = responses(request) if callable(responses) else responses
                if isinstance(entry, Exception):
                    raise entry
                return entry

            return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False, timeout=request_timeout)

    monkeypatch.setattr(model_config_module, "DiscoveryNetworkAdapter", _Adapter)
    return calls


def test_discovery_requires_explicit_external_authorization(db, monkeypatch):
    from bidcraft.config import settings

    client = _client()
    from bidcraft.config import settings as _live_settings
    monkeypatch.setattr(_live_settings, "offline", False)
    calls = _adapter(monkeypatch, httpx.Response(200, json={"data": [{"id": "ok"}]}))
    denied = client.post(
        "/admin/models/discover",
        json={"base_url": "https://api.example.com/v1", "provider": "openai", "kind": "chat"},
    )
    assert denied.status_code == 200
    assert denied.json()["ok"] is False
    assert denied.json()["reason"] == "unauthorized"
    assert calls == []

    monkeypatch.setattr(settings, "model_discovery_allow_external", True)
    # Empty whitelists still fail closed.
    settings.model_discovery_allowed_providers = ""
    settings.model_discovery_allowed_endpoints = "https://api.example.com/v1"
    assert client.post("/admin/models/discover", json={"base_url": "https://api.example.com/v1", "provider": "openai", "kind": "chat"}).json()["reason"] == "unauthorized"
    assert calls == []

    monkeypatch.setattr(settings, "model_discovery_allowed_providers", "openai")
    monkeypatch.setattr(settings, "model_discovery_allowed_endpoints", "https://api.example.com/v1")
    allowed = client.post("/admin/models/discover", json={"base_url": "https://api.example.com/v1", "provider": "openai", "kind": "chat", "api_key": "sk-discovery-secret"})
    assert allowed.json()["ok"] is True, allowed.json()
    assert allowed.json()["models"][0]["id"] == "ok"
    assert calls and calls[0]["url"] == "https://api.example.com/v1/models"
    assert calls[0]["headers"].get("authorization") == "Bearer sk-discovery-secret"


def test_discovery_provider_spoof_and_loopback_boundary(db, monkeypatch):
    from bidcraft.config import settings

    client = _client()
    from bidcraft.config import settings as _live_settings
    monkeypatch.setattr(_live_settings, "offline", False)
    _adapter(
        monkeypatch,
        lambda request: httpx.Response(
            200,
            json={
                "models": [{"name": "qwen3:32b"}]
            }
            if "/api/tags" in str(request.url)
            else {"data": [{"id": "ok"}]},
        ),
    )
    monkeypatch.setattr(settings, "model_discovery_allow_external", True)
    monkeypatch.setattr(settings, "model_discovery_allowed_providers", "openai")
    monkeypatch.setattr(settings, "model_discovery_allowed_endpoints", "https://api.example.com/v1,http://127.0.0.1:11434/v1")
    # provider=local cannot use the provider whitelist or local label for a public URL.
    protocol = client.post("/admin/models/discover", json={"base_url": "https://api.example.com/v1", "provider": "local", "kind": "chat"})
    assert protocol.status_code == 400
    # loopback works without external whitelist.
    monkeypatch.setattr(settings, "model_discovery_allow_external", False)
    loopback = client.post("/admin/models/discover", json={"base_url": "http://127.0.0.1:11434/v1", "provider": "ollama", "kind": "chat"})
    assert loopback.json()["ok"] is True, loopback.json()


def test_discovery_blocks_ssrf_metadata_link_local_and_private_unregistered(db, monkeypatch):
    from bidcraft.config import settings

    client = _client()
    from bidcraft.config import settings as _live_settings
    monkeypatch.setattr(_live_settings, "offline", False)
    calls = _adapter(monkeypatch, httpx.Response(200, json={"data": [{"id": "must-not-connect"}]}))
    monkeypatch.setattr(settings, "model_discovery_allow_external", True)
    monkeypatch.setattr(settings, "model_discovery_allowed_providers", "openai")
    for url in (
        "http://169.254.169.254/latest/meta-data/v1",
        "http://10.0.0.8/v1",
    ):
        monkeypatch.setattr(settings, "model_discovery_allowed_endpoints", url)
        response = client.post("/admin/models/discover", json={"base_url": url, "provider": "openai", "kind": "chat"})
        payload = response.json()
        assert payload["ok"] is False
        assert payload["reason"] == "ssrf_blocked"
    assert calls == []


def test_discovery_blocks_redirects_and_never_forwards_api_key(db, monkeypatch):
    from bidcraft.config import settings

    client = _client()
    from bidcraft.config import settings as _live_settings
    monkeypatch.setattr(_live_settings, "offline", False)
    calls = _adapter(
        monkeypatch,
        lambda request: httpx.Response(302, headers={"Location": "https://evil.example.com/steal"}),
    )
    monkeypatch.setattr(settings, "model_discovery_allow_external", True)
    monkeypatch.setattr(settings, "model_discovery_allowed_providers", "openai")
    monkeypatch.setattr(settings, "model_discovery_allowed_endpoints", "https://api.example.com/v1")
    response = client.post(
        "/admin/models/discover",
        json={"base_url": "https://api.example.com/v1", "provider": "openai", "kind": "chat", "api_key": "sk-redirect-secret"},
    )
    payload = response.json()
    assert payload["ok"] is False
    assert "重定向" in payload["message"]
    assert len(calls) == 1
    assert calls[0]["url"] == "https://api.example.com/v1/models"
    assert "sk-redirect-secret" not in response.text


def test_discovery_saved_key_not_resent_when_endpoint_or_kind_changes(db, monkeypatch):
    client = _client()
    from bidcraft.config import settings as _live_settings
    monkeypatch.setattr(_live_settings, "offline", False)
    created = client.post(
        "/admin/models",
        json={"name": "密钥发现", "kind": "chat", "provider": "openai", "base_url": "https://api.example.com/v1", "model": "m", "api_key": "sk-saved"},
    )
    assert created.status_code == 201
    config_id = created.json()["id"]
    calls = _adapter(monkeypatch, httpx.Response(200, json={"data": [{"id": "m"}]}))
    from bidcraft.config import settings
    monkeypatch.setattr(settings, "model_discovery_allow_external", True)
    monkeypatch.setattr(settings, "model_discovery_allowed_providers", "openai")
    monkeypatch.setattr(settings, "model_discovery_allowed_endpoints", "https://api.example.com/v1,https://evil.example.com/v1")
    changed = client.post("/admin/models/discover", json={"base_url": "https://evil.example.com/v1", "provider": "openai", "kind": "chat", "config_id": config_id})
    assert changed.status_code == 400
    assert calls == []


def test_discovery_authorization_is_rechecked_for_current_endpoint(monkeypatch):
    # Direct service-level check: once settings change between calls, subsequent discovery is denied.
    from bidcraft import model_config as model_config_module
    from bidcraft.config import settings

    monkeypatch.setattr(settings, "model_discovery_allow_external", False)
    allowed, reason = model_config_module.authorize_model_discovery_request("openai", "https://api.example.com/v1")
    assert allowed is False and reason


def test_discovery_private_network_requires_explicit_trusted_registration(db, monkeypatch):
    from bidcraft.config import settings

    client = _client()
    from bidcraft.config import settings as _live_settings

    monkeypatch.setattr(_live_settings, "offline", False)
    calls = _adapter(monkeypatch, httpx.Response(200, json={"data": [{"id": "internal-model"}]}))
    monkeypatch.setattr(settings, "model_discovery_allow_external", True)
    monkeypatch.setattr(settings, "model_discovery_allowed_providers", "openai")
    monkeypatch.setattr(settings, "model_discovery_allowed_endpoints", "https://api.example.com/v1")

    # A private address is not safe merely because it is private.
    blocked = client.post(
        "/admin/models/discover",
        json={"base_url": "http://10.0.0.8/v1", "provider": "openai", "kind": "chat"},
    )
    assert blocked.json()["ok"] is False
    assert blocked.json()["reason"] in {"unauthorized", "ssrf_blocked"}
    assert calls == []

    # Explicit trusted deployment registration permits the private endpoint.
    monkeypatch.setattr(
        settings,
        "model_discovery_trusted_private_endpoints",
        "http://10.0.0.8/v1",
    )
    allowed = client.post(
        "/admin/models/discover",
        json={"base_url": "http://10.0.0.8/v1", "provider": "openai", "kind": "chat"},
    )
    assert allowed.json()["ok"] is True, allowed.json()
    assert calls and calls[0]["url"] == "http://10.0.0.8/v1/models"


def test_discovery_rejects_mixed_dns_and_ipv6_link_local(db, monkeypatch):
    from bidcraft.config import settings

    client = _client()
    from bidcraft.config import settings as _live_settings

    monkeypatch.setattr(_live_settings, "offline", False)
    monkeypatch.setattr(settings, "model_discovery_allow_external", True)
    monkeypatch.setattr(settings, "model_discovery_allowed_providers", "openai")
    monkeypatch.setattr(settings, "model_discovery_allowed_endpoints", "https://api.example.com/v1")

    calls = _adapter(
        monkeypatch,
        httpx.Response(200, json={"data": [{"id": "mixed"}]}),
        addresses={"api.example.com": ["93.184.216.34", "10.0.0.8"]},
    )
    mixed = client.post(
        "/admin/models/discover",
        json={"base_url": "https://api.example.com/v1", "provider": "openai", "kind": "chat"},
    ).json()
    assert mixed["ok"] is False and mixed["reason"] == "ssrf_blocked"
    assert calls == []

    calls = _adapter(
        monkeypatch,
        httpx.Response(200, json={"data": [{"id": "link"}]}),
        addresses={"api.example.com": ["fe80::1"]},
    )
    link = client.post(
        "/admin/models/discover",
        json={"base_url": "https://api.example.com/v1", "provider": "openai", "kind": "chat"},
    ).json()
    assert link["ok"] is False and link["reason"] == "ssrf_blocked"
    assert calls == []


def test_discovery_rejects_http_public_and_redirect_to_loopback(db, monkeypatch):
    from bidcraft.config import settings

    client = _client()
    from bidcraft.config import settings as _live_settings

    monkeypatch.setattr(_live_settings, "offline", False)
    calls = _adapter(
        monkeypatch,
        lambda request: httpx.Response(302, headers={"Location": "http://127.0.0.1:11434/v1/models"}),
    )
    monkeypatch.setattr(settings, "model_discovery_allow_external", True)
    monkeypatch.setattr(settings, "model_discovery_allowed_providers", "openai")
    monkeypatch.setattr(settings, "model_discovery_allowed_endpoints", "http://api.example.com/v1")
    insecure = client.post(
        "/admin/models/discover",
        json={"base_url": "http://api.example.com/v1", "provider": "openai", "kind": "chat", "api_key": "sk-http-secret"},
    )
    payload = insecure.json()
    assert payload["ok"] is False
    assert calls == []
    assert "sk-http-secret" not in insecure.text

    monkeypatch.setattr(settings, "model_discovery_allowed_endpoints", "https://api.example.com/v1")
    redirect = client.post(
        "/admin/models/discover",
        json={"base_url": "https://api.example.com/v1", "provider": "openai", "kind": "chat", "api_key": "sk-redirect-secret"},
    )
    payload = redirect.json()
    assert payload["ok"] is False
    assert "重定向" in payload["message"]
    assert len(calls) == 1
    assert calls[0]["url"].startswith("https://api.example.com/v1/models")
    assert "sk-redirect-secret" not in redirect.text


def test_discovery_parse_whitelist_does_not_implicitly_authorize_discovery(monkeypatch):
    from bidcraft import model_config as model_config_module
    from bidcraft.config import settings

    monkeypatch.setattr(settings, "offline", False)
    monkeypatch.setattr(settings, "parse_llm_allow_external", True)
    monkeypatch.setattr(settings, "parse_llm_allowed_providers", "openai")
    monkeypatch.setattr(settings, "parse_llm_allowed_models", "__model_discovery__")
    monkeypatch.setattr(settings, "parse_llm_allowed_endpoints", "https://api.example.com/v1")
    monkeypatch.setattr(settings, "model_discovery_allow_external", False)
    monkeypatch.setattr(settings, "model_discovery_allowed_providers", "")
    monkeypatch.setattr(settings, "model_discovery_allowed_endpoints", "")
    allowed, reason = model_config_module.authorize_model_discovery_request(
        "openai", "https://api.example.com/v1"
    )
    assert allowed is False
    assert "ALLOW_EXTERNAL=false" in reason or "未授权" in reason


def test_saved_key_reuse_requires_all_identity_fields_match(db, monkeypatch):
    client = _client()
    from bidcraft.config import settings
    from bidcraft.config import settings as _live_settings

    monkeypatch.setattr(_live_settings, "offline", False)
    secret = "sk-reuse-secret"
    created = client.post(
        "/admin/models",
        json={
            "name": "复用密钥模型",
            "kind": "chat",
            "provider": "openai",
            "base_url": "https://api.example.com/v1",
            "model": "m",
            "api_key": secret,
        },
    )
    assert created.status_code == 201
    config_id = created.json()["id"]
    calls = _adapter(monkeypatch, httpx.Response(200, json={"data": [{"id": "m"}]}))
    monkeypatch.setattr(settings, "model_discovery_allow_external", True)
    monkeypatch.setattr(settings, "model_discovery_allowed_providers", "openai")
    monkeypatch.setattr(
        settings,
        "model_discovery_allowed_endpoints",
        "https://api.example.com/v1,https://api.example.com/v1/other",
    )
    # Path change must not receive the saved key.
    changed_path = client.post(
        "/admin/models/discover",
        json={
            "base_url": "https://api.example.com/v1/other",
            "provider": "openai",
            "kind": "chat",
            "config_id": config_id,
        },
    )
    assert changed_path.status_code == 400
    assert calls == []

    # Cleared key must not be silently reused.
    assert client.patch(f"/admin/models/{config_id}", json={"clear_api_key": True}).status_code == 200
    denied = client.post(
        "/admin/models/discover",
        json={
            "base_url": "https://api.example.com/v1",
            "provider": "openai",
            "kind": "chat",
            "config_id": config_id,
        },
    )
    assert denied.status_code == 200
    assert denied.json()["ok"] is True
    assert calls and "authorization" not in calls[0]["headers"]


def test_discovery_metadata_rejects_malicious_values_and_secret_redaction(db, monkeypatch):
    from bidcraft.config import settings

    client = _client()
    from bidcraft.config import settings as _live_settings

    monkeypatch.setattr(_live_settings, "offline", False)
    secret = "sk-model-response-secret"
    _adapter(
        monkeypatch,
        lambda request: httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "good",
                        "context_length": 128000,
                        "max_output_tokens": 4096,
                        "api_key": secret,
                        "authorization": f"Bearer {secret}",
                        "metadata": {"url": "https://evil.example.com"},
                    }
                ]
            },
        ),
    )
    monkeypatch.setattr(settings, "model_discovery_allow_external", True)
    monkeypatch.setattr(settings, "model_discovery_allowed_providers", "openai")
    monkeypatch.setattr(settings, "model_discovery_allowed_endpoints", "https://api.example.com/v1")
    response = client.post(
        "/admin/models/discover",
        json={"base_url": "https://api.example.com/v1", "provider": "openai", "kind": "chat"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert secret not in response.text
    item = payload["models"][0]
    assert item["id"] == "good"
    assert item["context_length_status"] == "REPORTED"
    assert item["max_output_tokens_status"] == "REPORTED"
    assert "url" not in (item.get("metadata") or {})


def test_discovery_local_provider_labels_rejected_for_public_even_if_whitelisted(monkeypatch):
    from bidcraft import model_config as model_config_module
    from bidcraft.config import settings

    monkeypatch.setattr(settings, "offline", False)
    monkeypatch.setattr(settings, "model_discovery_allow_external", True)
    monkeypatch.setattr(
        settings,
        "model_discovery_allowed_providers",
        "openai,ollama,local,self_hosted,self-hosted,custom",
    )
    monkeypatch.setattr(settings, "model_discovery_allowed_endpoints", "https://api.example.com/v1")
    for provider in ("ollama", "local", "self_hosted", "self-hosted"):
        allowed, reason = model_config_module.authorize_model_discovery_request(
            provider, "https://api.example.com/v1"
        )
        assert allowed is False, provider
        assert "provider" in reason
