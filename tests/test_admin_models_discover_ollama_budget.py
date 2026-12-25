"""Ollama model discovery: bounded time, concurrency and response budgets."""

from __future__ import annotations

import json
import threading
import time

import httpx
import pytest

pytest.importorskip("fastapi")


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    from bidcraft import model_config as model_config_module
    from bidcraft.config import settings

    monkeypatch.setattr(settings, "offline", False)
    monkeypatch.setattr(settings, "model_discovery_allow_external", False)
    monkeypatch.setattr(settings, "model_discovery_budget_seconds", 20.0)
    monkeypatch.setattr(settings, "model_discovery_request_timeout_seconds", 4.0)
    monkeypatch.setattr(settings, "model_discovery_max_models", 20)
    monkeypatch.setattr(settings, "model_discovery_max_concurrency", 3)
    monkeypatch.setattr(settings, "model_discovery_max_response_bytes", 2_000_000)
    monkeypatch.setattr(settings, "model_discovery_max_metadata_bytes", 256_000)
    monkeypatch.setattr(
        model_config_module,
        "DiscoveryNetworkAdapter",
        type(
            "_Adapter",
            (),
            {
                "resolve": staticmethod(
                    lambda host, port: [(2, 1, 6, "", ("127.0.0.1", port))]
                ),
                "client": staticmethod(
                    lambda addresses, request_timeout: model_config_module._make_discovery_client(
                        addresses, min(request_timeout, 0.5)
                    )
                ),
            },
        ),
    )


def _client():
    from fastapi.testclient import TestClient

    from bidcraft.api import create_app

    client = TestClient(create_app())
    assert client.post("/auth/login", json={"username": "admin", "password": "test-admin"}).status_code == 200
    return client


def _patch_transport(monkeypatch, handler):
    from bidcraft import model_config as model_config_module

    class _Adapter:
        @staticmethod
        def resolve(host, port):
            return [(2, 1, 6, "", ("127.0.0.1", port))]

        @staticmethod
        def client(addresses, request_timeout):
            return httpx.Client(
                transport=httpx.MockTransport(handler),
                follow_redirects=False,
                timeout=min(request_timeout, 0.5),
            )

    monkeypatch.setattr(model_config_module, "DiscoveryNetworkAdapter", _Adapter)


def test_ollama_partial_results_on_timeout_mark_unknown_not_zero(db, monkeypatch):
    from bidcraft.config import settings

    monkeypatch.setattr(settings, "model_discovery_budget_seconds", 0.5)
    monkeypatch.setattr(settings, "model_discovery_request_timeout_seconds", 0.5)

    started = time.monotonic()

    def handler(request: httpx.Request):
        if request.method == "GET":
            return httpx.Response(
                200,
                json={"models": [{"name": "fast:1b"}, {"name": "slow:32b"}]},
            )
        name = json.loads(request.content)["name"]
        if name == "slow:32b":
            time.sleep(1.2)
            return httpx.Response(200, json={"model_info": {"context_length": 8192}})
        return httpx.Response(200, json={"model_info": {"context_length": 4096}})

    _patch_transport(monkeypatch, handler)
    client = _client()
    from bidcraft.config import settings as live_settings

    monkeypatch.setattr(live_settings, "offline", False)
    response = client.post(
        "/admin/models/discover",
        json={"base_url": "http://127.0.0.1:11434/v1", "provider": "ollama", "kind": "chat"},
    )
    payload = response.json()
    assert payload["ok"] is True
    assert payload["status"] == "PARTIAL"
    assert payload["failed_model_count"] == 1
    by_id = {m["id"]: m for m in payload["models"]}
    assert by_id["fast:1b"]["context_length"] == 4096
    assert by_id["fast:1b"]["context_length_status"] == "REPORTED"
    assert by_id["slow:32b"]["context_length"] is None
    assert by_id["slow:32b"]["context_length_status"] == "UNKNOWN"
    assert time.monotonic() - started < 4.0


def test_ollama_concurrency_is_bounded(db, monkeypatch):
    from bidcraft.config import settings

    monkeypatch.setattr(settings, "model_discovery_max_concurrency", 2)
    active = 0
    peak = 0
    lock = threading.Lock()

    def handler(request: httpx.Request):
        nonlocal active, peak
        if request.method == "GET":
            return httpx.Response(
                200,
                json={"models": [{"name": f"m{i}"} for i in range(6)]},
            )
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.08)
        with lock:
            active -= 1
        return httpx.Response(200, json={"model_info": {"context_length": 4096}})

    _patch_transport(monkeypatch, handler)
    client = _client()
    from bidcraft.config import settings as live_settings

    monkeypatch.setattr(live_settings, "offline", False)
    result = client.post(
        "/admin/models/discover",
        json={"base_url": "http://127.0.0.1:11434/v1", "provider": "ollama", "kind": "chat"},
    ).json()
    assert result["ok"] is True
    assert len(result["models"]) == 6
    assert peak <= 2


def test_ollama_limits_model_count_and_response_size(db, monkeypatch):
    from bidcraft.config import settings

    monkeypatch.setattr(settings, "model_discovery_max_models", 2)
    monkeypatch.setattr(settings, "model_discovery_max_response_bytes", 200_000)

    def handler(request: httpx.Request):
        if request.method == "GET":
            return httpx.Response(
                200,
                json={"models": [{"name": f"m{i}"} for i in range(5)]},
            )
        return httpx.Response(200, json={"model_info": {"context_length": 4096}})

    _patch_transport(monkeypatch, handler)
    client = _client()
    from bidcraft.config import settings as live_settings

    monkeypatch.setattr(live_settings, "offline", False)
    payload = client.post(
        "/admin/models/discover",
        json={"base_url": "http://127.0.0.1:11434/v1", "provider": "ollama", "kind": "chat"},
    ).json()
    assert payload["ok"] is True
    assert payload["status"] == "PARTIAL"
    assert payload["truncated"] is True
    assert len(payload["models"]) == 2

    from bidcraft import model_config as model_config_module

    def oversized(request: httpx.Request):
        return httpx.Response(200, content=b"{\"data\":[{\"id\":\"x\"}]}" + b" " * 300_000)

    _patch_transport(monkeypatch, oversized)
    failed = model_config_module.discover_models(
        "https://api.example.com/v1",
        provider="openai",
        kind="chat",
    )
    # Without external authorization the request is rejected before any network call.
    assert failed["ok"] is False
    from bidcraft.config import settings as live_settings

    monkeypatch.setattr(live_settings, "model_discovery_allow_external", True)
    monkeypatch.setattr(live_settings, "model_discovery_allowed_providers", "openai")
    monkeypatch.setattr(live_settings, "model_discovery_allowed_endpoints", "https://api.example.com/v1")
    failed = model_config_module.discover_models(
        "https://api.example.com/v1",
        provider="openai",
        kind="chat",
    )
    assert failed["ok"] is False
    assert "大小限制" in failed["message"]
