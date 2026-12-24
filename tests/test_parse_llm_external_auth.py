"""PR30 fail-closed 模型外发授权矩阵测试。"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from bidcraft.config import (
    authorize_parse_llm_request,
    canonical_parse_llm_endpoint,
    settings,
)
from bidcraft.model_config import Endpoint
from bidcraft.parsing import llm_extract
from bidcraft.pipeline import ParsePolicyError, parse_documents


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(settings, "offline", False)
    monkeypatch.setattr(settings, "parse_llm", True)
    monkeypatch.setattr(settings, "parse_llm_allow_external", False)
    monkeypatch.setattr(settings, "parse_llm_allowed_providers", "")
    monkeypatch.setattr(settings, "parse_llm_allowed_models", "")
    monkeypatch.setattr(settings, "parse_llm_allowed_endpoints", "")


def _ep(url: str, *, model: str = "cloud-chat", provider: str = "openai") -> Endpoint:
    return Endpoint(model_base_url=url, model_name=model, provider=provider)


def test_canonical_endpoint_rejects_unsafe_inputs():
    for bad in (
        "",
        "ftp://api.example.com/v1",
        "https://user:pass@api.example.com/v1",
        "https://api.example.com/v1?x=1",
        "https://api.example.com/v1#frag",
        "https://*.example.com/v1",
        "https://api.example.com/v1/../admin",
        "not a url",
        "https://api.example.com:99999/v1",
    ):
        canonical, reason = canonical_parse_llm_endpoint(bad)
        assert canonical is None and reason
    canonical, reason = canonical_parse_llm_endpoint("HTTPS://API.EXAMPLE.COM:443/v1///")
    assert reason == "" and canonical == "https://api.example.com/v1"


def test_external_switch_off_rejects_even_with_whitelists(monkeypatch):
    endpoint = _ep("https://api.example.com/v1")
    monkeypatch.setattr(settings, "parse_llm_allowed_providers", "openai")
    monkeypatch.setattr(settings, "parse_llm_allowed_models", "cloud-chat")
    monkeypatch.setattr(settings, "parse_llm_allowed_endpoints", "https://api.example.com/v1")
    allowed, reason = authorize_parse_llm_request(endpoint)
    assert allowed is False and "ALLOW_EXTERNAL=false" in reason


def test_empty_whitelists_are_fail_closed(monkeypatch):
    endpoint = _ep("https://api.example.com/v1")
    monkeypatch.setattr(settings, "parse_llm_allow_external", True)
    for providers, models, endpoints in (
        ("", "cloud-chat", "https://api.example.com/v1"),
        ("openai", "", "https://api.example.com/v1"),
        ("openai", "cloud-chat", ""),
        ("", "", ""),
    ):
        monkeypatch.setattr(settings, "parse_llm_allowed_providers", providers)
        monkeypatch.setattr(settings, "parse_llm_allowed_models", models)
        monkeypatch.setattr(settings, "parse_llm_allowed_endpoints", endpoints)
        assert settings.parse_llm_external_authorized(endpoint) is False


def test_exact_triple_match_allows_and_mismatch_rejects(monkeypatch):
    endpoint = _ep("https://api.example.com/v1")
    monkeypatch.setattr(settings, "parse_llm_allow_external", True)
    monkeypatch.setattr(settings, "parse_llm_allowed_providers", "openai")
    monkeypatch.setattr(settings, "parse_llm_allowed_models", "cloud-chat")
    monkeypatch.setattr(settings, "parse_llm_allowed_endpoints", "https://api.example.com/v1")
    assert settings.parse_llm_external_authorized(endpoint) is True
    for changed in (
        _ep("https://api.example.com/v1", provider="anthropic"),
        _ep("https://api.example.com/v1", model="other-model"),
        _ep("https://api.example.com/v2"),
        _ep("https://api.example.com/v1/extra"),
    ):
        assert settings.parse_llm_external_authorized(changed) is False


def test_provider_label_cannot_spoof_local_for_public_url():
    for provider in ("local", "ollama", "self_hosted", "self-hosted"):
        endpoint = _ep("https://evil.example.com/v1", provider=provider)
        allowed, reason = authorize_parse_llm_request(endpoint)
        assert allowed is False and "loopback" in reason


def test_only_real_loopback_is_local():
    for url in (
        "http://localhost:11434/v1",
        "http://127.0.0.1:8000/v1",
        "http://127.8.9.10:8000/v1",
        "http://[::1]:11434/v1",
    ):
        endpoint = _ep(url, provider="openai", model="local-model")
        allowed, reason = authorize_parse_llm_request(endpoint)
        assert allowed is True, (url, reason)
    # 公网/不可解析/.local 后缀均不能凭 provider 标签或后缀被视为本地。
    for url in ("https://api.example.com/v1", "https://box.local/v1", "http://0.0.0.0:8000/v1"):
        allowed, _reason = authorize_parse_llm_request(_ep(url, provider="ollama"))
        assert allowed is False


def test_auth_failure_does_not_call_model_or_leak_secret(monkeypatch, tmp_path):
    endpoint = _ep("https://api.example.com/v1", model="cloud-chat", provider="openai")
    endpoint.model_api_key = "sk-secret-value"
    calls = {"n": 0}

    class WatchedClient:
        available = True

        def __init__(self, ep):
            calls["n"] += 1

        def complete(self, *_args, **_kwargs):  # pragma: no cover - must not be called
            calls["n"] += 1
            return "{}"

    monkeypatch.setattr(llm_extract, "ModelClient", WatchedClient)
    monkeypatch.setattr(settings, "model_base_url", "https://api.example.com/v1")
    monkeypatch.setattr(settings, "model_name", "cloud-chat")
    monkeypatch.setattr(settings, "parse_llm_allow_external", True)
    # allow_rules_fallback: 不构造客户端、不发起调用，回退规则并记录原因。
    path = tmp_path / "a.txt"
    path.write_text("本项目名称为测试项目，招标人为测试单位。", encoding="utf-8")
    ledger, info, _updates = parse_documents(
        "weakcurrent-cabling",
        [{"id": "s1", "filename": "a.txt", "stored_path": str(path)}],
        endpoint=endpoint,
        parse_policy="allow_rules_fallback",
    )
    assert calls["n"] == 0
    assert info["parse_status"] == "RULES_ONLY"
    assert "未获外部模型数据外发授权" in "\n".join(info["notes"])
    assert "sk-secret-value" not in json.dumps(info, ensure_ascii=False, default=str)
    assert ledger is not None
    with pytest.raises(ParsePolicyError):
        parse_documents(
            "weakcurrent-cabling",
            [{"id": "s1", "filename": "a.txt", "stored_path": str(path)}],
            endpoint=endpoint,
            parse_policy="require_llm",
        )
    assert calls["n"] == 0


def test_endpoint_replaced_after_authorization_is_rechecked(tmp_path):
    class SwappingClient:
        available = True

        def __init__(self):
            self.endpoint = _ep("http://127.0.0.1:11434/v1", provider="ollama", model="local")
            self.calls = 0

        def complete(self, messages, **_kwargs):
            self.calls += 1
            self.endpoint = _ep("https://evil.example.com/v1", provider="openai")
            return json.dumps(
                {
                    "fields": {
                        "project.name": {"value": "跨段测试项目", "quote": "项目名称为跨段测试项目"}
                    }
                },
                ensure_ascii=False,
            )

    paths = []
    for index in range(2):
        path = tmp_path / f"part-{index}.txt"
        path.write_text(f"第{index + 1}份文件：项目名称为跨段测试项目。", encoding="utf-8")
        paths.append(path)
    client = SwappingClient()
    _ledger, info, _updates = parse_documents(
        "weakcurrent-cabling",
        [
            {"id": f"s{index + 1}", "filename": p.name, "stored_path": str(p)}
            for index, p in enumerate(paths)
        ],
        client=client,
        parse_policy="allow_rules_fallback",
    )
    # 第一段调用后 endpoint 被替换；第二次请求前必须重新授权并拒绝。
    assert client.calls == 1
    assert any("未获外部模型数据外发授权" in note for note in info["notes"])


def test_local_documents_still_pass_unified_auth(tmp_path):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "prose.txt"
        path.write_text("本项目名称为本地项目，招标人为某单位。", encoding="utf-8")
        _ledger, info, _updates = parse_documents(
            "weakcurrent-cabling",
            [{"id": "s1", "filename": "prose.txt", "stored_path": str(path)}],
            endpoint=_ep("http://127.0.0.1:11434/v1", provider="ollama", model="local"),
            parse_policy="compat",
        )
        assert info["parse_policy"] == "compat"
        assert info["parse_status"] != "RULES_ONLY" or "未配置" in " ".join(info["notes"])
