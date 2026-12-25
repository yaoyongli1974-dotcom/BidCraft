"""模型参数发现：DNS CNAME 递归、双栈与地址集合 fail-closed 测试。"""

from __future__ import annotations

import socket
import threading
import time

import pytest

pytest.importorskip("fastapi")


@pytest.fixture(autouse=True)
def _dns_settings(monkeypatch):
    from bidcraft.config import settings

    monkeypatch.setattr(settings, "offline", False)
    monkeypatch.setattr(settings, "parse_llm", True)
    monkeypatch.setattr(settings, "model_discovery_dns_timeout_seconds", 1.0)
    monkeypatch.setattr(settings, "model_discovery_dns_budget_seconds", 3.0)
    monkeypatch.setattr(settings, "model_discovery_dns_max_depth", 8)
    monkeypatch.setattr(settings, "model_discovery_dns_max_addresses", 32)


def _records(addresses, *, canonical: str = ""):
    result = []
    for address in addresses:
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        sockaddr = (address, 443, 0, 0) if family == socket.AF_INET6 else (address, 443)
        result.append((family, socket.SOCK_STREAM, 6, canonical, sockaddr))
    return result


def _install_resolver(monkeypatch, mapping):
    from bidcraft import model_config as module

    calls: list[tuple[str, int]] = []

    class _Adapter:
        @staticmethod
        def resolve(host, port):
            calls.append((host, port))
            value = mapping[host]
            if isinstance(value, Exception):
                raise value
            addresses, canonical = value
            return _records(addresses, canonical=canonical)

    monkeypatch.setattr(module, "DiscoveryNetworkAdapter", _Adapter)
    return calls


def test_snapshot_accepts_single_a_aaaa_and_dual_stack(monkeypatch):
    from bidcraft import model_config as module

    mapping = {
        "a.test": (["127.0.0.1"], ""),
        "aaaa.test": (["::1"], ""),
        "dual.test": (["127.0.0.1", "::1"], ""),
    }
    _install_resolver(monkeypatch, mapping)
    for host, expected in (
        ("a.test", ["127.0.0.1"]),
        ("aaaa.test", ["::1"]),
        ("dual.test", ["127.0.0.1", "::1"]),
    ):
        canonical, addresses = module._validated_discovery_url(
            f"http://{host}:11434/v1",
            provider="ollama",
            allow_trusted_private=False,
        )
        assert canonical == f"http://{host}:11434/v1"
        assert addresses == expected


def test_snapshot_follows_single_and_multi_level_cname_chain(monkeypatch):
    from bidcraft import model_config as module

    mapping = {
        "alias.test": (["127.0.0.1"], "target.test"),
        "target.test": (["127.0.0.1"], ""),
        "a.test": (["127.0.0.1"], "b.test"),
        "b.test": (["127.0.0.1"], "c.test"),
        "c.test": (["127.0.0.1"], ""),
    }
    calls = _install_resolver(monkeypatch, mapping)
    snapshot = module._resolve_dns_snapshot(
        "a.test",
        443,
        scheme="https",
        canonical_endpoint="https://a.test",
        deadline=time.monotonic() + 3,
    )
    assert snapshot.cname_chain == ["a.test", "b.test", "c.test"]
    assert snapshot.addresses == ["127.0.0.1"]
    assert snapshot.classifications == {"127.0.0.1": "loopback"}
    assert [call[0] for call in calls] == ["a.test", "b.test", "c.test"]


def test_snapshot_rejects_cname_loop_and_depth_overflow(monkeypatch):
    from bidcraft import model_config as module
    from bidcraft.config import settings

    _install_resolver(
        monkeypatch,
        {
            "a.test": (["127.0.0.1"], "b.test"),
            "b.test": (["127.0.0.1"], "a.test"),
        },
    )
    with pytest.raises(module.DiscoveryNetworkError, match="CNAME 循环"):
        module._resolve_dns_snapshot(
            "a.test", 443, scheme="https", canonical_endpoint="https://a.test",
            deadline=time.monotonic() + 3,
        )

    monkeypatch.setattr(settings, "model_discovery_dns_max_depth", 2)
    _install_resolver(
        monkeypatch,
        {
            "a.test": (["127.0.0.1"], "b.test"),
            "b.test": (["127.0.0.1"], "c.test"),
            "c.test": (["127.0.0.1"], ""),
        },
    )
    with pytest.raises(module.DiscoveryNetworkError, match="深度超过上限"):
        module._resolve_dns_snapshot(
            "a.test", 443, scheme="https", canonical_endpoint="https://a.test",
            deadline=time.monotonic() + 3,
        )


def test_cname_final_target_with_forbidden_address_is_rejected(monkeypatch):
    from bidcraft import model_config as module

    _install_resolver(
        monkeypatch,
        {
            "alias.test": (["93.184.216.34"], "metadata.test"),
            "metadata.test": (["169.254.169.254"], ""),
        },
    )
    with pytest.raises(module.DiscoveryNetworkError, match="禁止访问"):
        module._validated_discovery_url(
            "https://alias.test/v1",
            provider="openai",
            allow_trusted_private=False,
        )


def test_mixed_legal_and_illegal_addresses_reject_all(monkeypatch):
    from bidcraft import model_config as module

    for addresses in (
        ["93.184.216.34", "10.0.0.8"],
        ["127.0.0.1", "93.184.216.34"],
        ["93.184.216.34", "fe80::1"],
        ["93.184.216.34", "::ffff:127.0.0.1"],
    ):
        _install_resolver(monkeypatch, {"mixed.test": (addresses, "")})
        with pytest.raises(module.DiscoveryNetworkError):
            module._validated_discovery_url(
                "https://mixed.test/v1",
                provider="openai",
                allow_trusted_private=False,
            )


def test_dns_empty_failure_and_timeout_are_fail_closed(monkeypatch):
    from bidcraft import model_config as module

    _install_resolver(monkeypatch, {"empty.test": ([], "")})
    with pytest.raises(module.DiscoveryNetworkError, match="没有可用地址"):
        module._validated_discovery_url(
            "https://empty.test/v1", provider="openai", allow_trusted_private=False
        )

    _install_resolver(monkeypatch, {"broken.test": socket.gaierror("dns down")})
    with pytest.raises(module.DiscoveryNetworkError, match="无法解析"):
        module._validated_discovery_url(
            "https://broken.test/v1", provider="openai", allow_trusted_private=False
        )

    release = threading.Event()

    def blocking_getaddrinfo(*args, **kwargs):
        release.wait(2)
        return []

    monkeypatch.setattr(module.socket, "getaddrinfo", blocking_getaddrinfo)
    started = time.monotonic()
    try:
        with pytest.raises(module.DiscoveryNetworkError, match="DNS 解析超时"):
            module._getaddrinfo_bounded("slow.test", 443, 0.15)
        assert time.monotonic() - started < 0.8
    finally:
        release.set()
    deadline = time.monotonic() + 1
    while module._DNS_PENDING and time.monotonic() < deadline:
        time.sleep(0.01)
    assert module._DNS_PENDING == 0
