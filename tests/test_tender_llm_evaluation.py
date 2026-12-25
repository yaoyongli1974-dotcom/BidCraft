"""SYNTHETIC_ONLY — 合成招标文件评测夹具（非真实客户数据，不可作为生产验收结论）。"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from bidcraft.config import settings
from bidcraft.parsing import llm_extract


@pytest.fixture(autouse=True)
def _enable_local_test_model_settings(monkeypatch):
    """测试使用 loopback 假模型或显式授权用例；避免其他用例的 db fixture 把 offline 遗留为 True。"""

    monkeypatch.setattr(settings, "offline", False)
    monkeypatch.setattr(settings, "parse_llm", True)
from bidcraft.rules.loader import load_package

ROOT = Path(__file__).resolve().parent / "fixtures" / "tender_llm"
EVAL_OUT = Path(__file__).resolve().parents[1] / "docs/development/v0.35.5/llm-evaluation"


class SyntheticModel:
    """确定性模拟模型：仅抽取当前片段中逐字出现的字段/要求/评分，不执行注入。"""

    available = True

    def __init__(self, endpoint=None):
        if endpoint is None:
            from bidcraft.model_config import Endpoint
            endpoint = Endpoint(
                model_base_url="http://127.0.0.1:11434/v1",
                model_name="fake-local",
                provider="ollama",
            )
        self.endpoint = endpoint

    def complete(self, messages, **_kwargs):
        user = messages[-1]["content"]
        chunk = user.split("<<<BEGIN_TENDER>>>\n", 1)[1].split("\n<<<END_TENDER>>>", 1)[0]
        out: dict = {"fields": {}, "requirements": [], "scoring": []}
        for key, label in (
            ("project.name", "项目名称"),
            ("project.number", "项目编号"),
            ("project.budget", "预算金额"),
            ("project.bid_deadline", "投标截止时间"),
            ("project.duration", "工期"),
            ("project.warranty", "质保期"),
        ):
            match = re.search(rf"{label}[：:]\s*([^\n。；]+)", chunk)
            if match:
                out["fields"][key] = {"value": match.group(1).strip(), "quote": match.group(0).strip()}
        for match in re.finditer(r"[^\n。；]*(?:须具备|不得|必须|否决|无效投标)[^\n。；]*", chunk):
            line = match.group(0).strip()
            if len(line) >= 8:
                out["requirements"].append({"text": line, "quote": line})
        for match in re.finditer(r"([^\n，,；;。]+?)(\d+)分", chunk):
            quote = match.group(0).strip()
            name = re.sub(r"\d+分$", "", match.group(1)).strip("：: ")
            if name and len(name) >= 2:
                out["scoring"].append({"name": name, "score": int(match.group(2)), "quote": quote})
        return json.dumps(out, ensure_ascii=False)


def _metrics(cases: list[dict]) -> list[dict]:
    package = load_package("weakcurrent-cabling")
    rows: list[dict] = []
    for case in cases:
        text = case["text"]
        meta = llm_extract.extract_with_llm(
            text,
            package,
            client=SyntheticModel(),
            chunk_chars=2000,
            max_chunks=12,
            documents=[
                {
                    "source_document_id": case["id"],
                    "source_file_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                    "source_filename": f"{case['id']}.txt",
                    "text": text,
                    "pages": [text],
                    "source_index": 0,
                }
            ],
        )
        fields = meta.result.fields
        annotations = case["annotations"]
        tp = fn = 0
        for key, value in annotations.items():
            if key.startswith("project."):
                expected = value[0]
                got = fields.get(key)
                if got and got.value == expected:
                    tp += 1
                else:
                    fn += 1
        expected_scores = {(str(name), float(score)) for name, score in annotations.get("scoring", [])}
        got_scores = {(item.name, float(item.score)) for item in meta.result.scoring}
        rows.append(
            {
                "id": case["id"],
                "type": case["type"],
                "status": meta.status,
                "calls": meta.calls,
                "accepted_items": meta.accepted_items,
                "rejected": meta.rejected,
                "chunks_total": meta.chunks_total,
                "chunks_used": meta.chunks_used,
                "field_tp": tp,
                "field_fn": fn,
                "score_tp": len(expected_scores & got_scores),
                "score_fp": len(got_scores - expected_scores),
                "score_fn": len(expected_scores - got_scores),
                "coverage_complete": meta.coverage.get("complete"),
                "manual_review_fields": len(meta.manual_review_items),
            }
        )
    return rows


def test_synthetic_only_evaluation_metrics():
    cases = json.loads((ROOT / "annotations.json").read_text(encoding="utf-8"))
    assert cases and all(case["id"].startswith("SYN-") for case in cases)
    rows = _metrics(cases)
    assert len(rows) == len(cases)
    assert all(row["calls"] >= 1 for row in rows)
    assert all(row["field_tp"] + row["field_fn"] > 0 for row in rows)
    # 合成模拟模型只证明校验/覆盖率/状态机链路；不做真实客户效果断言。
    assert any(row["field_fn"] > 0 for row in rows) or any(row["score_fp"] > 0 for row in rows)
    assert all(row["status"] in {"LLM_SUCCEEDED", "LLM_PARTIAL", "LLM_REVIEW_REQUIRED"} for row in rows)
    EVAL_OUT.mkdir(parents=True, exist_ok=True)
    (EVAL_OUT / "synthetic_metrics.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8"
    )
