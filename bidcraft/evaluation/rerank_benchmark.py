"""三模式检索对比的确定性指标层（A 关键词 / B 向量+关键词 / C 融合+Reranker）。

本模块只做数据集校验和指标聚合，不执行检索、不生成分数。缺真实人工标注
数据集时一律返回 ``NOT VERIFIED``、所有指标为 ``None``（绝不写 0.0）。
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any

from .retrieval_metrics import mrr, ndcg_at_k, recall_at_k

DATASET_SCHEMA = 1
DEFAULT_ROOT = Path("tests/fixtures/retrieval_real")
MANIFEST_NAME = "rerank_benchmark.json"
NOT_VERIFIED = "NOT VERIFIED"
STATUS_MEASURED = "已测量"
CATEGORIES = ("招标公告", "资格要求", "技术规格", "商务条款", "评标办法", "工程量清单")
SYNTHETIC_MARKERS = ("SYNTHETIC", "模拟", "示例数据")
METRIC_KEYS = (
    "recall_at_5",
    "recall_at_10",
    "mrr_at_10",
    "ndcg_at_10",
    "avg_latency_ms",
    "p95_latency_ms",
    "success_rate",
    "fallback_rate",
)


def dataset_path(root: Path | str = DEFAULT_ROOT) -> Path:
    return Path(root) / MANIFEST_NAME


def _sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def _empty_metrics() -> dict[str, None]:
    return {key: None for key in METRIC_KEYS}


def load_rerank_dataset(root: Path | str = DEFAULT_ROOT) -> dict[str, Any]:
    """校验真实人工标注集；合成标记、缺指纹或错分类一律拒绝。"""

    path = dataset_path(root)
    if not path.is_file():
        raise FileNotFoundError(f"真实检索对比数据集不存在：{path}")
    raw = path.read_bytes()
    text = raw.decode("utf-8")
    data = json.loads(text)
    if not isinstance(data, dict) or data.get("schema") != DATASET_SCHEMA:
        raise ValueError(f"数据集 schema 必须为 {DATASET_SCHEMA}")
    if data.get("synthetic") is True:
        raise ValueError("数据集标记为 synthetic，不能作为真实检索对比基准")
    if any(marker in text for marker in SYNTHETIC_MARKERS):
        raise ValueError("数据集含合成/示例标记，不能作为真实样本")
    if str(data.get("source") or "").strip() != "user-provided":
        raise ValueError("数据集 source 必须为 user-provided")
    version = str(data.get("version") or "").strip()
    if not version:
        raise ValueError("数据集必须声明 version（固定版本便于复现）")

    documents = data.get("documents")
    queries = data.get("queries")
    if not isinstance(documents, list) or not documents:
        raise TypeError("documents 必须是非空数组")
    if not isinstance(queries, list) or not queries:
        raise TypeError("queries 必须是非空数组")
    known: set[str] = set()
    normalized_docs: list[dict[str, Any]] = []
    for index, entry in enumerate(documents):
        if not isinstance(entry, dict):
            raise TypeError(f"documents[{index}] 必须是对象")
        doc_id = str(entry.get("id") or "").strip()
        doc_text = str(entry.get("text") or "")
        category = str(entry.get("category") or "").strip()
        if not doc_id or doc_id in known:
            raise ValueError(f"documents[{index}].id 缺失或重复：{doc_id}")
        if not doc_text.strip():
            raise ValueError(f"documents[{index}].text 不能为空")
        if category not in CATEGORIES:
            raise ValueError(f"documents[{index}].category 必须属于六类语料")
        expected = str(entry.get("sha256") or "").lower()
        actual = _sha256_text(doc_text)
        if expected != actual:
            raise ValueError(f"documents[{index}].sha256 不匹配（实际 {actual}）")
        known.add(doc_id)
        normalized_docs.append(
            {"id": doc_id, "text": doc_text, "category": category, "sha256": actual}
        )

    normalized_queries: list[dict[str, Any]] = []
    seen_queries: set[str] = set()
    for index, entry in enumerate(queries):
        if not isinstance(entry, dict):
            raise TypeError(f"queries[{index}] 必须是对象")
        qid = str(entry.get("id") or "").strip()
        qtext = str(entry.get("text") or "").strip()
        category = str(entry.get("category") or "").strip()
        qrels = entry.get("qrels")
        if not qid or qid in seen_queries:
            raise ValueError(f"queries[{index}].id 缺失或重复：{qid}")
        if not qtext:
            raise ValueError(f"queries[{index}].text 不能为空")
        if category not in CATEGORIES:
            raise ValueError(f"queries[{index}].category 必须属于六类语料")
        if not isinstance(qrels, list) or not qrels:
            raise TypeError(f"queries[{index}].qrels 必须是非空文档 ID 数组")
        rel = {str(doc) for doc in qrels}
        if not rel or not rel.issubset(known):
            raise ValueError(f"queries[{index}].qrels 含未知文档 ID")
        if not str(entry.get("annotated_by") or "").strip():
            raise ValueError(f"queries[{index}].annotated_by 必填（人工标注责任人）")
        seen_queries.add(qid)
        normalized_queries.append(
            {"id": qid, "text": qtext, "category": category, "qrels": sorted(rel),
             "annotated_by": str(entry["annotated_by"]).strip()}
        )

    return {
        "schema": DATASET_SCHEMA,
        "label": str(data.get("label") or "real-rerank-benchmark"),
        "version": version,
        "source": "user-provided",
        "dataset_sha256": _sha256_bytes(raw),
        "documents": normalized_docs,
        "queries": normalized_queries,
    }


def rerank_benchmark_status(root: Path | str = DEFAULT_ROOT) -> dict[str, Any]:
    """机器可读就绪状态；无数据集时不抛异常，明确给出未就绪原因。"""

    try:
        dataset = load_rerank_dataset(root)
    except (FileNotFoundError, TypeError, ValueError, OSError, json.JSONDecodeError) as exc:
        return {"ready": False, "queries": 0, "root": str(Path(root)), "reason": str(exc)}
    return {
        "ready": True,
        "root": str(Path(root)),
        "queries": len(dataset["queries"]),
        "documents": len(dataset["documents"]),
        "version": dataset["version"],
        "dataset_sha256": dataset["dataset_sha256"],
        "reason": "",
    }


def _p95(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[math.ceil(0.95 * len(ordered)) - 1], 2)


def summarize_mode(
    dataset: dict[str, Any],
    run: dict[str, list[str]],
    diagnostics: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """逐查询计算后宏平均；延迟/成功率来自真实运行诊断，缺失则记为未测量。"""

    queries = dataset["queries"]
    qrels = {item["id"]: item["qrels"] for item in queries}
    qids = [item["id"] for item in queries]
    metrics = {
        "recall_at_5": _mean([recall_at_k(qrels, run, qid, 5) for qid in qids]),
        "recall_at_10": _mean([recall_at_k(qrels, run, qid, 10) for qid in qids]),
        "mrr_at_10": _mean([mrr(qrels, run, qid, k=10) for qid in qids]),
        "ndcg_at_10": _mean([ndcg_at_k(qrels, run, qid, 10) for qid in qids]),
        "avg_latency_ms": None,
        "p95_latency_ms": None,
        "success_rate": None,
        "fallback_rate": None,
    }
    diagnostics = diagnostics or {}
    latencies = [
        float(row["latency_ms"]) for row in diagnostics.values()
        if isinstance(row, dict) and row.get("latency_ms") is not None
    ]
    if latencies:
        metrics["avg_latency_ms"] = round(sum(latencies) / len(latencies), 2)
        metrics["p95_latency_ms"] = _p95(latencies)
    if diagnostics:
        total = len(diagnostics)
        metrics["success_rate"] = round(
            sum(1 for row in diagnostics.values() if row.get("success") is True) / total, 4
        )
        metrics["fallback_rate"] = round(
            sum(1 for row in diagnostics.values() if row.get("fallback") is True) / total, 4
        )
    return {"measured": True, "queries": len(qids), "metrics": metrics}


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 4) if values else None


def compare_modes(
    status: dict[str, Any],
    runs: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """返回 A/B/C 三模式对比；任一模式缺真实证据时该模式指标为 None。"""

    modes = {key: dict(value or {}) for key, value in (runs or {}).items()}
    report: dict[str, Any] = {
        "status": STATUS_MEASURED if status.get("ready") else NOT_VERIFIED,
        "measured": bool(status.get("ready")),
        "dataset": status,
        "modes": {},
        "notes": [
            "A=纯关键词；B=向量+关键词；C=B+Reranker 精排",
            "Recall@5/10、MRR@10、NDCG@10 按查询宏平均；延迟为均值/P95",
            "成功/回退率来自真实 diagnostics，不用模拟值替代",
        ],
    }
    if not status.get("ready"):
        for mode in ("A", "B", "C"):
            report["modes"][mode] = {
                "status": NOT_VERIFIED,
                "measured": False,
                "metrics": _empty_metrics(),
                "reason": status.get("reason") or "缺少人工标注的真实语料",
            }
        return report
    try:
        dataset = load_rerank_dataset(status.get("root") or DEFAULT_ROOT)
    except (FileNotFoundError, TypeError, ValueError, OSError, json.JSONDecodeError) as exc:
        report["status"] = NOT_VERIFIED
        report["measured"] = False
        for mode in ("A", "B", "C"):
            report["modes"][mode] = {
                "status": NOT_VERIFIED, "measured": False,
                "metrics": _empty_metrics(), "reason": str(exc),
            }
        return report
    for mode in ("A", "B", "C"):
        payload = modes.get(mode) or {}
        if not payload.get("verified", True):
            report["modes"][mode] = {
                "status": NOT_VERIFIED,
                "measured": False,
                "metrics": _empty_metrics(),
                "reason": str(payload.get("reason") or "该模式缺少真实执行证据"),
            }
            continue
        result = summarize_mode(dataset, payload.get("run") or {}, payload.get("diagnostics"))
        result["status"] = STATUS_MEASURED
        report["modes"][mode] = result
    return report


__all__ = [
    "CATEGORIES",
    "DATASET_SCHEMA",
    "DEFAULT_ROOT",
    "MANIFEST_NAME",
    "METRIC_KEYS",
    "NOT_VERIFIED",
    "compare_modes",
    "dataset_path",
    "load_rerank_dataset",
    "rerank_benchmark_status",
    "summarize_mode",
]
