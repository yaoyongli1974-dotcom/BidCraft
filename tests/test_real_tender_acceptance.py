"""v0.35.3 RC2 P1：真实招标语料验收入口（BLOCKED / INCOMPLETE / PASS / FAIL）。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "v0353_real_tender_acceptance.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("v0353_real_tender_acceptance", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def test_no_dataset_is_blocked(tmp_path):
    module = _load_module()
    result = module.evaluate(
        tender_root=tmp_path / "tender",
        retrieval_root=tmp_path / "retrieval",
        expert_root=tmp_path / "expert",
    )
    assert result["status"] == "BLOCKED"
    assert module.main.__name__ == "main"
    # 未测量时不得出现 0.0 之类的伪指标
    assert result["sections"]["tender"]["metrics"] is None
    assert result["sections"]["retrieval"]["metrics"] is None
    assert result["sections"]["expert"]["metrics"] is None


def test_partial_dataset_is_incomplete(tmp_path):
    module = _load_module()
    tender_root = tmp_path / "tender"
    tender_root.mkdir()
    # 空 files 清单 → dataset_status ready=False（INCOMPLETE）
    (tender_root / "dataset.json").write_text(
        json.dumps({"schema": 1, "label": "real", "files": []}), encoding="utf-8"
    )
    result = module.evaluate(
        tender_root=tender_root,
        retrieval_root=tmp_path / "retrieval",
        expert_root=tmp_path / "expert",
    )
    assert result["status"] == "INCOMPLETE"
    assert result["sections"]["tender"]["status"] == "INCOMPLETE"


def _retrieval_manifest(tmp_path: Path, run_docs: list[str]) -> Path:
    root = tmp_path / "retrieval"
    root.mkdir(exist_ok=True)
    manifest = {
        "schema": 1,
        "label": "real-retrieval",
        "qrels": {"q1": ["d1"]},
        "run": {"q1": run_docs},
        "passages": [],
        "diagnostics": {},
    }
    (root / "dataset.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return root


def test_pass_and_fail_status_driven_by_thresholds(tmp_path):
    module = _load_module()
    # 让检索指标全部达标：q1 相关 d1 排在首位
    retrieval = _retrieval_manifest(tmp_path, ["d1", "d2", "d3", "d4", "d5"])
    thresholds = {
        "ir": {"recall_at_5": 1.0, "recall_at_10": 1.0, "precision_at_5": 0.2, "mrr": 1.0, "ndcg_at_10": 1.0},
        "tender_quality": {"clause_recall": 0.8},  # 其余未测量 key 不参与（不会伪 FAIL）
        "critical_clause_miss_rate_max": 0.05,
        "false_satisfied_rate_max": 0.02,
    }
    # 专家评分有效 → 其余数据段：用最小有效 tender dataset 需要真实文件；为保持测试不伪造
    # 「真实」数据集，这里只把 tender/expert 设为有效且可判定的形式并不存在 → 状态应 INCOMPLETE。
    # 因此验证 IR 判定本身：ir graded 通过；整体因其它段 BLOCKED 为 INCOMPLETE（不得虚假 PASS）。
    result = module.evaluate(
        tender_root=tmp_path / "no-tender",
        retrieval_root=retrieval,
        expert_root=tmp_path / "no-expert",
        thresholds=thresholds,
    )
    assert result["sections"]["retrieval"]["status"] == "MEASURED"
    assert result["graded"]["ir"]["evaluated"] is True
    assert result["graded"]["ir"]["failed"] == []
    assert result["status"] == "INCOMPLETE"
    # 不达标 → graded failed 记录（阈值调高）
    bad = module.evaluate(
        tender_root=tmp_path / "no-tender",
        retrieval_root=retrieval,
        expert_root=tmp_path / "no-expert",
        thresholds={"ir": {"mrr": 1.01}, "tender_quality": {}},
    )
    assert bad["graded"]["ir"]["failed"] == ["mrr"]


def test_expert_manifest_validation(tmp_path):
    module = _load_module()
    expert = tmp_path / "expert"
    expert.mkdir()
    (expert / "dataset.json").write_text(
        json.dumps({"schema": 1, "items": [{"id": "a", "score": 4}, {"id": "b", "score": 5}]}),
        encoding="utf-8",
    )
    section = module._expert_section(expert, model_gate=4.0)
    assert section["status"] == "MEASURED"
    assert section["metrics"]["mean_score"] == 4.5
    assert section["passed"] is True
    # 合成标记 → INCOMPLETE
    (expert / "dataset.json").write_text(
        json.dumps({"schema": 1, "synthetic": True, "items": [{"id": "a", "score": 4}]}),
        encoding="utf-8",
    )
    assert module._expert_section(expert)["status"] == "INCOMPLETE"
