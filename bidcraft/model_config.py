"""Resolve admin-managed model endpoints and test connectivity."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select

from .config import settings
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
_DISCOVERY_TIMEOUT = 8.0
_OLLAMA_SHOW_TIMEOUT = 4.0


def _positive_int(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = int(value)
        return number if number > 0 else None
    if isinstance(value, str):
        text = value.strip().lower().replace(",", "")
        match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([km])?", text)
        if match:
            number = float(match.group(1))
            suffix = match.group(2)
            if suffix == "k":
                number *= 1000
            elif suffix == "m":
                number *= 1_000_000
            result = int(number)
            return result if result > 0 else None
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
                if number:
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


def _extract_context_length(item: dict) -> int | None:
    found: list[int] = []
    _collect_positive_ints(item, _is_context_key, found)
    return max(found) if found else None


def _extract_max_output(item: dict) -> int | None:
    # A model's context length is not a safe substitute for its output limit.
    found: list[int] = []
    _collect_positive_ints(
        item,
        lambda key: _is_output_key(key) and not _is_context_key(key),
        found,
    )
    return max(found) if found else None


def _discovery_metadata(item: dict) -> dict:
    metadata: dict = {}
    for key in (
        "family",
        "families",
        "parameter_size",
        "quantization_level",
        "format",
        "size",
        "capabilities",
        "type",
        "owned_by",
    ):
        value = item.get(key)
        if value not in (None, "", [], {}):
            metadata[key] = value
    details = item.get("details")
    if isinstance(details, dict):
        for key in ("family", "families", "parameter_size", "quantization_level", "format"):
            if details.get(key) not in (None, "", [], {}) and key not in metadata:
                metadata[key] = details[key]
    return metadata


def _mask_secret(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "***")
    return text


def _discovery_failure(message: str, elapsed, secret: str = "") -> dict:
    return {
        "ok": False,
        "message": _mask_secret(message, secret)[:300],
        "models": [],
        "latency_ms": elapsed(),
    }


def _discovery_headers(api_key: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _ollama_show(base: str, name: str, headers: dict[str, str]) -> dict:
    try:
        response = httpx.post(
            f"{base}/api/show",
            headers=headers,
            json={"name": name},
            timeout=min(TIMEOUT, _OLLAMA_SHOW_TIMEOUT),
        )
        if response.status_code != 200:
            return {}
        payload = response.json()
        return payload if isinstance(payload, dict) else {}
    except (httpx.HTTPError, ValueError):
        return {}


def discover_models(
    base_url: str,
    *,
    provider: str = "openai",
    kind: str = "chat",
    api_key: str = "",
) -> dict:
    """Read model IDs and metadata from an admin-configured endpoint.

    The returned payload never contains the API key. Context length and output
    limits are only reported when the endpoint itself exposes them; we do not
    guess values from model names.
    """
    del kind  # Reserved for provider-specific discovery policy; listing is shared.
    started = time.monotonic()

    def elapsed() -> int:
        return int((time.monotonic() - started) * 1000)

    base = api_base(base_url)
    if not base:
        return _discovery_failure("未填写 Base URL", elapsed, api_key)
    try:
        parsed = urlsplit(base)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            return _discovery_failure("Base URL 格式不正确，请填写 http(s) 根地址", elapsed, api_key)
    except ValueError:
        return _discovery_failure("Base URL 格式不正确", elapsed, api_key)

    headers = _discovery_headers(api_key)
    if provider == "ollama":
        # Ollama's native API lives at the server root even when users keep the
        # OpenAI-compatible /v1 suffix in the Base URL field.
        ollama_base = base.removesuffix("/v1")
        try:
            response = httpx.get(
                f"{ollama_base}/api/tags", headers=headers, timeout=_DISCOVERY_TIMEOUT
            )
        except httpx.HTTPError as exc:
            return _discovery_failure(f"Ollama 连接失败：{exc}", elapsed, api_key)
        if response.status_code in {401, 403}:
            return _discovery_failure(f"鉴权失败（HTTP {response.status_code}）", elapsed, api_key)
        if response.status_code >= 400:
            return _discovery_failure(f"Ollama 返回 HTTP {response.status_code}", elapsed, api_key)
        try:
            payload = response.json()
        except ValueError:
            return _discovery_failure("Ollama /api/tags 返回不是有效 JSON", elapsed, api_key)
        raw = payload.get("models") if isinstance(payload, dict) else None
        raw_list = raw if isinstance(raw, list) else []
        models: list[dict] = []
        for item in raw_list[:100]:
            if not isinstance(item, dict):
                continue
            model_id = str(
                item.get("name") or item.get("model") or item.get("id") or ""
            ).strip()
            if not model_id:
                continue
            show = _ollama_show(ollama_base, model_id, headers)
            merged = {**item, **{k: v for k, v in show.items() if k != "modelfile"}}
            display_name = str(
                item.get("display_name")
                or item.get("name")
                or show.get("name")
                or model_id
            ).strip()
            models.append(
                {
                    "id": model_id,
                    "name": display_name or model_id,
                    "context_length": _extract_context_length(merged),
                    "max_output_tokens": _extract_max_output(merged),
                    "owned_by": str(item.get("owned_by") or "ollama"),
                    "metadata": _discovery_metadata(merged),
                }
            )
        if not models:
            return _discovery_failure("Ollama 未返回可用模型", elapsed, api_key)
        return {
            "ok": True,
            "message": f"已从 Ollama 获取 {len(models)} 个模型",
            "models": models,
            "latency_ms": elapsed(),
        }

    try:
        response = httpx.get(f"{base}/models", headers=headers, timeout=_DISCOVERY_TIMEOUT)
    except httpx.HTTPError as exc:
        return _discovery_failure(f"连接失败：{exc}", elapsed, api_key)
    if response.status_code in {401, 403}:
        return _discovery_failure(f"鉴权失败（HTTP {response.status_code}）", elapsed, api_key)
    if response.status_code >= 400:
        return _discovery_failure(f"获取模型列表失败（HTTP {response.status_code}）", elapsed, api_key)
    try:
        payload = response.json()
    except ValueError:
        return _discovery_failure("模型列表响应不是有效 JSON", elapsed, api_key)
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
    models = []
    for item in raw[:200]:
        if isinstance(item, str):
            model_id = item.strip()
            record: dict = {"id": model_id, "name": model_id}
        elif isinstance(item, dict):
            record = item
            model_id = str(
                item.get("id") or item.get("model") or item.get("name") or ""
            ).strip()
        else:
            continue
        if not model_id:
            continue
        display_name = str(
            record.get("name")
            or record.get("display_name")
            or model_id
        ).strip()
        models.append(
            {
                "id": model_id,
                "name": display_name or model_id,
                "context_length": _extract_context_length(record),
                "max_output_tokens": _extract_max_output(record),
                "owned_by": str(record.get("owned_by") or ""),
                "metadata": _discovery_metadata(record),
            }
        )
    if not models:
        return _discovery_failure("端点未返回可用模型", elapsed, api_key)
    return {
        "ok": True,
        "message": f"已获取 {len(models)} 个模型",
        "models": models,
        "latency_ms": elapsed(),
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
