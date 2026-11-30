"""三模式对比的确定性指标与 NOT VERIFIED 契约测试。"""

from __future__ import annotations

import hashlib
import json

import pytest

from bidcraft.evaluation.rerank_benchmark import (
    CATEGORIES,
    METRIC_KEYS,
    NOT_VERIFIED,
    compare_modes,
    load_rerank_dataset,
    rerank_benchmark_status,
)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _write_dataset(root, *, synthetic: bool = False, bad_hash: bool = False) -> None:
    root.mkdir(parents=True, exist_ok=True)
    documents = [
        {
            "id": f"ZB-{index}",
            "text": f"{category} 招标文件正文 阻燃线缆 技术指标 {index}",
            "category": category,
            "sha256": "",
        }
        for index, category in enumerate(CATEGORIES)
    ]
    for document in documents:
        document["sha256"] = _sha256(document["text"])
    if bad_hash:
        documents[0]["sha256"] = "0" * 64
    data = {
        "schema": 1,
        "label": "人工标注真实语料单元自检",
        "version": "1.0",
        "source": "user-provided",
        "synthetic": synthetic,
        "documents": documents,
        "queries": [
            {
                "id": "q1",
                "text": "阻燃线缆 技术指标",
                "category": "技术规格",
                "qrels": ["ZB-2", "ZB-0"],
                "annotated_by": "测试标注员",
            }
        ],
    }
    (root / "rerank_benchmark.json").write_text(
        json.dumps(data, ensure_ascii=False), encoding="utf-8"
    )


def test_missing_dataset_is_not_verified_with_all_metrics_none(tmp_path):
    status = rerank_benchmark_status(tmp_path)
    assert status["ready"] is False

    report = compare_modes(status)
    assert report["status"] == NOT_VERIFIED
    assert report["measured"] is False
    for mode in ("A", "B", "C"):
        assert report["modes"][mode]["status"] == NOT_VERIFIED
        assert all(value is None for value in report["modes"][mode]["metrics"].values())


@pytest.mark.parametrize(("synthetic", "bad_hash"), [(True, False), (False, True)])
def test_synthetic_or_bad_fingerprint_is_rejected(tmp_path, synthetic, bad_hash):
    _write_dataset(tmp_path, synthetic=synthetic, bad_hash=bad_hash)
    status = rerank_benchmark_status(tmp_path)
    assert status["ready"] is False
    with pytest.raises(ValueError):
        load_rerank_dataset(tmp_path)


def test_valid_dataset_computes_three_mode_metrics(tmp_path):
    _write_dataset(tmp_path)
    status = rerank_benchmark_status(tmp_path)
    assert status["ready"] is True
    assert status["queries"] == 1
    assert len(status["dataset_sha256"]) == 64

    run = {"q1": ["ZB-0", "ZB-2"]}
    diagnostics = {
        "q1": {"latency_ms": 100, "success": True, "fallback": False},
    }
    report = compare_modes(
        status, {mode: {"run": run, "diagnostics": diagnostics} for mode in ("A", "B", "C")}
    )
    assert report["status"] == "已测量"
    for mode in ("A", "B", "C"):
        metrics = report["modes"][mode]["metrics"]
        assert set(metrics) == set(METRIC_KEYS)
        assert metrics["recall_at_5"] == 1.0
        assert metrics["mrr_at_10"] == 1.0
        assert metrics["avg_latency_ms"] == 100
        assert metrics["p95_latency_ms"] == 100
        assert metrics["success_rate"] == 1.0
        assert metrics["fallback_rate"] == 0.0


def test_unverified_mode_never_reports_metrics(tmp_path):
    _write_dataset(tmp_path)
    status = rerank_benchmark_status(tmp_path)
    report = compare_modes(
        status,
        {
            "A": {"run": {"q1": ["ZB-2"]}, "diagnostics": {"q1": {"latency_ms": 10}}},
            "B": {"run": {"q1": ["ZB-2"]}, "diagnostics": {"q1": {"latency_ms": 20}}},
            "C": {"verified": False, "reason": "未提供独立重排服务，未执行真实推理"},
        },
    )
    assert report["modes"]["A"]["measured"] is True
    assert report["modes"]["C"]["status"] == NOT_VERIFIED
    assert all(value is None for value in report["modes"]["C"]["metrics"].values())
