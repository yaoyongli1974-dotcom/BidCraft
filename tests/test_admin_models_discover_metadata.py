"""Model metadata validation and capability trust boundaries."""

from __future__ import annotations

import pytest

from bidcraft import model_config as model_config_module

pytest.importorskip("httpx")


def test_context_and_output_are_separate_and_ambiguous_values_are_not_guessed():
    record = {
        "id": "model-a",
        "name": "Model A",
        "context_length": 8192,
        "context_window": 16384,
        "max_tokens": 2048,
    }
    item, reason = model_config_module._model_record(
        record,
        source="endpoint_metadata",
        max_metadata_bytes=256_000,
    )
    assert reason == ""
    assert item["context_length"] is None
    assert item["context_length_status"] == "AMBIGUOUS"
    assert item["max_output_tokens"] == 2048
    assert item["max_output_tokens_status"] == "REPORTED"
    assert item["confidence"] == "reported"
    assert item["metadata_source"] == "endpoint_metadata"


def test_unknown_output_is_not_derived_from_context_window():
    item, reason = model_config_module._model_record(
        {"id": "model-b", "context_length": 131072},
        source="endpoint_metadata",
        max_metadata_bytes=256_000,
    )
    assert reason == ""
    assert item["context_length"] == 131072
    assert item["max_output_tokens"] is None
    assert item["max_output_tokens_status"] == "UNKNOWN"
    assert item["metadata_source"] == "endpoint_metadata"


def test_invalid_context_values_are_ignored_without_false_capability():
    for bad in (True, False, 0, -1, -8192, 1.5, "0", "-3", "nan", "inf", 10**20, "abc"):
        item, reason = model_config_module._model_record(
            {"id": "model-c", "context_length": bad, "max_output_tokens": bad},
            source="endpoint_metadata",
            max_metadata_bytes=256_000,
        )
        assert reason == ""
        assert item["context_length"] is None
        assert item["context_length_status"] == "UNKNOWN"
        assert item["max_output_tokens"] is None
        assert item["max_output_tokens_status"] == "UNKNOWN"


def test_model_id_and_metadata_are_sanitized():
    item, reason = model_config_module._model_record(
        {
            "id": "https://evil.example/model",
            "name": "bad",
        },
        source="endpoint_metadata",
        max_metadata_bytes=256_000,
    )
    assert item is None
    assert reason == "invalid_model_id"

    item, reason = model_config_module._model_record(
        {
            "id": "good-model",
            "name": "Good\nInjected",
            "owned_by": "https://evil.example/owner",
            "api_key": "sk-secret",
            "token": "secret-token",
            "authorization": "Bearer x",
            "details": {"family": "qwen", "parameter_size": "32B"},
            "family": "qwen",
        },
        source="ollama_metadata",
        max_metadata_bytes=256_000,
    )
    assert reason == ""
    assert item["id"] == "good-model"
    assert item["name"] == "good-model"  # control characters rejected, fallback to ID
    assert "sk-secret" not in str(item)
    assert "secret-token" not in str(item)
    assert "Bearer" not in str(item)
    assert item["metadata"]["family"] == "qwen"
    assert item["metadata"]["parameter_size"] == "32B"
    assert item["owned_by"] == ""


def test_metadata_source_and_confidence_are_explicit():
    item, _ = model_config_module._model_record(
        {"id": "plain"},
        source="ollama_metadata",
        max_metadata_bytes=256_000,
    )
    assert item["metadata_source"] == "ollama_metadata"
    assert item["confidence"] == "unknown"
    assert item["context_length_status"] == "UNKNOWN"
    assert item["max_output_tokens_status"] == "UNKNOWN"
