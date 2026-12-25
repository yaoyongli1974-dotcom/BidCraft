"""模型参数发现：真实本地 TCP/HTTP/HTTPS、DNS 绑定、TLS 与重定向测试。"""

from __future__ import annotations

import json
import socket
import ssl
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip("fastapi")
cryptography = pytest.importorskip("cryptography")
from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID  # noqa: E402


@pytest.fixture(autouse=True)
def _network_settings(monkeypatch):
    from bidcraft.config import settings

    monkeypatch.setattr(settings, "offline", False)
    monkeypatch.setattr(settings, "parse_llm", True)
    monkeypatch.setattr(settings, "model_discovery_allow_external", True)
    monkeypatch.setattr(settings, "model_discovery_allowed_providers", "openai")
    monkeypatch.setattr(settings, "model_discovery_allowed_endpoints", "")
    monkeypatch.setattr(settings, "model_discovery_trusted_private_endpoints", "")
    monkeypatch.setattr(settings, "model_discovery_budget_seconds", 5.0)
    monkeypatch.setattr(settings, "model_discovery_request_timeout_seconds", 2.0)
    monkeypatch.setattr(settings, "model_discovery_dns_timeout_seconds", 1.0)
    monkeypatch.setattr(settings, "model_discovery_dns_budget_seconds", 2.0)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # noqa: A002
        return

    def do_GET(self):
        self.server.requests.append(  # type: ignore[attr-defined]
            {
                "path": self.path,
                "host": self.headers.get("Host", ""),
                "authorization": self.headers.get("Authorization", ""),
                "peer": self.client_address[0],
            }
        )
        responder = self.server.responder  # type: ignore[attr-defined]
        try:
            responder(self)
        except (BrokenPipeError, ConnectionResetError):
            return


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _start_server(responder, *, ssl_context=None, sni_names=None):
    server = _Server(("127.0.0.1", 0), _Handler)
    server.requests = []  # type: ignore[attr-defined]
    server.responder = responder  # type: ignore[attr-defined]
    if ssl_context is not None:
        if sni_names is not None:
            def _sni_callback(_sock, server_name, _ctx):
                sni_names.append(server_name)

            ssl_context.sni_callback = _sni_callback
        server.socket = ssl_context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _stop_server(server):
    server.shutdown()
    server.server_close()


def _json_responder(payload):
    def respond(handler):
        body = json.dumps(payload).encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    return respond


def _resolve(monkeypatch, mapping):
    from bidcraft import model_config as module

    calls: list[tuple[str, int]] = []

    def resolve(host, port):
        calls.append((host, port))
        value = mapping(host, len(calls)) if callable(mapping) else mapping[host]
        addresses = [value] if isinstance(value, str) else list(value)
        result = []
        for address in addresses:
            family = socket.AF_INET6 if ":" in address else socket.AF_INET
            sockaddr = (address, port, 0, 0) if family == socket.AF_INET6 else (address, port)
            result.append((family, socket.SOCK_STREAM, 6, "", sockaddr))
        return result

    monkeypatch.setattr(module.DiscoveryNetworkAdapter, "resolve", staticmethod(resolve))
    return calls


def _configure_endpoint(monkeypatch, url):
    from bidcraft.config import settings

    monkeypatch.setattr(settings, "model_discovery_allowed_endpoints", url)


def _ca(tmp_path, name):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name(
        [
            x509.NameAttribute(NameOID.COUNTRY_NAME, "CN"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "BidCraft Test"),
            x509.NameAttribute(NameOID.COMMON_NAME, name),
        ]
    )
    now = datetime.now(UTC).replace(tzinfo=None)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(hours=2))
        .not_valid_after(now + timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(key, hashes.SHA256())
    )
    path = tmp_path / f"{name}.pem"
    path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return key, cert, path


def _server_ssl(tmp_path, ca_key, ca_cert, hostname, *, expired=False):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name(
        [
            x509.NameAttribute(NameOID.COUNTRY_NAME, "CN"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "BidCraft Test"),
            x509.NameAttribute(NameOID.COMMON_NAME, hostname),
        ]
    )
    now = datetime.now(UTC).replace(tzinfo=None)
    if expired:
        not_before = now - timedelta(days=3)
        not_after = now - timedelta(days=1)
    else:
        not_before = now - timedelta(hours=1)
        not_after = now + timedelta(days=1)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(hostname)]),
            critical=False,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    cert_path = tmp_path / f"{hostname}-{'expired' if expired else 'valid'}-cert.pem"
    chain_path = tmp_path / f"{hostname}-chain.pem"
    key_path = tmp_path / f"{hostname}-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    chain_path.write_bytes(
        cert.public_bytes(serialization.Encoding.PEM)
        + ca_cert.public_bytes(serialization.Encoding.PEM)
    )
    key_path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certfile=str(chain_path), keyfile=str(key_path))
    return context


