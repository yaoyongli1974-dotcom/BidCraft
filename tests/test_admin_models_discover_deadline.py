"""模型参数发现：DNS / TLS / JSON 解析阶段共享端到端总时间预算。"""

from __future__ import annotations

import json
import socket
import threading
import time

import httpx
import pytest

pytest.importorskip("fastapi")


@pytest.fixture(autouse=True)
def _budget_settings(monkeypatch):
    from bidcraft.config import settings

    monkeypatch.setattr(settings, "offline", False)
    monkeypatch.setattr(settings, "parse_llm", True)
    monkeypatch.setattr(settings, "model_discovery_allow_external", True)
    monkeypatch.setattr(settings, "model_discovery_allowed_providers", "openai")
    monkeypatch.setattr(settings, "model_discovery_allowed_endpoints", "")
    monkeypatch.setattr(settings, "model_discovery_trusted_private_endpoints", "")
    monkeypatch.setattr(settings, "model_discovery_budget_seconds", 1.0)
    monkeypatch.setattr(settings, "model_discovery_request_timeout_seconds", 2.0)
    monkeypatch.setattr(settings, "model_discovery_dns_timeout_seconds", 0.5)
    monkeypatch.setattr(settings, "model_discovery_dns_budget_seconds", 1.0)


def test_dns_blocking_respects_total_deadline_and_releases_pending(monkeypatch):
    from bidcraft import model_config as module
    from bidcraft.config import settings

    release = threading.Event()

    def blocking_getaddrinfo(*args, **kwargs):
        release.wait(3)
        return []

    monkeypatch.setattr(module.socket, "getaddrinfo", blocking_getaddrinfo)
    monkeypatch.setattr(
        settings,
        "model_discovery_allowed_endpoints",
        "https://slow-dns.test/v1",
    )
    started = time.monotonic()
    try:
        result = module.discover_models(
            "https://slow-dns.test/v1", provider="openai", kind="chat"
        )
    finally:
        release.set()
    elapsed = time.monotonic() - started
    assert result["ok"] is False
    assert "DNS 解析超时" in result["message"]
    assert elapsed < 1.8, elapsed
    deadline = time.monotonic() + 1.0
    while module._DNS_PENDING and time.monotonic() < deadline:
        time.sleep(0.01)
    assert module._DNS_PENDING == 0


def test_tls_handshake_stall_is_bounded_by_total_deadline(monkeypatch):
    from bidcraft import model_config as module
    from bidcraft.config import settings

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    accepted: list[bool] = []
    stop = threading.Event()

    def accept_and_stall():
        try:
            connection, _address = listener.accept()
            accepted.append(True)
            stop.wait(3)
            connection.close()
        except OSError:
            return

    thread = threading.Thread(target=accept_and_stall, daemon=True)
    thread.start()

    def resolve(host, resolve_port):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", resolve_port))]

    monkeypatch.setattr(module.DiscoveryNetworkAdapter, "resolve", staticmethod(resolve))
    url = f"https://stall.test:{port}/v1"
    monkeypatch.setattr(settings, "model_discovery_allowed_endpoints", url)
    started = time.monotonic()
    try:
        result = module.discover_models(url, provider="openai", kind="chat")
    finally:
        stop.set()
        listener.close()
        thread.join(timeout=1)
    elapsed = time.monotonic() - started
    assert accepted == [True]
    assert result["ok"] is False
    assert result["reason"] == "timeout"
    assert elapsed < 2.0, elapsed


def test_json_parse_stage_is_bounded_by_total_deadline(monkeypatch):
    from bidcraft import model_config as module
    from bidcraft.config import settings

    real_parse = module._parse_checked_json

    def slow_parse(raw, **kwargs):
        time.sleep(1.15)
        return real_parse(raw, **kwargs)

    monkeypatch.setattr(module, "_parse_checked_json", slow_parse)

    class _Adapter:
        @staticmethod
        def resolve(host, port):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

        @staticmethod
        def client(addresses, request_timeout):
            return httpx.Client(
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(
                        200, content=json.dumps({"data": [{"id": "json-model"}]}).encode()
                    )
                ),
                follow_redirects=False,
                timeout=request_timeout,
            )

    monkeypatch.setattr(module, "DiscoveryNetworkAdapter", _Adapter)
    url = "http://json.test:11434/v1"
    monkeypatch.setattr(settings, "model_discovery_allowed_endpoints", url)
    started = time.monotonic()
    result = module.discover_models(url, provider="openai", kind="chat")
    elapsed = time.monotonic() - started
    assert result["ok"] is False
    assert result["reason"] == "timeout"
    assert elapsed < 2.0, elapsed
