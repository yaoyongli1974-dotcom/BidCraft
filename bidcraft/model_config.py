"""Resolve admin-managed model endpoints and test connectivity."""

from __future__ import annotations

import contextvars
import ipaddress
import json
import math
import re
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from uuid import uuid4

import httpcore
import httpx
from sqlalchemy import select

from .config import (
    _canonical_endpoint_values,
    authorize_model_discovery_request,
    canonical_parse_llm_endpoint,
    settings,
)
from .models import ModelConfig
from .security import decrypt_secret

TIMEOUT = 20.0


@dataclass(slots=True)
class Endpoint:
    """Shape-compatible with :class:`bidcraft.config.Settings`."""

    model_base_url: str = ""
    model_api_key: str = ""
    model_name: str = ""
    model_temperature: float = 0.4
    model_timeout: float = 180.0
    provider: str = "openai"
    source: str = "env"
    config_id: str = ""
    config_name: str = ""
    #: rerank 专用输入预算/分数区间覆盖（来自管理端 options）。
    model_options: dict = field(default_factory=dict)

    @property
    def model_configured(self) -> bool:
        return bool(self.model_base_url and self.model_name)

    @property
    def label(self) -> str:
        if self.config_name:
            return f"{self.config_name} / {self.model_name}"
        return self.model_name


def api_base(value: str) -> str:
    base = (value or "").strip().rstrip("/")
    for suffix in (
        "/chat/completions",
        "/images/generations",
        "/embeddings",
        "/rerank",
        "/models",
    ):
        base = base.removesuffix(suffix)
    return base


def endpoint_from_config(config: ModelConfig) -> Endpoint:
    return Endpoint(
        model_base_url=api_base(config.base_url),
        model_api_key=decrypt_secret(config.api_key_enc),
        model_name=config.model,
        model_temperature=float(config.temperature or 0.4),
        model_timeout=float((config.options or {}).get("timeout") or 180),
        provider=config.provider or "openai",
        source="database",
        config_id=config.id,
        config_name=config.name,
        model_options=dict(config.options) if isinstance(config.options, dict) else {},
    )


def resolve_chat_endpoint(db) -> Endpoint | None:
    if settings.offline:
        return None
    config = db.scalar(
        select(ModelConfig)
        .where(
            ModelConfig.kind == "chat",
            ModelConfig.enabled.is_(True),
            ModelConfig.is_default.is_(True),
        )
        .order_by(ModelConfig.updated_at.desc())
    )
    if config is None:
        config = db.scalar(
            select(ModelConfig)
            .where(ModelConfig.kind == "chat", ModelConfig.enabled.is_(True))
            .order_by(ModelConfig.updated_at.desc())
        )
    if config is not None:
        endpoint = endpoint_from_config(config)
        if endpoint.model_configured:
            return endpoint
    if settings.model_configured:
        return Endpoint(
            model_base_url=api_base(settings.model_base_url),
            model_api_key=settings.model_api_key,
            model_name=settings.model_name,
            model_temperature=settings.model_temperature,
            model_timeout=settings.model_timeout,
            provider="openai",
            source="env",
            config_name="环境变量",
        )
    return None


def resolve_embedding_endpoint(db) -> Endpoint | None:
    """Resolve an admin-managed embedding endpoint.

    There is deliberately no environment-variable fallback: ``BIDCRAFT_MODEL_*``
    only describes the chat endpoint. Offline mode disables all outbound calls.
    """
    if settings.offline:
        return None
    config = db.scalar(
        select(ModelConfig)
        .where(
            ModelConfig.kind == "embedding",
            ModelConfig.enabled.is_(True),
            ModelConfig.is_default.is_(True),
        )
        .order_by(ModelConfig.updated_at.desc())
    )
    if config is None:
        config = db.scalar(
            select(ModelConfig)
            .where(ModelConfig.kind == "embedding", ModelConfig.enabled.is_(True))
            .order_by(ModelConfig.updated_at.desc())
        )
    if config is None:
        return None
    endpoint = endpoint_from_config(config)
    return endpoint if endpoint.model_configured else None


def resolve_rerank_endpoint(db) -> Endpoint | None:
    """Resolve an admin-managed cross-encoder rerank endpoint.

    Like embeddings, rerank has no environment-variable fallback: the
    ``BIDCRAFT_MODEL_*`` variables only describe the chat endpoint. Offline mode
    disables all outbound calls.
    """
    if settings.offline:
        return None
    config = db.scalar(
        select(ModelConfig)
        .where(
            ModelConfig.kind == "rerank",
            ModelConfig.enabled.is_(True),
            ModelConfig.is_default.is_(True),
        )
        .order_by(ModelConfig.updated_at.desc())
    )
    if config is None:
        config = db.scalar(
            select(ModelConfig)
            .where(ModelConfig.kind == "rerank", ModelConfig.enabled.is_(True))
            .order_by(ModelConfig.updated_at.desc())
        )
    if config is None:
        return None
    endpoint = endpoint_from_config(config)
    return endpoint if endpoint.model_configured else None


def model_payload(config: ModelConfig) -> dict:
    return {
        "id": config.id,
        "name": config.name,
        "kind": config.kind,
        "provider": config.provider,
        "base_url": config.base_url,
        "model": config.model,
        "temperature": config.temperature,
        "max_tokens": config.max_tokens,
        "options": config.options or {},
        "enabled": config.enabled,
        "is_default": config.is_default,
        "has_api_key": bool(config.api_key_enc),
        "last_test_at": _iso(config.last_test_at),
        "last_test_ok": config.last_test_ok,
        "last_test_message": config.last_test_message,
        "created_at": _iso(config.created_at),
        "updated_at": _iso(config.updated_at),
    }