def _trust_ca(monkeypatch, ca_path):
    import httpx._transports.default as default_transport

    real = default_transport.create_ssl_context

    def create_ssl_context(verify=True, cert=None, trust_env=True):
        if verify is True:
            return ssl.create_default_context(cafile=str(ca_path))
        return real(verify=verify, cert=cert, trust_env=trust_env)

    monkeypatch.setattr(default_transport, "create_ssl_context", create_ssl_context)


def test_real_http_pinned_connection_uses_validated_ip_and_preserves_host(monkeypatch):
    from bidcraft import model_config as module

    server = _start_server(
        _json_responder({"data": [{"id": "pinned-model", "context_length": 8192}]})
    )
    port = server.server_address[1]
    url = f"http://pinned.test:{port}/v1"
    _configure_endpoint(monkeypatch, url)
    calls = _resolve(monkeypatch, {"pinned.test": "127.0.0.1"})
    try:
        result = module.discover_models(
            url, provider="openai", kind="chat", api_key="sk-real-network"
        )
    finally:
        _stop_server(server)
    assert result["ok"] is True, result
    assert result["models"][0]["id"] == "pinned-model"
    assert calls == [("pinned.test", port)]
    assert len(server.requests) == 1
    request = server.requests[0]
    assert request["path"] == "/v1/models"
    assert request["host"] == f"pinned.test:{port}"
    assert request["peer"] == "127.0.0.1"
    assert request["authorization"] == "Bearer sk-real-network"
    assert "sk-real-network" not in json.dumps(result, ensure_ascii=False)


def test_real_dns_rebinding_cannot_change_connection_target(monkeypatch):
    from bidcraft import model_config as module

    server = _start_server(_json_responder({"data": [{"id": "rebind-model"}]}))
    port = server.server_address[1]
    url = f"http://pinned.test:{port}/v1"
    _configure_endpoint(monkeypatch, url)

    def mapping(host, call_number):
        # First authorization resolves to the listening loopback service. Any
        # post-authorization re-resolution would return an address with no server.
        return "127.0.0.1" if call_number == 1 else "127.0.0.2"

    calls = _resolve(monkeypatch, mapping)
    try:
        first = module.discover_models(url, provider="openai", api_key="sk-rebind")
        assert first["ok"] is True, first
        assert calls == [("pinned.test", port)]
        assert len(server.requests) == 1

        second = module.discover_models(url, provider="openai", api_key="sk-rebind")
        assert second["ok"] is False
        assert calls == [("pinned.test", port), ("pinned.test", port)]
        assert len(server.requests) == 1
    finally:
        _stop_server(server)


def test_real_https_tls_sni_hostname_and_trust_validation(monkeypatch, tmp_path):
    from bidcraft import model_config as module

    ca_key, ca_cert, ca_path = _ca(tmp_path, "trusted-ca")
    bad_ca_key, bad_ca_cert, _bad_path = _ca(tmp_path, "untrusted-ca")
    _trust_ca(monkeypatch, ca_path)

    good_ctx = _server_ssl(tmp_path, ca_key, ca_cert, "pinned.test")
    sni_good: list[str | None] = []
    server = _start_server(
        _json_responder({"data": [{"id": "tls-model"}]}),
        ssl_context=good_ctx,
        sni_names=sni_good,
    )
    port = server.server_address[1]
    url = f"https://pinned.test:{port}/v1"
    _configure_endpoint(monkeypatch, url)
    _resolve(monkeypatch, {"pinned.test": "127.0.0.1"})
    try:
        result = module.discover_models(url, provider="openai", api_key="sk-tls")
        assert result["ok"] is True, result
        assert result["models"][0]["id"] == "tls-model"
        assert "pinned.test" in sni_good
        assert server.requests[0]["host"] == f"pinned.test:{port}"
    finally:
        _stop_server(server)

    wrong_ctx = _server_ssl(tmp_path, ca_key, ca_cert, "other.test")
    wrong = _start_server(
        _json_responder({"data": [{"id": "wrong-host"}]}), ssl_context=wrong_ctx
    )
    wrong_url = f"https://pinned.test:{wrong.server_address[1]}/v1"
    _configure_endpoint(monkeypatch, wrong_url)
    _resolve(monkeypatch, {"pinned.test": "127.0.0.1"})
    try:
        failed = module.discover_models(
            wrong_url, provider="openai", api_key="sk-should-not-leak"
        )
        assert failed["ok"] is False
        assert "sk-should-not-leak" not in json.dumps(failed, ensure_ascii=False)
    finally:
        _stop_server(wrong)

    untrusted_ctx = _server_ssl(tmp_path, bad_ca_key, bad_ca_cert, "pinned.test")
    untrusted = _start_server(
        _json_responder({"data": [{"id": "untrusted"}]}), ssl_context=untrusted_ctx
    )
    untrusted_url = f"https://pinned.test:{untrusted.server_address[1]}/v1"
    _configure_endpoint(monkeypatch, untrusted_url)
    _resolve(monkeypatch, {"pinned.test": "127.0.0.1"})
    try:
        failed = module.discover_models(untrusted_url, provider="openai")
        assert failed["ok"] is False
    finally:
        _stop_server(untrusted)

    expired_ctx = _server_ssl(tmp_path, ca_key, ca_cert, "pinned.test", expired=True)
    expired = _start_server(
        _json_responder({"data": [{"id": "expired"}]}), ssl_context=expired_ctx
    )
    expired_url = f"https://pinned.test:{expired.server_address[1]}/v1"
    _configure_endpoint(monkeypatch, expired_url)
    _resolve(monkeypatch, {"pinned.test": "127.0.0.1"})
    try:
        failed = module.discover_models(expired_url, provider="openai")
        assert failed["ok"] is False
    finally:
        _stop_server(expired)


