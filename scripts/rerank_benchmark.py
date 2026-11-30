#!/usr/bin/env python3
"""真实招投标语料上的 A/B/C 三模式检索对比（无数据则 NOT VERIFIED）。

模式下发环境变量（仅用于对比，不写入项目配置）：
* ``BIDCRAFT_RERANK_BENCH_BASE_URL`` / ``..._MODEL``：模式 C 的独立重排服务地址；
  未提供时不执行模型推理，模式 C 明确标记 NOT VERIFIED。不得把生产凭据写入脚本。

数据集清单默认 ``tests/fixtures/retrieval_real/rerank_benchmark.json``，格式见
``docs/development/rerank-inference-hardening.md``。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

from bidcraft.evaluation.rerank_benchmark import (
    DEFAULT_ROOT,
    compare_modes,
    rerank_benchmark_status,
)


def _create_rerank_model(db) -> str:
    from bidcraft.models import ModelConfig

    base = os.environ.get("BIDCRAFT_RERANK_BENCH_BASE_URL", "").strip()
    model = os.environ.get("BIDCRAFT_RERANK_BENCH_MODEL", "").strip()
    if not base or not model:
        return ""
    row = ModelConfig(
        name="benchmark-rerank",
        kind="rerank",
        provider="openai",
        base_url=base,
        model=model,
        enabled=True,
        is_default=True,
    )
    db.add(row)
    db.flush()
    return row.id


def _run(dataset: dict, top_k: int) -> dict[str, dict]:
    from bidcraft.config import settings
    from bidcraft.db import init_db, reset_engine_for_tests, session_scope
    from bidcraft.knowledge import index_local, search
    from bidcraft.models import KnowledgeBase

    runs: dict[str, dict] = {}
    with tempfile.TemporaryDirectory(prefix="bidcraft-rerank-bench-") as temp:
        settings.home = Path(temp) / ".bidcraft"
        settings.home.mkdir(parents=True, exist_ok=True)
        reset_engine_for_tests(f"sqlite+pysqlite:///{settings.home / 'bench.db'}")
        init_db()
        kb_root = Path(temp) / "kb"
        kb_root.mkdir()
        stems: dict[str, str] = {}
        for index, document in enumerate(dataset["documents"]):
            stem = f"doc_{index}"
            stems[stem] = document["id"]
            (kb_root / f"{stem}.txt").write_text(document["text"], encoding="utf-8")

        with session_scope() as db:
            kb = KnowledgeBase(
                name="benchmark-corpus", kind="local", provider="local", location=str(kb_root)
            )
            db.add(kb)
            db.flush()
            index_local(db, kb)
            _create_rerank_model(db)

            modes = (
                ("A", False, False),
                ("B", True, False),
                ("C", True, True),
            )
            for mode, vector, rerank in modes:
                settings.kb_vector_enabled = vector
                settings.kb_rerank_enabled = rerank
                run: dict[str, list[str]] = {}
                diagnostics: dict[str, dict] = {}
                unverified_reason = ""
                if rerank and settings.offline:
                    unverified_reason = "离线模式未执行 Reranker 推理"
                for query in dataset["queries"]:
                    started = time.perf_counter()
                    result = search(
                        db, query["text"], limit=top_k, kb_ids=[kb.id], with_diagnostics=True
                    )
                    elapsed = round((time.perf_counter() - started) * 1000)
                    run[query["id"]] = [
                        stems.get(Path(hit.source).stem, str(hit.source)) for hit in result
                    ]
                    info = result.diagnostics.get("rerank") or {}
                    failed = bool(result.diagnostics.get("failed"))
                    diagnostics[query["id"]] = {
                        "latency_ms": elapsed,
                        "success": (not failed) and (not rerank or bool(info.get("reranker_succeeded"))),
                        "fallback": bool(info.get("reranker_fallback")) or (
                            rerank and not bool(info.get("reranker_attempted"))
                        ),
                    }
                runs[mode] = {
                    "run": run,
                    "diagnostics": diagnostics,
                    "verified": not unverified_reason,
                    "reason": unverified_reason,
                }
    return runs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="A/B/C 检索效果对比（缺真实数据输出 NOT VERIFIED）")
    parser.add_argument("--dataset-root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--top-k", type=int, default=10)
    args = parser.parse_args(argv)

    status = rerank_benchmark_status(args.dataset_root)
    if not status.get("ready"):
        report = compare_modes(status)
    else:
        from bidcraft.evaluation.rerank_benchmark import load_rerank_dataset

        dataset = load_rerank_dataset(args.dataset_root)
        status = rerank_benchmark_status(args.dataset_root)
        report = compare_modes(status, _run(dataset, max(1, args.top_k)))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0  # 非门禁：未测量也要给机器可读结论


if __name__ == "__main__":
    sys.exit(main())