def _iso(value) -> str | None:
    from datetime import UTC

    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()


def _headers(config: ModelConfig) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    key = decrypt_secret(config.api_key_enc)
    if key:
        headers["Authorization"] = f"Bearer {key}"
    return headers


def test_model(config: ModelConfig) -> tuple[bool, str, int]:
    """Lightweight connectivity test; intentionally avoids image generation cost."""
    base = api_base(config.base_url)
    if not base:
        return False, "未填写 Base URL", 0
    headers = _headers(config)
    started = time.monotonic()

    def elapsed() -> int:
        return int((time.monotonic() - started) * 1000)

    if config.provider == "ollama":
        try:
            response = httpx.get(f"{base}/api/tags", timeout=TIMEOUT)
            response.raise_for_status()
            names = [item.get("name", "") for item in response.json().get("models", [])]
            if config.model and names and config.model not in names:
                return True, f"Ollama 可达，未在模型列表中找到 {config.model}", elapsed()
            return True, f"Ollama 可达，发现 {len(names)} 个模型", elapsed()
        except (httpx.HTTPError, ValueError) as exc:
            return False, f"连接失败：{exc}", elapsed()

    try:
        response = httpx.get(f"{base}/models", headers=headers, timeout=TIMEOUT)
        if response.status_code == 200:
            try:
                names = [item.get("id", "") for item in response.json().get("data", [])]
            except ValueError:
                names = []
            if config.model and names and config.model not in names:
                return True, f"端点可达，模型列表中未找到 {config.model}", elapsed()
            return True, f"端点可达，发现 {len(names)} 个模型", elapsed()
        if response.status_code in {401, 403}:
            return False, f"鉴权失败（HTTP {response.status_code}）", elapsed()
    except httpx.HTTPError as exc:
        if config.kind == "chat":
            return _test_chat(config, headers, base, elapsed)
        return False, f"连接失败：{exc}", elapsed()

    if config.kind == "image":
        return True, "端点可达；图片生成未实际调用（避免计费）", elapsed()
    if config.kind == "embedding":
        return _test_embedding(config, headers, base, elapsed)
    if config.kind == "rerank":
        return _test_rerank(config, headers, base, elapsed)
    return _test_chat(config, headers, base, elapsed)




_CONTEXT_KEYS = {
    "context_length",
    "context_window",
    "context_size",
    "max_context_length",
    "max_context_tokens",
    "max_model_len",
    "max_sequence_length",
    "max_seq_len",
    "seq_length",
    "n_ctx",
    "input_token_limit",
    "max_input_tokens",
    "token_limit",
    "max_position_embeddings",
    "contextlength",
    "contextwindow",
}
_OUTPUT_KEYS = {
    "max_output_tokens",
    "max_completion_tokens",
    "max_tokens",
    "output_token_limit",
    "max_output",
    "max_new_tokens",
    "maxoutputtokens",
}
_MAX_PARAMETER_VALUE = 10_000_000
_MAX_MODEL_ID_CHARS = 200
_MAX_MODEL_NAME_CHARS = 200
_MAX_DEPTH = 6


class DiscoveryNetworkError(ValueError):
    """Raised when discovery cannot safely resolve/connect to an endpoint."""