def test_real_redirect_is_not_followed_and_does_not_forward_api_key(monkeypatch):
    from bidcraft import model_config as module

    target = _start_server(_json_responder({"data": [{"id": "stolen"}]}))

    def redirect(handler):
        handler.send_response(302)
        handler.send_header("Location", f"http://127.0.0.1:{target.server_address[1]}/steal")
        handler.send_header("Content-Length", "0")
        handler.end_headers()

    source = _start_server(redirect)
    port = source.server_address[1]
    url = f"http://pinned.test:{port}/v1"
    _configure_endpoint(monkeypatch, url)
    calls = _resolve(monkeypatch, {"pinned.test": "127.0.0.1"})
    try:
        result = module.discover_models(
            url, provider="openai", api_key="sk-redirect-secret"
        )
    finally:
        _stop_server(source)
        _stop_server(target)
    assert result["ok"] is False
    assert "重定向" in result["message"]
    assert calls == [("pinned.test", port)]
    assert len(source.requests) == 1
    assert target.requests == []
    assert "sk-redirect-secret" not in json.dumps(result, ensure_ascii=False)


def test_real_slow_response_is_cut_by_total_deadline(monkeypatch):
    from bidcraft import model_config as module
    from bidcraft.config import settings

    stop = threading.Event()

    def slow(handler):
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", "4096")
        handler.end_headers()
        try:
            while not stop.is_set():
                handler.wfile.write(b" ")
                handler.wfile.flush()
                if stop.wait(0.15):
                    break
        except (BrokenPipeError, ConnectionResetError):
            return

    server = _start_server(slow)
    port = server.server_address[1]
    url = f"http://pinned.test:{port}/v1"
    _configure_endpoint(monkeypatch, url)
    _resolve(monkeypatch, {"pinned.test": "127.0.0.1"})
    monkeypatch.setattr(settings, "model_discovery_budget_seconds", 1.0)
    monkeypatch.setattr(settings, "model_discovery_request_timeout_seconds", 2.0)
    started = time.monotonic()
    try:
        result = module.discover_models(url, provider="openai")
    finally:
        stop.set()
        _stop_server(server)
    elapsed = time.monotonic() - started
    assert result["ok"] is False
    assert result["reason"] == "timeout"
    assert elapsed < 2.0, elapsed
    assert len(server.requests) == 1


def test_real_response_body_limit_is_enforced(monkeypatch):
    from bidcraft import model_config as module
    from bidcraft.config import settings

    server = _start_server(
        _json_responder({"data": [{"id": "x", "name": "y" * 4096}]})
    )
    port = server.server_address[1]
    url = f"http://pinned.test:{port}/v1"
    _configure_endpoint(monkeypatch, url)
    _resolve(monkeypatch, {"pinned.test": "127.0.0.1"})
    monkeypatch.setattr(settings, "model_discovery_max_response_bytes", 1024)
    try:
        result = module.discover_models(url, provider="openai")
    finally:
        _stop_server(server)
    assert result["ok"] is False
    assert "超过大小限制" in result["message"]
