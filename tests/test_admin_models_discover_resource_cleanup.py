"""模型参数发现：DNS 队列上限、线程与客户端资源回收测试。"""

from __future__ import annotations

import socket
import threading
import time

import httpx
import pytest

pytest.importorskip("fastapi")


@pytest.fixture(autouse=True)
def _cleanup_settings(monkeypatch):
    from bidcraft.config import settings

    monkeypatch.setattr(settings, "offline", False)
    monkeypatch.setattr(settings, "parse_llm", True)
    monkeypatch.setattr(settings, "model_discovery_allow_external", True)
    monkeypatch.setattr(settings, "model_discovery_allowed_providers", "openai")
    monkeypatch.setattr(settings, "model_discovery_allowed_endpoints", "")
    monkeypatch.setattr(settings, "model_discovery_budget_seconds", 2.0)
    monkeypatch.setattr(settings, "model_discovery_request_timeout_seconds", 0.5)


def _wait_pending(module, expected, timeout=1.0):
    deadline = time.monotonic() + timeout
    while module._DNS_PENDING != expected and time.monotonic() < deadline:
        time.sleep(0.01)


def test_dns_pending_queue_cap_and_release(monkeypatch):
    from bidcraft import model_config as module

    monkeypatch.setattr(module, "_DNS_MAX_PENDING", 1)
    release = threading.Event()

    def blocking_getaddrinfo(*args, **kwargs):
        release.wait(3)
        return []

    monkeypatch.setattr(module.socket, "getaddrinfo", blocking_getaddrinfo)
    errors: list[Exception] = []

    def run_first():
        try:
            module._getaddrinfo_bounded("first.test", 443, 2.0)
        except module.DiscoveryNetworkError as exc:  # pragma: no cover - asserted empty
            errors.append(exc)

    thread = threading.Thread(target=run_first)
    thread.start()
    _wait_pending(module, 1)
    try:
        with pytest.raises(module.DiscoveryNetworkError, match="队列已满"):
            module._getaddrinfo_bounded("second.test", 443, 0.2)
    finally:
        release.set()
        thread.join(timeout=2)
    assert thread.is_alive() is False
    assert errors == []
    _wait_pending(module, 0)
    assert module._DNS_PENDING == 0
    dns_threads = [t for t in threading.enumerate() if t.name.startswith("bidcraft-dns")]
    assert len(dns_threads) <= module._DNS_POOL_WORKERS


def test_discovery_client_is_closed_on_success_and_failure(monkeypatch):
    from bidcraft import model_config as module
    from bidcraft.config import settings

    created: list[httpx.Client] = []

    class _TrackingClient(httpx.Client):
        exited = False

        def __exit__(self, exc_type, exc, tb):
            type(self).exited = True
            return super().__exit__(exc_type, exc, tb)

    class _Adapter:
        @staticmethod
        def resolve(host, port):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

        @staticmethod
        def client(addresses, request_timeout):
            client = _TrackingClient(
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(200, json={"data": [{"id": "m"}]})
                ),
                follow_redirects=False,
                timeout=request_timeout,
            )
            created.append(client)
            return client

    monkeypatch.setattr(module, "DiscoveryNetworkAdapter", _Adapter)
    url = "http://close.test:11434/v1"
    monkeypatch.setattr(settings, "model_discovery_allowed_endpoints", url)
    result = module.discover_models(url, provider="openai", kind="chat")
    assert result["ok"] is True
    assert len(created) == 1
    assert created[0].is_closed is True

    _TrackingClient.exited = False
    error_adapter = type(
        "_ErrorAdapter",
        (),
        {
            "resolve": staticmethod(_Adapter.resolve),
            "client": staticmethod(
                lambda addresses, request_timeout: _TrackingClient(
                    transport=httpx.MockTransport(
                        lambda request: httpx.Response(500, json={"error": "fail"})
                    ),
                    follow_redirects=False,
                    timeout=request_timeout,
                )
            ),
        },
    )
    monkeypatch.setattr(module, "DiscoveryNetworkAdapter", error_adapter)
    failed = module.discover_models(url, provider="openai", kind="chat")
    assert failed["ok"] is False
    assert _TrackingClient.exited is True


def test_httpx_httpcore_pinned_backend_contract():
    """Dependency upgrade contract: pinned backend must stay attached to transport."""
    import inspect

    import httpcore
    import httpx

    from bidcraft import model_config as module

    transport = httpx.HTTPTransport(
        verify=True,
        trust_env=False,
        retries=0,
        limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
    )
    pool = getattr(transport, "_pool", None)
    assert pool is not None, "HTTPX transport no longer exposes _pool; pinning needs update"
    assert hasattr(pool, "_network_backend"), (
        "HTTPX connection pool no longer exposes _network_backend; pinning would be bypassed"
    )
    params = inspect.signature(httpcore.SyncBackend.connect_tcp).parameters
    for name in ("host", "port", "timeout", "local_address", "socket_options"):
        assert name in params, f"httpcore connect_tcp contract changed: missing {name}"
    client = module._make_discovery_client(["127.0.0.1"], 1.0)
    try:
        backend = client._transport._pool._network_backend
        assert isinstance(backend, module._PinnedNetworkBackend)
    finally:
        client.close()