def _positive_int(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if 0 < value <= _MAX_PARAMETER_VALUE else None
    if isinstance(value, float):
        if not math.isfinite(value) or value <= 0 or value > _MAX_PARAMETER_VALUE:
            return None
        if not value.is_integer():
            return None
        return int(value)
    if isinstance(value, str):
        text = value.strip().lower().replace(",", "")
        match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*([km])?", text)
        if match:
            number = float(match.group(1))
            suffix = match.group(2)
            if suffix == "k":
                number *= 1000
            elif suffix == "m":
                number *= 1_000_000
            if number <= 0 or number > _MAX_PARAMETER_VALUE or not number.is_integer():
                return None
            return int(number)
    return None


def _normalize_key(key: str) -> str:
    return str(key).strip().lower().replace("-", "_")


def _collect_positive_ints(value, predicate, found: list[int], depth: int = 0) -> None:
    if depth > 4:
        return
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = _normalize_key(key)
            if predicate(normalized):
                number = _positive_int(item)
                if number is not None:
                    found.append(number)
            elif isinstance(item, (dict, list)):
                _collect_positive_ints(item, predicate, found, depth + 1)
    elif isinstance(value, list):
        for item in value[:30]:
            if isinstance(item, (dict, list)):
                _collect_positive_ints(item, predicate, found, depth + 1)


def _is_context_key(key: str) -> bool:
    return key in _CONTEXT_KEYS or key.endswith(
        (".context_length", ".context_window", "_context_length", "_context_window")
    )


def _is_output_key(key: str) -> bool:
    return key in _OUTPUT_KEYS or key.endswith(".max_output_tokens")


def _extract_context_length(item: dict) -> tuple[int | None, str]:
    found: list[int] = []
    _collect_positive_ints(item, _is_context_key, found)
    unique = sorted(set(found))
    if len(unique) > 1:
        return None, "AMBIGUOUS"
    if unique:
        return unique[0], "REPORTED"
    return None, "UNKNOWN"


def _extract_max_output(item: dict) -> tuple[int | None, str]:
    # A model's context length is not a safe substitute for its output limit.
    found: list[int] = []
    _collect_positive_ints(
        item,
        lambda key: _is_output_key(key) and not _is_context_key(key),
        found,
    )
    unique = sorted(set(found))
    if len(unique) > 1:
        return None, "AMBIGUOUS"
    if unique:
        return unique[0], "REPORTED"
    return None, "UNKNOWN"


def _safe_metadata_scalar(value: object) -> object | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text or len(text) > 400:
            return None
        if any(ord(ch) < 32 for ch in text):
            return None
        lowered = text.lower()
        if lowered.startswith(("http://", "https://", "bearer ", "basic ")):
            return None
        if "authorization" in lowered or "api_key" in lowered or "apikey" in lowered:
            return None
        return text
    if isinstance(value, list):
        if len(value) > 30:
            return None
        safe_list = []
        for entry in value:
            scalar = _safe_metadata_scalar(entry)
            if scalar is not None:
                safe_list.append(scalar)
        return safe_list or None
    if isinstance(value, dict):
        if len(value) > 60:
            return None
        safe_dict: dict[str, object] = {}
        for key, entry in value.items():
            name = str(key).strip()
            if not name or len(name) > 100 or any(ord(ch) < 32 for ch in name):
                continue
            lowered = name.lower()
            if any(part in lowered for part in ("api_key", "apikey", "authorization", "password", "secret", "token")) and lowered not in {
                "max_tokens",
                "max_completion_tokens",
                "max_output_tokens",
                "context_length",
            }:
                continue
            scalar = _safe_metadata_scalar(entry)
            if scalar is not None:
                safe_dict[name] = scalar
        return safe_dict or None
    return None


def _bounded_metadata(item: dict, max_bytes: int) -> dict:
    metadata = _safe_metadata_scalar(item)
    if not isinstance(metadata, dict):
        return {}
    metadata = dict(metadata)
    details = metadata.get("details")
    if isinstance(details, dict):
        for key in ("family", "families", "parameter_size", "quantization_level", "format"):
            if details.get(key) not in (None, "", [], {}) and key not in metadata:
                metadata[key] = details[key]
    raw = json.dumps(metadata, ensure_ascii=False, separators=(",", ":"), default=str)
    if len(raw.encode("utf-8")) > max_bytes:
        # Drop the largest/noisiest non-essential entries rather than failing discovery.
        pruned = dict(metadata)
        for key in sorted(pruned, key=lambda k: len(json.dumps(pruned[k], ensure_ascii=False)), reverse=True):
            if key in {"owned_by", "family", "parameter_size", "quantization_level"}:
                continue
            pruned.pop(key, None)
            if len(json.dumps(pruned, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")) <= max_bytes:
                break
        raw = json.dumps(pruned, ensure_ascii=False, separators=(",", ":"), default=str)
        if len(raw.encode("utf-8")) > max_bytes:
            return {}
        return pruned
    return metadata


def _clean_model_id(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or len(text) > _MAX_MODEL_ID_CHARS:
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return ""
    if "\x00" in text or "http://" in text.lower() or "https://" in text.lower():
        return ""
    return text


def _clean_model_name(value: object, fallback: str) -> str:
    if not isinstance(value, str):
        return fallback
    text = value.strip()
    if not text or len(text) > _MAX_MODEL_NAME_CHARS or any(ord(ch) < 32 for ch in text):
        return fallback
    return text


def _mask_secret(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "***")
    if "Bearer " in text:
        return re.sub(r"Bearer\s+\S+", "Bearer ***", text, flags=re.IGNORECASE)
    return text


def _discovery_failure(message: str, elapsed, secret: str = "", *, reason: str = "") -> dict:
    result = {
        "ok": False,
        "status": "FAILED",
        "message": _mask_secret(message, secret)[:300],
        "models": [],
        "latency_ms": elapsed(),
    }
    if reason:
        result["reason"] = reason
    return result


def _discovery_headers(api_key: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _classify_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return "reserved"
    if ip.is_loopback:
        return "loopback"
    if ip.is_link_local:
        return "link_local"
    if ip.is_multicast:
        return "multicast"
    if ip.is_unspecified:
        return "unspecified"
    if ip.is_reserved:
        return "reserved"
    if ip.is_private:
        return "private"
    if ip.is_global:
        return "public"
    return "reserved"


@dataclass(slots=True)
class DnsSnapshot:
    """Immutable DNS authorization snapshot bound to one discovery request."""

    hostname: str
    port: int
    scheme: str
    cname_chain: list[str]
    addresses: list[str]
    classifications: dict[str, str]
    authorized_endpoint: str
    resolved_at: float
    deadline: float
    status: str


_DNS_POOL_WORKERS = 4
_DNS_MAX_PENDING = 16
_DNS_POOL = ThreadPoolExecutor(max_workers=_DNS_POOL_WORKERS, thread_name_prefix="bidcraft-dns")
_DNS_LOCK = threading.Lock()
_DNS_PENDING = 0
_DNS_QUERY_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "bidcraft_dns_query_deadline", default=None
)


def _getaddrinfo_bounded(host: str, port: int, timeout: float):
    """Run blocking getaddrinfo in a bounded pool; never create unbounded threads."""

    global _DNS_PENDING
    if timeout <= 0:
        raise DiscoveryNetworkError("DNS 解析超过总时间预算")
    with _DNS_LOCK:
        if _DNS_PENDING >= _DNS_MAX_PENDING:
            raise DiscoveryNetworkError("DNS 解析队列已满")
        _DNS_PENDING += 1

    def _release(_future) -> None:
        global _DNS_PENDING
        with _DNS_LOCK:
            _DNS_PENDING = max(0, _DNS_PENDING - 1)

    try:
        future = _DNS_POOL.submit(
            socket.getaddrinfo,
            host,
            port,
            0,
            socket.SOCK_STREAM,
        )
    except Exception:
        with _DNS_LOCK:
            _DNS_PENDING = max(0, _DNS_PENDING - 1)
        raise
    future.add_done_callback(_release)
    try:
        return future.result(timeout=timeout)
    except FutureTimeoutError as exc:
        # Python cannot forcibly stop a blocked getaddrinfo call. The bounded pool
        # and pending queue cap prevent unlimited worker/thread growth.
        future.cancel()
        raise DiscoveryNetworkError(f"DNS 解析超时（{timeout:.2f}s）") from exc


def _discover_dns(host: str, port: int):
    configured_timeout = float(settings.model_discovery_dns_timeout_seconds)
    deadline = _DNS_QUERY_DEADLINE.get()
    timeout = configured_timeout
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DiscoveryNetworkError("DNS 解析超过总时间预算")
        timeout = min(timeout, remaining)
    try:
        return _getaddrinfo_bounded(host, port, timeout)
    except DiscoveryNetworkError:
        raise
    except (socket.gaierror, OSError) as exc:
        raise DiscoveryNetworkError("无法解析目标主机") from exc


class DiscoveryNetworkAdapter:
    """Test seam for production DNS validation and pinned-address connection."""

    resolve = staticmethod(_discover_dns)

    @staticmethod
    def client(addresses: list[str], request_timeout: float) -> httpx.Client:
        return _make_discovery_client(addresses, request_timeout)


def _dns_records_for(host: str, port: int) -> tuple[str, list[str]]:
    try:
        infos = DiscoveryNetworkAdapter.resolve(host, port)
    except DiscoveryNetworkError:
        raise
    except (socket.gaierror, OSError) as exc:
        raise DiscoveryNetworkError("无法解析目标主机") from exc
    addresses: list[str] = []
    canonical_candidates: list[str] = []
    for family, _type, _proto, canon, sockaddr in infos:
        if family not in {socket.AF_INET, socket.AF_INET6} or not sockaddr:
            continue
        canonical = str(canon or "").strip().lower().rstrip(".")
        if canonical and canonical not in canonical_candidates:
            canonical_candidates.append(canonical)
        raw = sockaddr[0]
        try:
            normalized = str(ipaddress.ip_address(raw))
        except ValueError:
            continue
        if normalized not in addresses:
            addresses.append(normalized)
    if len(canonical_candidates) > 1:
        raise DiscoveryNetworkError("DNS 返回多个不一致的 canonical 目标")
    canonical = canonical_candidates[0] if canonical_candidates else ""
    return canonical, addresses


def _resolve_addresses(host: str, port: int) -> list[str]:
    _canonical, addresses = _dns_records_for(host, port)
    if not addresses:
        raise DiscoveryNetworkError("目标主机没有可用地址")
    return addresses


def _resolve_dns_snapshot(
    host: str,
    port: int,
    *,
    scheme: str,
    canonical_endpoint: str,
    deadline: float,
) -> DnsSnapshot:
    """Resolve CNAME/A/AAAA into a bounded immutable snapshot.

    System resolvers generally return the final A/AAAA set after their own CNAME
    recursion; the canonical name is still followed up to the configured depth so
    aliases can be recorded and loops/over-depth responses fail closed.
    """

    started = time.monotonic()
    dns_budget = float(settings.model_discovery_dns_budget_seconds)
    dns_deadline = min(deadline, started + dns_budget)
    max_depth = int(settings.model_discovery_dns_max_depth)
    max_addresses = int(settings.model_discovery_dns_max_addresses)
    current = (host or "").strip().lower().rstrip(".")
    seen: set[str] = set()
    chain: list[str] = []
    addresses: list[str] = []
    classifications: dict[str, str] = {}

    for depth in range(max_depth):
        if not current:
            raise DiscoveryNetworkError("DNS 主机名为空")
        if time.monotonic() > dns_deadline:
            raise DiscoveryNetworkError("DNS 解析超过时间预算")
        token = _DNS_QUERY_DEADLINE.set(dns_deadline)
        try:
            canonical, found = _dns_records_for(current, port)
        finally:
            _DNS_QUERY_DEADLINE.reset(token)
        if not found:
            raise DiscoveryNetworkError(f"目标主机 {current} 没有可用地址")
        chain.append(current)
        seen.add(current)
        for address in found:
            if address in addresses:
                continue
            if len(addresses) >= max_addresses:
                raise DiscoveryNetworkError("DNS 地址数量超过上限")
            addresses.append(address)
            classifications[address] = _classify_ip(ipaddress.ip_address(address))
        if not canonical or canonical == current:
            return DnsSnapshot(
                hostname=host.strip().lower().rstrip("."),
                port=port,
                scheme=scheme,
                cname_chain=chain,
                addresses=addresses,
                classifications=classifications,
                authorized_endpoint=canonical_endpoint,
                resolved_at=time.time(),
                deadline=dns_deadline,
                status="RESOLVED",
            )
        if canonical in seen:
            raise DiscoveryNetworkError("CNAME 循环")
        if depth + 1 >= max_depth:
            raise DiscoveryNetworkError("CNAME 递归深度超过上限")
        current = canonical
    raise DiscoveryNetworkError("CNAME 递归深度超过上限")


def _validate_snapshot_addresses(
    snapshot: DnsSnapshot,
    *,
    allow_trusted_private: bool,
) -> list[str]:
    values = set(snapshot.classifications.values())
    if "link_local" in values or "multicast" in values or "unspecified" in values or "reserved" in values:
        raise DiscoveryNetworkError("目标地址属于禁止访问的网络类型")
    if values <= {"loopback"}:
        return snapshot.addresses
    if "loopback" in values:
        raise DiscoveryNetworkError("目标主机同时解析到 loopback 与非 loopback 地址")
    if allow_trusted_private and values <= {"private"}:
        return snapshot.addresses
    if values <= {"public"}:
        return snapshot.addresses
    if "private" in values:
        raise DiscoveryNetworkError("私网地址未登记为可信模型服务")
    raise DiscoveryNetworkError("目标地址类型混合，禁止连接")


def _validate_discovery_addresses(
    host: str,
    port: int,
    *,
    allow_trusted_private: bool,
    provider: str,
    scheme: str = "http",
    canonical_endpoint: str = "",
    deadline: float | None = None,
) -> list[str]:
    # Provider labels are display metadata only; every network decision is based
    # on the resolved address classes below.
    del provider
    snapshot = _resolve_dns_snapshot(
        host,
        port,
        scheme=scheme,
        canonical_endpoint=canonical_endpoint,
        deadline=deadline if deadline is not None else time.monotonic() + settings.model_discovery_dns_budget_seconds,
    )
    return _validate_snapshot_addresses(snapshot, allow_trusted_private=allow_trusted_private)


def _validated_discovery_url(
    base_url: str,
    *,
    provider: str,
    allow_trusted_private: bool,
    deadline: float | None = None,
    diagnostics: dict | None = None,
) -> tuple[str, list[str]]:
    canonical, error = canonical_parse_llm_endpoint(base_url)
    if canonical is None:
        raise DiscoveryNetworkError(error)
    parsed = urlsplit(canonical)
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if diagnostics is not None:
        diagnostics.update(
            provider=provider,
            scheme=parsed.scheme,
            normalized_hostname=host,
            normalized_port=port,
        )
    dns_started = time.monotonic()
    snapshot = _resolve_dns_snapshot(
        host,
        port,
        scheme=parsed.scheme,
        canonical_endpoint=canonical,
        deadline=deadline if deadline is not None else time.monotonic() + settings.model_discovery_budget_seconds,
    )
    try:
        addresses = _validate_snapshot_addresses(
            snapshot,
            allow_trusted_private=allow_trusted_private,
        )
    except DiscoveryNetworkError as exc:
        if diagnostics is not None:
            diagnostics.update(
                dns_status="REJECTED",
                dns_elapsed_ms=int((time.monotonic() - dns_started) * 1000),
                resolved_address_count=len(snapshot.addresses),
                authorized_address_count=0,
                cname_depth=max(0, len(snapshot.cname_chain) - 1),
                failure_stage="dns_validation",
                failure_detail=str(exc)[:200],
            )
        raise
    if diagnostics is not None:
        diagnostics.update(
            dns_status=snapshot.status,
            dns_elapsed_ms=int((time.monotonic() - dns_started) * 1000),
            resolved_address_count=len(snapshot.addresses),
            authorized_address_count=len(addresses),
            cname_depth=max(0, len(snapshot.cname_chain) - 1),
        )
    return canonical, addresses


class _PinnedNetworkBackend(httpcore.SyncBackend):
    """Connect only to validated addresses, while preserving hostname for TLS SNI."""

    def __init__(self, addresses: list[str]):
        super().__init__()
        self._addresses = list(addresses)

    def connect_tcp(  # type: ignore[override]
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ) -> httpcore.NetworkStream:
        last_error: Exception | None = None
        for address in self._addresses:
            try:
                return super().connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (OSError, httpcore.ConnectError) as exc:
                last_error = exc
                continue
        raise DiscoveryNetworkError(str(last_error) if last_error else "无法连接目标地址")


def _make_discovery_client(addresses: list[str], request_timeout: float) -> httpx.Client:
    transport = httpx.HTTPTransport(
        verify=True,
        trust_env=False,
        retries=0,
        limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
    )
    pool = getattr(transport, "_pool", None)
    if pool is None or not hasattr(pool, "_network_backend"):
        raise DiscoveryNetworkError("当前 HTTP 客户端不支持固定的网络后端")
    pool._network_backend = _PinnedNetworkBackend(addresses)
    return httpx.Client(
        transport=transport,
        follow_redirects=False,
        timeout=httpx.Timeout(request_timeout),
    )


def _read_limited_json(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    json_body: dict | None,
    max_bytes: int,
    deadline: float,
    secret: str,
) -> dict | list:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("发现请求超过总时间预算")
    timeout = httpx.Timeout(min(remaining, settings.model_discovery_request_timeout_seconds))
    try:
        with client.stream(
            method,
            url,
            headers=headers,
            json=json_body,
            timeout=timeout,
        ) as response:
            if 300 <= response.status_code < 400:
                raise DiscoveryNetworkError(
                    f"目标端点返回重定向（HTTP {response.status_code}），已拒绝自动跟随"
                )
            if response.status_code in {401, 403}:
                raise PermissionError(f"鉴权失败（HTTP {response.status_code}）")
            if response.status_code >= 400:
                raise DiscoveryNetworkError(f"端点返回 HTTP {response.status_code}")
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_bytes():
                if time.monotonic() > deadline:
                    raise TimeoutError("发现请求超过总时间预算")
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError("模型列表响应体超过大小限制")
                chunks.append(chunk)
            raw = b"".join(chunks)
    except httpx.TimeoutException as exc:
        raise TimeoutError("请求超时") from exc
    except httpx.HTTPError as exc:
        message = _mask_secret(str(exc), secret)
        raise DiscoveryNetworkError(f"连接失败：{message}") from exc
    if time.monotonic() > deadline:
        raise TimeoutError("发现请求超过总时间预算")
    payload = _parse_checked_json(raw, max_bytes=max_bytes, secret=secret)
    if time.monotonic() > deadline:
        raise TimeoutError("发现请求超过总时间预算")
    return payload


def _check_json_depth(value: object, depth: int = 0) -> None:
    if depth > _MAX_DEPTH:
        raise ValueError("端点 JSON 嵌套过深")
    if isinstance(value, dict):
        if len(value) > 600:
            raise ValueError("端点 JSON 字段过多")
        for key, item in value.items():
            if isinstance(key, str) and len(key) > 200:
                raise ValueError("端点 JSON 字段名过长")
            _check_json_depth(item, depth + 1)
    elif isinstance(value, list):
        if len(value) > 500:
            raise ValueError("端点 JSON 数组过长")
        for item in value[:500]:
            _check_json_depth(item, depth + 1)


def _parse_checked_json(
    raw: bytes,
    *,
    max_bytes: int,
    secret: str = "",
) -> dict | list:
    if len(raw) > max_bytes:
        raise ValueError("端点响应体超过大小限制")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("端点返回不是有效 JSON") from exc
    _check_json_depth(payload)
    return payload


def _model_record(
    record: dict,
    *,
    fallback_id: str = "",
    default_owned_by: str = "",
    source: str,
    max_metadata_bytes: int,
) -> tuple[dict | None, str]:
    raw_id = record.get("id") if record.get("id") is not None else record.get("model")
    if raw_id is None:
        raw_id = record.get("name")
    model_id = _clean_model_id(raw_id if raw_id is not None else fallback_id)
    if not model_id:
        return None, "invalid_model_id"
    display = _clean_model_name(
        record.get("display_name") or record.get("name") or model_id,
        model_id,
    )
    context_length, context_status = _extract_context_length(record)
    max_output, output_status = _extract_max_output(record)
    metadata = _bounded_metadata(record, max_metadata_bytes)
    confidence = "unknown"
    if context_status == "REPORTED" or output_status == "REPORTED":
        confidence = "reported"
    item = {
        "id": model_id,
        "name": display,
        "context_length": context_length,
        "max_output_tokens": max_output,
        "context_length_status": context_status,
        "max_output_tokens_status": output_status,
        "owned_by": _safe_metadata_scalar(record.get("owned_by")) or default_owned_by,
        "metadata": metadata,
        "metadata_source": source,
        "confidence": confidence,
    }
    return item, ""


def _bounded_ollama_show(
    client: httpx.Client,
    base: str,
    model_id: str,
    headers: dict[str, str],
    deadline: float,
    secret: str,
) -> dict | None:
    try:
        payload = _read_limited_json(
            client,
            "POST",
            f"{base}/api/show",
            headers=headers,
            json_body={"name": model_id},
            max_bytes=settings.model_discovery_max_metadata_bytes,
            deadline=deadline,
            secret=secret,
        )
    except TimeoutError:
        return None
    except (DiscoveryNetworkError, PermissionError, ValueError):
        return None
    if isinstance(payload, dict):
        # Large Base64/modelfile blobs are not needed and can be megabytes long.
        # Also refuse responses that report an unsafely nested structure.
        compact = {k: v for k, v in payload.items() if k not in {"modelfile", "template"}}
        try:
            _check_json_depth(compact)
        except ValueError:
            return None
        return compact
    return None


def _discover_ollama(
    base_url: str,
    *,
    provider: str,
    api_key: str,
    started: float,
    deadline: float,
    diagnostics: dict | None = None,
) -> dict:
    def elapsed() -> int:
        return int((time.monotonic() - started) * 1000)

    trusted_set = _canonical_endpoint_values(settings.model_discovery_trusted_private_endpoints)
    candidate_base = api_base(base_url)
    # Ollama's native API lives at the server root even when users keep /v1.
    ollama_base = candidate_base.removesuffix("/v1")
    canonical, addresses = _validated_discovery_url(
        ollama_base,
        provider=provider,
        allow_trusted_private=ollama_base in trusted_set,
        deadline=deadline,
        diagnostics=diagnostics,
    )
    headers = _discovery_headers(api_key)
    with DiscoveryNetworkAdapter.client(addresses, settings.model_discovery_request_timeout_seconds) as client:
        try:
            payload = _read_limited_json(
                client,
                "GET",
                f"{canonical}/api/tags",
                headers=headers,
                json_body=None,
                max_bytes=settings.model_discovery_max_response_bytes,
                deadline=deadline,
                secret=api_key,
            )
        except PermissionError as exc:
            return _discovery_failure(str(exc), elapsed, api_key, reason="auth_failed")
        except TimeoutError:
            return _discovery_failure("发现请求超时", elapsed, api_key, reason="timeout")
        except (DiscoveryNetworkError, ValueError) as exc:
            return _discovery_failure(f"Ollama 发现失败：{exc}", elapsed, api_key, reason="network")
        raw = payload.get("models") if isinstance(payload, dict) else None
        raw_list = raw if isinstance(raw, list) else []
        if not raw_list:
            return _discovery_failure("Ollama 未返回可用模型", elapsed, api_key, reason="empty")
        max_models = settings.model_discovery_max_models
        truncated = len(raw_list) > max_models
        entries: list[dict] = []
        invalid = 0
        for item in raw_list[:max_models]:
            if not isinstance(item, dict):
                invalid += 1
                continue
            record, _reason = _model_record(
                item,
                default_owned_by="ollama",
                source="ollama_metadata",
                max_metadata_bytes=settings.model_discovery_max_metadata_bytes,
            )
            if record is None:
                invalid += 1
                continue
            entries.append(record)
        if not entries:
            return _discovery_failure("Ollama 未返回有效模型", elapsed, api_key, reason="invalid")
        models: list[dict] = []
        failed_shows = 0
        timeouts = 0
        max_workers = settings.model_discovery_max_concurrency
        pool = ThreadPoolExecutor(max_workers=max_workers)
        try:
            def finish(record: dict, future) -> None:
                nonlocal failed_shows, timeouts
                show = None
                if future is None:
                    if time.monotonic() >= deadline:
                        timeouts += 1
                else:
                    remaining = max(0.0, deadline - time.monotonic())
                    done, _pending = wait([future], timeout=remaining + 0.05)
                    if done:
                        try:
                            show = future.result()
                        except (OSError, ValueError, TimeoutError, httpx.HTTPError):
                            show = None
                    else:
                        future.cancel()
                        timeouts += 1
                if show is None:
                    failed_shows += 1
                    models.append(
                        {
                            **record,
                            "context_length_status": "UNKNOWN",
                            "max_output_tokens_status": "UNKNOWN",
                        }
                    )
                    return
                merged = {**record, **{k: v for k, v in show.items() if k not in {"modelfile", "template"}}}
                context_length, context_status = _extract_context_length(merged)
                max_output, output_status = _extract_max_output(merged)
                metadata = _bounded_metadata(
                    {**(record.get("metadata") or {}), **(show or {})},
                    settings.model_discovery_max_metadata_bytes,
                )
                models.append(
                    {
                        **record,
                        "context_length": context_length,
                        "max_output_tokens": max_output,
                        "context_length_status": context_status,
                        "max_output_tokens_status": output_status,
                        "metadata": metadata,
                        "metadata_source": (
                            "ollama_show"
                            if (context_status != "UNKNOWN" or metadata.get("capabilities"))
                            else "ollama_metadata"
                        ),
                        "confidence": (
                            "reported"
                            if (context_status == "REPORTED" or output_status == "REPORTED")
                            else "unknown"
                        ),
                    }
                )

            pending: list[tuple[dict, object]] = []
            for record in entries:
                if time.monotonic() >= deadline:
                    failed_shows += 1
                    timeouts += 1
                    models.append(
                        {
                            **record,
                            "context_length_status": "UNKNOWN",
                            "max_output_tokens_status": "UNKNOWN",
                        }
                    )
                    continue
                future = pool.submit(
                    _bounded_ollama_show,
                    client,
                    canonical,
                    record["id"],
                    headers,
                    deadline,
                    api_key,
                )
                pending.append((record, future))
                if len(pending) >= max_workers:
                    done_record, done_future = pending.pop(0)
                    finish(done_record, done_future)
            for record, future in pending:
                finish(record, future)
        finally:
            # Never leave timed-out probes running in background threads.
            pool.shutdown(wait=True, cancel_futures=True)
        partial = failed_shows > 0 or truncated or invalid > 0
        status = "PARTIAL" if partial else "OK"
        message_parts = [f"已从 Ollama 获取 {len(models)} 个模型"]
        if partial:
            message_parts.append(
                f"其中 {failed_shows} 个模型详情未获取（{'超时' if timeouts else '部分失败'}）"
            )
        if truncated:
            message_parts.append(f"模型数量超过上限 {max_models}，仅返回前 {max_models} 个")
        if invalid:
            message_parts.append(f"已忽略 {invalid} 条无效模型记录")
        return {
            "ok": True,
            "status": status,
            "message": "；".join(message_parts),
            "models": models,
            "latency_ms": elapsed(),
            "failed_model_count": failed_shows,
            "truncated": truncated,
        }


def discover_models(
    base_url: str,
    *,
    provider: str = "openai",
    kind: str = "chat",
    api_key: str = "",
) -> dict:
    """Read model IDs and metadata from an admin-configured endpoint.

    The returned payload never contains the API key. Outbound discovery goes
    through the unified authorization service, validates all DNS answers and
    connects only to pinned addresses (no redirects, no API key leaks).
    """
    started = time.monotonic()
    deadline = started + settings.model_discovery_budget_seconds
    diagnostics: dict = {
        "discovery_request_id": uuid4().hex,
        "provider": provider,
        "total_budget_ms": int(settings.model_discovery_budget_seconds * 1000),
        "cancellation_status": "none",
    }
    result = _discover_models_impl(
        base_url,
        provider=provider,
        kind=kind,
        api_key=api_key,
        started=started,
        deadline=deadline,
        diagnostics=diagnostics,
    )
    now = time.monotonic()
    reason = str(result.get("reason") or "")
    diagnostics.update(
        status=result.get("status", "FAILED"),
        failure_stage=diagnostics.get("failure_stage") or reason or "",
        partial_success=result.get("status") == "PARTIAL",
        failed_model_count=int(result.get("failed_model_count") or 0),
        total_elapsed_ms=int((now - started) * 1000),
        deadline_remaining_ms=max(0, int((deadline - now) * 1000)),
    )
    if reason == "timeout" or "超时" in str(result.get("message") or ""):
        diagnostics["cancellation_status"] = "timed_out"
    result["diagnostics"] = diagnostics
    return result


def _discover_models_impl(
    base_url: str,
    *,
    provider: str = "openai",
    kind: str = "chat",
    api_key: str = "",
    started: float,
    deadline: float,
    diagnostics: dict,
) -> dict:
    del kind  # Reserved for provider-specific discovery policy; listing is shared.

    def elapsed() -> int:
        return int((time.monotonic() - started) * 1000)

    base = api_base(base_url)
    if not base:
        return _discovery_failure("未填写 Base URL", elapsed, api_key, reason="invalid_url")

    allowed, reason = authorize_model_discovery_request(
        provider,
        base_url,
        settings_obj=settings,
    )
    if not allowed:
        return _discovery_failure(f"未授权模型发现：{reason}", elapsed, api_key, reason="unauthorized")

    canonical, _error = canonical_parse_llm_endpoint(base)
    if canonical is None:
        return _discovery_failure("Base URL 格式不正确，请填写 http(s) 根地址", elapsed, api_key, reason="invalid_url")

    if provider == "ollama":
        try:
            return _discover_ollama(
                base_url,
                provider=provider,
                api_key=api_key,
                started=started,
                deadline=deadline,
                diagnostics=diagnostics,
            )
        except DiscoveryNetworkError as exc:
            return _discovery_failure(f"Ollama 发现失败：{exc}", elapsed, api_key, reason="ssrf_blocked")

    trusted_set = _canonical_endpoint_values(settings.model_discovery_trusted_private_endpoints)
    allow_trusted_private = canonical in trusted_set
    try:
        canonical, addresses = _validated_discovery_url(
            canonical,
            provider=provider,
            allow_trusted_private=allow_trusted_private,
            deadline=deadline,
            diagnostics=diagnostics,
        )
    except DiscoveryNetworkError as exc:
        return _discovery_failure(f"端点地址被安全检查拒绝：{exc}", elapsed, api_key, reason="ssrf_blocked")

    if urlsplit(canonical).scheme == "http" and (
        not any(_classify_ip(ipaddress.ip_address(a)) == "loopback" for a in addresses)
        and not allow_trusted_private
    ):
        return _discovery_failure("非本地/非可信部署模型服务仅允许 HTTPS", elapsed, api_key, reason="insecure_scheme")

    headers = _discovery_headers(api_key)
    with DiscoveryNetworkAdapter.client(addresses, settings.model_discovery_request_timeout_seconds) as client:
        try:
            payload = _read_limited_json(
                client,
                "GET",
                f"{canonical}/models",
                headers=headers,
                json_body=None,
                max_bytes=settings.model_discovery_max_response_bytes,
                deadline=deadline,
                secret=api_key,
            )
        except PermissionError as exc:
            return _discovery_failure(str(exc), elapsed, api_key, reason="auth_failed")
        except TimeoutError:
            return _discovery_failure("发现请求超时", elapsed, api_key, reason="timeout")
        except (DiscoveryNetworkError, ValueError) as exc:
            return _discovery_failure(f"获取模型列表失败：{exc}", elapsed, api_key, reason="network")

    if isinstance(payload, list):
        raw = payload
    elif isinstance(payload, dict):
        raw = payload.get("data")
        if raw is None:
            raw = payload.get("models")
    else:
        raw = []
    if not isinstance(raw, list):
        raw = []
    max_models = settings.model_discovery_max_models
    truncated = len(raw) > max_models
    models: list[dict] = []
    invalid = 0
    for item in raw[:max_models]:
        if isinstance(item, str):
            record, reason = _model_record(
                {"id": item},
                source="endpoint_metadata",
                max_metadata_bytes=settings.model_discovery_max_metadata_bytes,
            )
        elif isinstance(item, dict):
            record, reason = _model_record(
                item,
                source="endpoint_metadata",
                max_metadata_bytes=settings.model_discovery_max_metadata_bytes,
            )
        else:
            invalid += 1
            continue
        if record is None:
            invalid += 1
            continue
        models.append(record)
    if not models:
        return _discovery_failure("端点未返回可用模型", elapsed, api_key, reason="empty")
    status = "PARTIAL" if invalid or truncated else "OK"
    parts = [f"已获取 {len(models)} 个模型"]
    if truncated:
        parts.append(f"模型数量超过上限 {max_models}，仅返回前 {max_models} 个")
    if invalid:
        parts.append(f"已忽略 {invalid} 条无效模型记录")
    return {
        "ok": True,
        "status": status,
        "message": "；".join(parts),
        "models": models,
        "latency_ms": elapsed(),
        "truncated": truncated,
    }

def _test_chat(config: ModelConfig, headers: dict, base: str, elapsed) -> tuple[bool, str, int]:
    try:
        response = httpx.post(
            f"{base}/chat/completions",
            headers=headers,
            json={
                "model": config.model,
                "messages": [{"role": "user", "content": "ping"}],
                "max_tokens": 1,
                "temperature": 0,
            },
            timeout=TIMEOUT,
        )
        response.raise_for_status()
        return True, "对话接口可用", elapsed()
    except httpx.HTTPStatusError as exc:
        return False, f"对话失败：HTTP {exc.response.status_code} {exc.response.text[:160]}", elapsed()
    except httpx.HTTPError as exc:
        return False, f"连接失败：{exc}", elapsed()


def _test_rerank(config: ModelConfig, headers: dict, base: str, elapsed) -> tuple[bool, str, int]:
    try:
        response = httpx.post(
            f"{base}/rerank",
            headers=headers,
            json={
                "model": config.model,
                "query": "投标文件",
                "documents": ["投标文件示例片段"],
                "top_n": 1,
            },
            timeout=TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
        results = payload.get("results", payload.get("data")) if isinstance(payload, dict) else None
        if not isinstance(results, list) or not results:
            return False, "重排接口未返回结果", elapsed()
        return True, "重排接口可用", elapsed()
    except httpx.HTTPStatusError as exc:
        return False, f"重排请求失败：HTTP {exc.response.status_code}", elapsed()
    except (httpx.HTTPError, ValueError) as exc:
        return False, f"连接失败：{exc}", elapsed()


def _test_embedding(config: ModelConfig, headers: dict, base: str, elapsed) -> tuple[bool, str, int]:
    try:
        response = httpx.post(
            f"{base}/embeddings",
            headers=headers,
            json={"model": config.model, "input": "ping"},
            timeout=TIMEOUT,
        )
        response.raise_for_status()
        data = response.json().get("data") or []
        dimension = len((data[0] or {}).get("embedding") or []) if data else 0
        return True, f"向量接口可用，维度 {dimension}", elapsed()
    except httpx.HTTPStatusError as exc:
        return False, f"向量请求失败：HTTP {exc.response.status_code}", elapsed()
    except httpx.HTTPError as exc:
        return False, f"连接失败：{exc}", elapsed()
