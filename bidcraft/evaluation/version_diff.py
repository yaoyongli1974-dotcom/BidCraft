"""质量报告多版本差异（v0.35.0 P0-03）。

只读取已落库的不可变报告快照与 finding 行，不修改任何历史数据；差异结果
确定可复现（同样的两份报告永远得到同样的摘要与 ``digest``）。

匹配规则（禁止仅凭标题判断已修复）：

1. 首选稳定指纹（``evidence.fingerprint`` / ``stable_key`` / ``rule_id`` / ``code``）；
2. 其次位置键（类别 + 规范化标题 + 证据位置/章节/要求/评分点锚点）；
3. 两者皆无的 finding 一律进入 ``unmatched``（无法确定对应关系），绝不作为
   「已修复」或「新增」计入；
4. 同一键在本版本出现多次且无法消歧时，同样进入 ``unmatched``。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import clock
from ..models import QualityFinding, QualityReport
from .report import finding_payload

#: 风险等级排序（blocking 最高；critical 与 blocking 同级视为高风险）。
LEVEL_RANK = {"info": 0, "minor": 1, "major": 2, "critical": 3, "blocking": 3}
#: 已处置状态（与 report._DISPOSED_FINDING_STATUSES 同口径）。
DISPOSED_STATUSES = frozenset(
    {"handled", "ignored", "resolved", "closed", "已处理", "已忽略", "已解决", "已关闭"}
)
BUCKETS = (
    "added",
    "fixed",
    "persisting",
    "reopened",
    "escalated",
    "deescalated",
    "unmatched",
)


def _norm(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "")).strip().lower()


def _identity(row: QualityFinding) -> dict[str, str]:
    evidence = row.evidence if isinstance(row.evidence, dict) else {}
    fingerprint = str(
        evidence.get("fingerprint")
        or evidence.get("stable_key")
        or evidence.get("rule_id")
        or evidence.get("code")
        or ""
    ).strip()
    loc_bits = [
        str(evidence.get("location") or "").strip(),
        str(evidence.get("paragraph_index") if evidence.get("paragraph_index") not in (None, "") else ""),
        str(evidence.get("table_index") if evidence.get("table_index") not in (None, "") else ""),
        str(evidence.get("page") if evidence.get("page") not in (None, "") else ""),
        str(evidence.get("clause_no") or "").strip(),
        str(row.node_id or "").strip(),
        str(row.scoring_item_id or "").strip(),
        str(row.requirement_id or "").strip(),
    ]
    location = "|".join(bit for bit in loc_bits if bit)
    title = _norm(row.title)
    category = str(row.category or "")
    loc_key = f"loc:{category}|{title}|{location}" if location else ""
    return {
        "fingerprint": fingerprint,
        "location": location,
        "loc_key": loc_key,
        "title": title,
        "category": category,
    }


def _level_rank(level: Any) -> int:
    return LEVEL_RANK.get(str(level or "").strip().lower(), -1)


def _entry(row: QualityFinding, **extra: Any) -> dict[str, Any]:
    payload = finding_payload(row)
    payload.update(extra)
    return payload


def _is_reopened(previous: QualityFinding, current: QualityFinding) -> bool:
    prev_status = str(previous.status or "").strip().lower()
    cur_status = str(current.status or "").strip().lower()
    return prev_status in DISPOSED_STATUSES and cur_status == "open"


def _report_meta(
    report: QualityReport, findings: list[QualityFinding]
) -> dict[str, Any]:
    return {
        "id": report.id,
        "project_id": report.project_id,
        "report_version": report.report_version,
        "source": getattr(report, "source", None),
        "artifact_id": getattr(report, "artifact_id", None),
        "artifact_sha256": getattr(report, "artifact_sha256", None),
        "previous_report_id": getattr(report, "previous_report_id", None),
        "overall_score": report.overall_score,
        "grade": report.grade,
        "verdict": report.verdict,
        "risk_summary": report.risk_summary or {},
        "created_by": report.created_by,
        "created_at": clock.iso_beijing(report.created_at),
        "finding_count": len(findings),
        "finding_status_counts": _status_counts(findings),
        "finding_level_counts": _level_counts(findings),
    }


def _status_counts(findings: list[QualityFinding]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in findings:
        key = str(row.status or "open")
        counts[key] = counts.get(key, 0) + 1
    return counts


def _level_counts(findings: list[QualityFinding]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in findings:
        key = str(row.level or "major")
        counts[key] = counts.get(key, 0) + 1
    return counts


def _dimension_map(report: QualityReport) -> dict[str, dict[str, Any]]:
    dimensions = report.dimensions or []
    out: dict[str, dict[str, Any]] = {}
    if isinstance(dimensions, dict):
        items = [
            {"key": key, **(value if isinstance(value, dict) else {"score": value})}
            for key, value in dimensions.items()
        ]
    elif isinstance(dimensions, list):
        items = [item for item in dimensions if isinstance(item, dict)]
    else:
        items = []
    for item in items:
        key = str(item.get("key") or item.get("label") or "").strip()
        if not key:
            continue
        out[key] = {
            "label": item.get("label") or key,
            "score": item.get("score"),
            "weight": item.get("weight"),
            "weighted": item.get("weighted"),
        }
    return out


def _dimension_changes(
    previous: QualityReport, current: QualityReport
) -> list[dict[str, Any]]:
    before = _dimension_map(previous)
    after = _dimension_map(current)
    rows: list[dict[str, Any]] = []
    for key in list(dict.fromkeys([*before.keys(), *after.keys()])):
        left = before.get(key) or {}
        right = after.get(key) or {}
        left_score = left.get("score")
        right_score = right.get("score")
        delta: float | None = None
        if isinstance(left_score, (int, float)) and isinstance(right_score, (int, float)):
            delta = round(float(right_score) - float(left_score), 4)
        rows.append(
            {
                "key": key,
                "label": right.get("label") or left.get("label") or key,
                "from_score": left_score,
                "to_score": right_score,
                "delta": delta,
                "from_weight": left.get("weight"),
                "to_weight": right.get("weight"),
            }
        )
    return rows


def _pair(
    previous: QualityFinding,
    current: QualityFinding,
    basis: str,
) -> dict[str, Any]:
    prev_level = str(previous.level or "")
    cur_level = str(current.level or "")
    rank_delta = _level_rank(cur_level) - _level_rank(prev_level)
    return {
        "from_finding": _entry(previous),
        "to_finding": _entry(current),
        "match_basis": basis,
        "level_from": prev_level,
        "level_to": cur_level,
        "level_delta": rank_delta,
        "status_from": previous.status,
        "status_to": current.status,
    }


def report_diff(
    db: Session,
    project_id: str,
    from_report_id: str,
    to_report_id: str,
) -> dict[str, Any]:
    """计算两份报告（同一项目、任意谱系）之间的问题差异；只读。"""

    if from_report_id == to_report_id:
        raise ValueError("不能与自身比较")
    previous = db.get(QualityReport, from_report_id)
    current = db.get(QualityReport, to_report_id)
    if previous is None or previous.project_id != project_id:
        raise LookupError("基准质量报告不存在")
    if current is None or current.project_id != project_id:
        raise LookupError("目标质量报告不存在")
    previous_rows = list(
        db.scalars(
            select(QualityFinding)
            .where(QualityFinding.report_id == previous.id)
            .order_by(QualityFinding.id)
        )
    )
    current_rows = list(
        db.scalars(
            select(QualityFinding)
            .where(QualityFinding.report_id == current.id)
            .order_by(QualityFinding.id)
        )
    )

    prev_ids = {row.id: _identity(row) for row in previous_rows}
    cur_ids = {row.id: _identity(row) for row in current_rows}
    prev_fp: dict[str, list[QualityFinding]] = defaultdict(list)
    cur_fp: dict[str, list[QualityFinding]] = defaultdict(list)
    cur_loc: dict[str, list[QualityFinding]] = defaultdict(list)
    for row in previous_rows:
        fp = prev_ids[row.id]["fingerprint"].lower()
        if fp:
            prev_fp[fp].append(row)
    for row in current_rows:
        ident = cur_ids[row.id]
        fp = ident["fingerprint"].lower()
        if fp:
            cur_fp[fp].append(row)
        if ident["loc_key"]:
            cur_loc[ident["loc_key"]].append(row)

    matched_prev: set[str] = set()
    matched_cur: set[str] = set()
    pairs: list[tuple[QualityFinding, QualityFinding, str]] = []
    unmatched: list[dict[str, Any]] = []

    # Pass 1: 稳定指纹匹配（同指纹多行时用位置键消歧）。
    for fp, left_rows in prev_fp.items():
        right_rows = cur_fp.get(fp, [])
        if not right_rows:
            continue
        if len(left_rows) == 1 and len(right_rows) == 1:
            left, right = left_rows[0], right_rows[0]
            pairs.append((left, right, "fingerprint"))
            matched_prev.add(left.id)
            matched_cur.add(right.id)
            continue
        right_by_loc: dict[str, list[QualityFinding]] = defaultdict(list)
        for row in right_rows:
            right_by_loc[cur_ids[row.id]["loc_key"]].append(row)
        for left in left_rows:
            key = prev_ids[left.id]["loc_key"]
            candidates = right_by_loc.get(key, []) if key else []
            if len(candidates) == 1 and candidates[0].id not in matched_cur:
                right = candidates[0]
                pairs.append((left, right, "fingerprint+location"))
                matched_prev.add(left.id)
                matched_cur.add(right.id)
        # 指纹重复且无法消歧的剩余项进入 unmatched。
        for left in left_rows:
            if left.id not in matched_prev:
                unmatched.append(
                    {
                        "side": "from",
                        "finding": _entry(left),
                        "reason": "同一稳定指纹在本版本出现多次，无法确定对应关系",
                        "match_basis": "",
                    }
                )
                matched_prev.add(left.id)
        for right in right_rows:
            if right.id not in matched_cur:
                unmatched.append(
                    {
                        "side": "to",
                        "finding": _entry(right),
                        "reason": "同一稳定指纹在本版本出现多次，无法确定对应关系",
                        "match_basis": "",
                    }
                )
                matched_cur.add(right.id)

    # Pass 2: 位置键匹配（无指纹或指纹未命中）。
    for left in previous_rows:
        if left.id in matched_prev:
            continue
        ident = prev_ids[left.id]
        loc_key = ident["loc_key"]
        if not loc_key:
            continue
        candidates = [
            row for row in cur_loc.get(loc_key, []) if row.id not in matched_cur
        ]
        if len(candidates) == 1:
            right = candidates[0]
            pairs.append((left, right, "location"))
            matched_prev.add(left.id)
            matched_cur.add(right.id)
        elif len(candidates) > 1:
            unmatched.append(
                {
                    "side": "from",
                    "finding": _entry(left),
                    "reason": "目标版本存在多个同位置同标题问题，无法确定对应关系",
                    "match_basis": "",
                }
            )
            matched_prev.add(left.id)

    # 剩余项：带可靠键的判 fixed/added；无键（仅标题）判 unmatched。
    remaining_cur_titles: dict[str, list[QualityFinding]] = defaultdict(list)
    for row in current_rows:
        if row.id not in matched_cur:
            remaining_cur_titles[cur_ids[row.id]["title"]].append(row)

    added: list[dict[str, Any]] = []
    fixed: list[dict[str, Any]] = []
    persisting: list[dict[str, Any]] = []
    reopened: list[dict[str, Any]] = []
    escalated: list[dict[str, Any]] = []
    deescalated: list[dict[str, Any]] = []
    paired_cur_by_title: set[str] = set()

    for left in previous_rows:
        if left.id in matched_prev:
            continue
        ident = prev_ids[left.id]
        reliable = bool(ident["fingerprint"] or ident["loc_key"])
        if reliable:
            fixed.append(_entry(left, match_basis="absent_in_to"))
            continue
        title_matches = [
            row
            for row in remaining_cur_titles.get(ident["title"], [])
            if row.id not in paired_cur_by_title
        ]
        reason = (
            "仅标题相同，缺少稳定指纹或证据位置，无法判定是否已修复"
            if title_matches
            else "缺少稳定指纹或证据位置，无法确认是否已修复"
        )
        for row in title_matches:
            paired_cur_by_title.add(row.id)
        unmatched.append(
            {
                "side": "from",
                "finding": _entry(left),
                "reason": reason,
                "match_basis": "",
            }
        )
        matched_prev.add(left.id)

    for row in current_rows:
        if row.id in matched_cur:
            continue
        ident = cur_ids[row.id]
        reliable = bool(ident["fingerprint"] or ident["loc_key"])
        if not reliable:
            reason = (
                "仅标题相同，缺少稳定指纹或证据位置，无法判定是否新增"
                if row.id in paired_cur_by_title
                else "缺少稳定指纹或证据位置，无法确认是否新增"
            )
            unmatched.append(
                {
                    "side": "to",
                    "finding": _entry(row),
                    "reason": reason,
                    "match_basis": "",
                }
            )
            continue
        added.append(_entry(row, match_basis="absent_in_from"))

    for left, right, basis in pairs:
        pair = _pair(left, right, basis)
        if _is_reopened(left, right):
            reopened.append(pair)
        elif pair["level_delta"] > 0:
            escalated.append(pair)
        elif pair["level_delta"] < 0:
            deescalated.append(pair)
        else:
            persisting.append(pair)

    def sort_key(item: dict[str, Any]) -> tuple[str, str]:
        finding = item.get("to_finding") or item.get("finding") or item.get("from_finding") or {}
        return (str(finding.get("category") or ""), str(finding.get("id") or ""))

    for bucket in (added, fixed, persisting, reopened, escalated, deescalated, unmatched):
        bucket.sort(key=sort_key)

    unmatched_from = sum(1 for item in unmatched if item.get("side") == "from")
    unmatched_to = sum(1 for item in unmatched if item.get("side") == "to")
    summary = {
        "total_from": len(previous_rows),
        "total_to": len(current_rows),
        "added": len(added),
        "fixed": len(fixed),
        "persisting": len(persisting),
        "reopened": len(reopened),
        "escalated": len(escalated),
        "deescalated": len(deescalated),
        "unmatched": len(unmatched),
        "unmatched_from": unmatched_from,
        "unmatched_to": unmatched_to,
    }
    summary["score_delta"] = round(
        float(current.overall_score or 0.0) - float(previous.overall_score or 0.0), 4
    )
    summary["grade_changed"] = str(previous.grade or "") != str(current.grade or "")
    summary["verdict_changed"] = str(previous.verdict or "") != str(current.verdict or "")
    summary["blocking_from"] = sum(
        1 for row in previous_rows if str(row.level or "").lower() == "blocking"
    )
    summary["blocking_to"] = sum(
        1 for row in current_rows if str(row.level or "").lower() == "blocking"
    )
    summary["high_risk_from"] = sum(
        1 for row in previous_rows if str(row.level or "").lower() in {"blocking", "critical"}
    )
    summary["high_risk_to"] = sum(
        1 for row in current_rows if str(row.level or "").lower() in {"blocking", "critical"}
    )

    payload: dict[str, Any] = {
        "project_id": project_id,
        "from": _report_meta(previous, previous_rows),
        "to": _report_meta(current, current_rows),
        "summary": summary,
        "dimensions": _dimension_changes(previous, current),
        "findings": {
            "added": added,
            "fixed": fixed,
            "persisting": persisting,
            "reopened": reopened,
            "escalated": escalated,
            "deescalated": deescalated,
            "unmatched": unmatched,
        },
        "lineage": {
            "to_previous_report_id": getattr(current, "previous_report_id", None),
            "directly_linked": getattr(current, "previous_report_id", None) == previous.id,
            "artifact_changed": (
                getattr(previous, "artifact_sha256", None)
                != getattr(current, "artifact_sha256", None)
            ),
        },
        "same_source": (
            str(getattr(previous, "source", None) or "project")
            == str(getattr(current, "source", None) or "project")
        ),
    }
    canonical = json.dumps(
        {
            "from": payload["from"]["id"],
            "to": payload["to"]["id"],
            "summary": summary,
            "findings": payload["findings"],
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    payload["digest"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return payload


__all__ = ["BUCKETS", "DISPOSED_STATUSES", "LEVEL_RANK", "report_diff"]
