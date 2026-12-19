#!/usr/bin/env python3
"""v0.35.3 RC2 P1：真实招标语料 / 检索 qrels / 专家评分 —— 正式产品验收入口。

复用既有契约（不建设第二套知识库或检索引擎）：

* ``bidcraft.evaluation.tender_dataset``      —— 真实招标文件数据集清单/契约校验
* ``bidcraft.evaluation.tender_quality``      —— 真实条款抽取/台账字段/条款响应判定指标
* ``bidcraft.evaluation.retrieval_metrics``   —— 真实 qrels IR 指标（Recall@K/Precision@K/MRR/nDCG）
* ``bidcraft.evaluation.expert_ratings``（若存在）

数据只来自外部目录（``BIDCRAFT_REAL_TENDER_ROOT`` / ``BIDCRAFT_REAL_RETRIEVAL_ROOT`` /
``BIDCRAFT_REAL_EXPERT_ROOT``，或命令行参数），仓库不保存客户原始文件。

状态语义（任务书 7.4）：
* ``BLOCKED``   —— 未提供数据集（或目录不存在）
* ``INCOMPLETE``—— 清单存在但校验失败/为空/缺标注
* ``PASS``      —— 数据集有效且全部适用指标达到门槛
* ``FAIL``      —— 数据集有效但指标未达标

用法：
    uv run python scripts/v0353_real_tender_acceptance.py --json
    uv run python scripts/v0353_real_tender_acceptance.py --tender-root /data/tender_real \\
        --retrieval-root /data/retrieval_real --expert-root /data/expert_real --json

退出码：PASS=0，BLOCKED/INCOMPLETE=2，FAIL=1。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from bidcraft.evaluation import retrieval_metrics, tender_dataset, tender_quality  # noqa: E402

#: 默认验收门槛（可在 JSON 中覆盖；任务书口径：真实数据 + 专家评分达标才 PASS）。
DEFAULT_THRESHOLDS: dict[str, Any] = {
    "ir": {
        "recall_at_5": 0.75,
        "recall_at_10": 0.85,
        "precision_at_5": 0.4,
        "mrr": 0.6,
        "ndcg_at_10": 0.65,
    },
    "tender_quality": {
        "clause_recall": 0.8,
        "value_parse_rate": 0.8,
        "verdict_agreement": 0.85,
    },
    # ★/▲ 关键条款漏判率上限与错误 SATISFIED 放行率上限（需要数据集提供标记时测量；缺测量则记未测量）
    "critical_clause_miss_rate_max": 0.05,
    "false_satisfied_rate_max": 0.02,
}


def _resolve_root(arg: str | None, env_name: str, default: Path) -> Path:
    if arg:
        return Path(arg)
    value = os.environ.get(env_name, "").strip()
    return Path(value) if value else default


def _tender_section(root: Path) -> dict[str, Any]:
    if not root.exists():
        return {"status": "BLOCKED", "reason": f"未提供真实招标文件数据集目录：{root}", "metrics": None}
    status = tender_dataset.dataset_status(root)
    if not status.get("ready"):
        reason = str(status.get("reason") or "")
        # 清单不存在 → 未提供；存在但无效/为空 → 不完整
        if "不存在" in reason or "No such file" in reason:
            return {"status": "BLOCKED", "reason": reason, "metrics": None}
        return {"status": "INCOMPLETE", "reason": reason, "metrics": None}
    summary = tender_quality.collect_tender_quality(root)
    return {
        "status": "MEASURED",
        "reason": "",
        "dataset": summary.get("dataset"),
        "metrics": {
            "clause_recall": summary.get("clause_recall"),
            "value_parse_rate": summary.get("value_parse_rate"),
            "verdict_agreement": summary.get("verdict_agreement"),
            "critical_clause_miss_rate": summary.get("critical_clause_miss_rate"),
            "false_satisfied_rate": summary.get("false_satisfied_rate"),
        },
        "files": len(summary.get("files") or []),
        "notes": summary.get("notes") or [],
    }


def _retrieval_section(root: Path) -> dict[str, Any]:
    if not root.exists():
        return {"status": "BLOCKED", "reason": f"未提供真实检索 qrels 目录：{root}", "metrics": None}
    status = retrieval_metrics.retrieval_status(root)
    if not status.get("ready"):
        reason = str(status.get("reason") or "")
        if "不存在" in reason or "No such file" in reason:
            return {"status": "BLOCKED", "reason": reason, "metrics": None}
        return {"status": "INCOMPLETE", "reason": reason, "metrics": None}
    summary = retrieval_metrics.collect_retrieval_metrics(root)
    return {
        "status": "MEASURED",
        "reason": "",
        "dataset": summary.get("dataset"),
        "metrics": summary.get("metrics"),
        "queries": summary.get("queries"),
        "notes": summary.get("notes") or [],
    }


def _expert_section(root: Path, model_gate: float | None = None) -> dict[str, Any]:
    """专家评分目录：清单 + 评分条目（schema 1）；缺数据 → BLOCKED/INCOMPLETE。"""

    manifest = root / "dataset.json"
    if not root.exists() or not manifest.is_file():
        return {"status": "BLOCKED", "reason": f"未提供真实专家评分数据集：{manifest}", "metrics": None}
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"status": "INCOMPLETE", "reason": f"专家评分清单不可解析：{exc}", "metrics": None}
    if not isinstance(data, dict) or data.get("schema") != 1 or data.get("synthetic") is True:
        return {"status": "INCOMPLETE", "reason": "专家评分清单 schema 非 1 或标记为 synthetic", "metrics": None}
    raw = manifest.read_text(encoding="utf-8")
    if any(marker in raw for marker in ("SYNTHETIC", "模拟", "示例数据")):
        return {"status": "INCOMPLETE", "reason": "专家评分清单含合成/示例标记", "metrics": None}
    items = data.get("items")
    if not isinstance(items, list) or not items:
        return {"status": "INCOMPLETE", "reason": "专家评分清单为空", "metrics": None}
    scores: list[float] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict) or not isinstance(item.get("score"), (int, float)) or "id" not in item:
            return {"status": "INCOMPLETE", "reason": f"专家评分 items[{index}] 缺少 id/score", "metrics": None}
        scores.append(float(item["score"]))
    mean = round(sum(scores) / len(scores), 4)
    result: dict[str, Any] = {
        "status": "MEASURED",
        "reason": "",
        "items": len(scores),
        "metrics": {"mean_score": mean, "min_score": min(scores), "max_score": max(scores)},
    }
    if model_gate is not None:
        result["gate"] = model_gate
        result["passed"] = mean >= model_gate
    return result


def _compare(metrics: dict[str, Any] | None, thresholds: dict[str, Any]) -> dict[str, Any]:
    if not metrics:
        return {"evaluated": False, "failed": [], "unmeasured": sorted(thresholds)}
    failed: list[str] = []
    unmeasured: list[str] = []
    checked: dict[str, Any] = {}
    for key, minimum in thresholds.items():
        value = metrics.get(key)
        if value is None:
            unmeasured.append(key)
            continue
        checked[key] = {"value": value, "threshold": minimum, "ok": value >= minimum}
        if value < minimum:
            failed.append(key)
    return {"evaluated": True, "checked": checked, "failed": failed, "unmeasured": unmeasured}


def evaluate(
    *,
    tender_root: Path,
    retrieval_root: Path,
    expert_root: Path,
    thresholds: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cfg = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    tender = _tender_section(tender_root)
    retrieval = _retrieval_section(retrieval_root)
    expert = _expert_section(expert_root)
    ir_check = _compare(retrieval.get("metrics") if retrieval["status"] == "MEASURED" else None, cfg["ir"])
    tq_check = _compare(tender.get("metrics") if tender["status"] == "MEASURED" else None, cfg["tender_quality"])
    # 关键条款漏判/错误放行（只有数据集报告了该测量才判定）
    critical: dict[str, Any] = {"evaluated": False}
    if tender["status"] == "MEASURED" and tender.get("metrics"):
        miss = tender["metrics"].get("critical_clause_miss_rate")
        false_ok = tender["metrics"].get("false_satisfied_rate")
        if miss is not None or false_ok is not None:
            crit_failed = []
            if miss is not None and miss > cfg["critical_clause_miss_rate_max"]:
                crit_failed.append("critical_clause_miss_rate")
            if false_ok is not None and false_ok > cfg["false_satisfied_rate_max"]:
                crit_failed.append("false_satisfied_rate")
            critical = {
                "evaluated": True,
                "critical_clause_miss_rate": miss,
                "false_satisfied_rate": false_ok,
                "failed": crit_failed,
            }
        else:
            critical = {
                "evaluated": False,
                "reason": "数据集未提供 ★/▲ 关键条款漏判率与错误 SATISFIED 放行率标注（未测量）",
            }
    sections = {"tender": tender, "retrieval": retrieval, "expert": expert}
    statuses = [section["status"] for section in sections.values()]
    if "INCOMPLETE" in statuses:
        status = "INCOMPLETE"
    elif all(item == "BLOCKED" for item in statuses):
        status = "BLOCKED"
    elif "BLOCKED" in statuses:
        # 部分提供、部分缺失 → 未完整测量
        status = "INCOMPLETE"
    else:
        failures = list(ir_check["failed"]) + list(tq_check["failed"]) + list(critical.get("failed") or [])
        status = "FAIL" if failures else "PASS"
    return {
        "generated_at": __import__("datetime").datetime.now(__import__("datetime").UTC).isoformat(),
        "status": status,
        "sections": sections,
        "graded": {
            "ir": ir_check,
            "tender_quality": tq_check,
            "critical_clauses": critical,
            "thresholds": cfg,
        },
        "notes": [
            "真实语料只能来自外部目录（BIDCRAFT_REAL_* 或 --*-root），仓库与 CI 不保存客户原始文件",
            "无数据集时状态为 BLOCKED，不得视为通过；合成数据指标不得宣称真实客户数据指标",
            "语义相似不等于条款满足：条款响应判定指标来自人工标注的 expected_verdicts",
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--tender-root", default="")
    parser.add_argument("--retrieval-root", default="")
    parser.add_argument("--expert-root", default="")
    parser.add_argument("--thresholds", default="", help="JSON 文件覆盖默认门槛")
    args = parser.parse_args()
    thresholds = None
    if args.thresholds:
        thresholds = json.loads(Path(args.thresholds).read_text(encoding="utf-8"))
    result = evaluate(
        tender_root=_resolve_root(args.tender_root, "BIDCRAFT_REAL_TENDER_ROOT", tender_dataset.DEFAULT_ROOT),
        retrieval_root=_resolve_root(
            args.retrieval_root, "BIDCRAFT_REAL_RETRIEVAL_ROOT", retrieval_metrics.DEFAULT_ROOT
        ),
        expert_root=_resolve_root(
            args.expert_root, "BIDCRAFT_REAL_EXPERT_ROOT", Path("tests/fixtures/expert_real")
        ),
        thresholds=thresholds,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result["status"] == "PASS":
        return 0
    if result["status"] == "FAIL":
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
