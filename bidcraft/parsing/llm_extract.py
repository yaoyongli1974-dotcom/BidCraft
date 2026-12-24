"""招标文件大模型解析：在规则抽取之上，用对话模型补齐/修正事实与清单。

规则抽取（``extract``）只做确定性正则/表格匹配，遇到没有冒号标签、跨行、
表格合并单元格或非常见写法时容易漏掉原文已明确写出的内容。本模块把规则
抽取结果交给已配置的对话模型做结构化抽取，输出仍以原文片段为依据：

* 模型给出的字段值必须能在原文（去掉空白/标点后）找到，否则丢弃并记 warning，
  不把模型臆造的值写进事实台账；
* 模型调用失败、未配置模型或开关关闭时，绝不阻断解析，自动回退规则结果；
* 解析结果与规则结果合并：模型有依据的字段优先，规则便于表格/清单兜底。
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from ..config import settings
from ..generation.agent import ModelClient
from ..rules.loader import Package
from ..schemas import (
    MaterialItem,
    ParameterItem,
    RequirementItem,
    RiskItem,
    ScoringItemModel,
)
from .clean import is_material_noise, normalize_material_key, strip_noise
from .extract import (
    ExtractedField,
    ExtractionResult,
    _detect_parameter_unit,
    _normalize_scoring_models,
    _num,
    _page_for_quote,
    _prepare_pages,
    _score_category,
    _score_name,
    _type_ok,
    augmented_labels,
    clean_value,
)

#: 提示词版本：抽取格式变化时必须 bump，便于追溯 prompt ↔ 解析结果。
PROMPT_VERSION = "tender_parse_llm_v1"

_DEFAULT_CHUNK_CHARS = 12_000
_DEFAULT_MAX_CHUNKS = 12
_DEFAULT_MAX_TOKENS = 4_000

_SYSTEM_PROMPT = """你是招标文件信息抽取助手。只依据用户给出的招标文件片段抽取信息，
禁止猜测、推断或编造原文没有明确写出的内容。输出严格 JSON 对象，不要 Markdown 代码块，
不要解释文字。

输出结构：
{
  "fields": {
    "<字段key>": {"value": "原文明确给出的值", "quote": "原文逐字摘录的依据片段"}
  },
  "requirements": [
    {"kind": "qualification|substantive", "text": "要求原文", "mandatory": true,
     "marker": "★/▲/空", "clause_no": "条款编号/空", "quote": "原文依据"}
  ],
  "risks": [
    {"level": "blocking|major|minor", "text": "风险原文", "quote": "原文依据"}
  ],
  "scoring": [
    {"name": "评分项名称", "score": 40, "criteria": "评分标准", "category": "价格|商务|技术|空"}
  ],
  "parameters": [
    {"name": "参数名称", "value": "参数要求值", "unit": "单位/空",
     "requirement": "要求原文", "mandatory": true}
  ],
  "materials": [
    {"name": "材料/设备名称", "spec": "规格型号", "unit": "单位", "qty": 480}
  ]
}

规则：
1. 只输出当前片段中明确出现的信息；找不到的字段不要输出，数组没有内容时输出 []。
2. 金额保留单位（元/万元），期限保留数字与单位（天/年），日期保留年月日/时间。
3. quote 必须是原文中连续出现的片段，不得改写、概括或补字。
4. 字段值尽量简洁准确，保留原文关键信息即可。
"""


@dataclass
class LlmExtraction:
    """一次大模型解析的产物与调用统计。"""

    result: ExtractionResult = field(default_factory=ExtractionResult)
    calls: int = 0
    chunks_total: int = 0
    chunks_used: int = 0
    rejected: int = 0
    warnings: list[str] = field(default_factory=list)
    used: bool = False


def _match_key(value: str) -> str:
    """用于原文依据校验的折叠键：NFKC + 小写 + 只保留字母数字与汉字。"""

    text = unicodedata.normalize("NFKC", str(value or "")).lower()
    return "".join(ch for ch in text if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")


def _grounded(compact_text: str, value: str, quote: str = "") -> bool:
    """值或引文能在原文折叠文本中找到才认为有依据。"""

    for candidate in (quote, value):
        key = _match_key(candidate)
        if key and key in compact_text:
            return True
    return False


def _parse_json_object(raw: str) -> dict[str, Any]:
    """宽松解析模型 JSON（容忍 ```json 围栏与前后解释文字）。"""

    if not raw:
        return {}
    text = str(raw).strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    candidates = [text]
    if 0 <= start < end:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except (TypeError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    return {}


def _field_prompt(package: Package) -> str:
    lines = ["字段定义（key | 名称/别名 | 类型 | 是否必填）："]
    for spec in package.fields:
        labels = "、".join(augmented_labels(spec))
        requirement = "必填" if spec.required else "选填"
        extra = f" | 最长{spec.max_len}字" if spec.max_len else ""
        lines.append(f"- {spec.key} | {labels} | {spec.type} | {requirement}{extra}")
    return "\n".join(lines)


def _chunk_text(text: str, chunk_chars: int, overlap: int = 300) -> list[str]:
    """按字符切分长文档，优先在换行处断开并保留少量重叠上下文。"""

    if not text:
        return []
    size = max(1, int(chunk_chars))
    chunks: list[str] = []
    start = 0
    length = len(text)
    while start < length:
        end = min(length, start + size)
        if end < length:
            newline = text.rfind("\n", start + size // 2, end)
            if newline > start:
                end = newline + 1
        chunks.append(text[start:end])
        if end >= length:
            break
        next_start = max(start + 1, end - overlap)
        start = next_start
    return chunks


def _select_chunks(
    chunks: list[str], package: Package, max_chunks: int
) -> tuple[list[tuple[int, str]], int]:
    """优先覆盖包含字段标签/别名的片段；返回 ([(原序号, 片段)], 总片段数)。"""

    if max_chunks <= 0 or len(chunks) <= max_chunks:
        return list(enumerate(chunks)), len(chunks)
    labels: list[str] = []
    for spec in package.fields:
        labels.extend(augmented_labels(spec))
    labels = sorted(set(labels), key=len, reverse=True)
    pattern = re.compile("|".join(re.escape(label) for label in labels)) if labels else None
    scored = []
    for index, chunk in enumerate(chunks):
        score = len(pattern.findall(chunk)) if pattern is not None else 0
        scored.append((score, index, chunk))
    matched = [item for item in scored if item[0] > 0]
    if not matched:
        matched = scored
    # 分数高的优先，分数相同保留靠前的片段；最后恢复原文顺序。
    chosen = sorted(matched, key=lambda item: (-item[0], item[1]))[:max_chunks]
    chosen.sort(key=lambda item: item[1])
    return [(index, chunk) for _score, index, chunk in chosen], len(chunks)


def _field_entries(payload: dict[str, Any]) -> dict[str, Any]:
    for name in ("fields", "facts", "data"):
        value = payload.get(name)
        if isinstance(value, dict):
            return value
        if isinstance(value, list):
            entries: dict[str, Any] = {}
            for item in value:
                if not isinstance(item, dict):
                    continue
                key = (
                    item.get("key")
                    or item.get("name")
                    or item.get("field")
                    or item.get("label")
                )
                if key:
                    entries[str(key)] = item
            if entries:
                return entries
    return payload


def _entry_value_and_quote(entry: Any) -> tuple[str, str, float | None]:
    if isinstance(entry, str):
        return entry, "", None
    if not isinstance(entry, dict):
        return "", "", None
    value = entry.get("value")
    if value is None:
        value = entry.get("val")
    if value is None:
        value = entry.get("text")
    quote = (
        entry.get("quote")
        or entry.get("source_quote")
        or entry.get("evidence")
        or entry.get("source")
        or ""
    )
    confidence = entry.get("confidence")
    try:
        conf = max(0.55, min(0.99, float(confidence))) if confidence is not None else None
    except (TypeError, ValueError):
        conf = None
    return str(value or ""), str(quote or ""), conf


def _parse_fields(
    payload: dict[str, Any],
    package: Package,
    compact_text: str,
    compacted_pages: list[str],
) -> tuple[dict[str, ExtractedField], int]:
    specs = package.field_map()
    label_map: dict[str, Any] = {_match_key(spec.key): spec for spec in package.fields}
    for spec in package.fields:
        for label in augmented_labels(spec):
            label_map[_match_key(label)] = spec
    entries = _field_entries(payload)
    out: dict[str, ExtractedField] = {}
    rejected = 0
    for key, entry in entries.items():
        spec = specs.get(str(key)) or label_map.get(_match_key(str(key)))
        if spec is None:
            continue
        raw_value, quote, conf = _entry_value_and_quote(entry)
        value = clean_value(raw_value, spec)
        if not value:
            continue
        value = value[: spec.max_len or 2000]
        if not _type_ok(spec, value):
            rejected += 1
            continue
        quote = quote.strip()[:300]
        if not _grounded(compact_text, value, quote):
            rejected += 1
            continue
        page = _page_for_quote(compacted_pages, quote) or _page_for_quote(
            compacted_pages, value
        )
        candidate = ExtractedField(
            key=spec.key,
            value=value,
            quote=quote or value[:300],
            confidence=conf if conf is not None else 0.92,
            page=page,
        )
        existing = out.get(spec.key)
        if existing is None or candidate.confidence > existing.confidence:
            out[spec.key] = candidate
    return out, rejected


def _list_items(payload: dict[str, Any], *names: str) -> list[dict[str, Any]]:
    for name in names:
        value = payload.get(name)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def _text(item: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = item.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _list_grounded(compact_text: str, quote: str, text: str) -> bool:
    return _grounded(compact_text, text, quote)


def _parse_requirements(
    payload: dict[str, Any], compact_text: str, compacted_pages: list[str]
) -> tuple[list[RequirementItem], int]:
    out: list[RequirementItem] = []
    rejected = 0
    for item in _list_items(payload, "requirements"):
        text = _text(item, "text", "requirement", "content", "quote")
        quote = _text(item, "quote", "source_quote", "evidence")
        if not text or len(text) < 6:
            continue
        if not _list_grounded(compact_text, quote, text):
            rejected += 1
            continue
        kind = _text(item, "kind")
        if kind not in {"qualification", "substantive"}:
            kind = "qualification" if re.search(r"资格|资质", text) else "substantive"
        marker = _text(item, "marker")
        if not marker:
            marker = "★" if "★" in text else "▲" if "▲" in text else ""
        mandatory = item.get("mandatory")
        if mandatory is None:
            mandatory = bool(re.search(r"必须|不得|★|▲|废标|否决|无效", text))
        out.append(
            RequirementItem(
                kind=kind,
                text=text[:500],
                mandatory=bool(mandatory),
                source_quote=(quote or text)[:300],
                marker=marker[:4],
                page=_page_for_quote(compacted_pages, quote or text),
                clause_no=_text(item, "clause_no")[:40],
            )
        )
        if len(out) >= 120:
            break
    return out, rejected


def _parse_risks(payload: dict[str, Any], compact_text: str) -> tuple[list[RiskItem], int]:
    out: list[RiskItem] = []
    rejected = 0
    for item in _list_items(payload, "risks"):
        text = _text(item, "text", "content", "quote")
        quote = _text(item, "quote", "source_quote", "evidence")
        if not text or len(text) < 4:
            continue
        if not _list_grounded(compact_text, quote, text):
            rejected += 1
            continue
        level = _text(item, "level")
        if level not in {"blocking", "major", "minor"}:
            level = (
                "blocking"
                if re.search(r"废标|否决|无效", text)
                else "major"
            )
        out.append(RiskItem(level=level, text=text[:400], source_quote=(quote or text)[:200]))
        if len(out) >= 60:
            break
    return out, rejected


def _parse_scoring(
    payload: dict[str, Any], compact_text: str
) -> tuple[list[ScoringItemModel], int]:
    out: list[ScoringItemModel] = []
    rejected = 0
    for item in _list_items(payload, "scoring", "scoring_items"):
        name = _score_name(_text(item, "name", "factor", "item"))
        score = _num(str(item.get("score") if item.get("score") is not None else ""))
        quote = _text(item, "quote", "source_quote", "evidence")
        if not name or score is None or not (0 <= score <= 100):
            continue
        if quote:
            if not _grounded(compact_text, quote, ""):
                rejected += 1
                continue
        elif not _grounded(compact_text, name, ""):
            rejected += 1
            continue
        criteria = _text(item, "criteria", "standard", "requirement")[:500]
        category = _text(item, "category")
        if category not in {"价格", "商务", "技术", ""}:
            category = _score_category(name)
        out.append(
            ScoringItemModel(
                name=name[:120],
                score=score,
                criteria=criteria,
                category=category or _score_category(name),
                section_hint="",
                source_quote=(quote or name)[:300],
            )
        )
        if len(out) >= 80:
            break
    return out, rejected


def _parse_parameters(
    payload: dict[str, Any], compact_text: str
) -> tuple[list[ParameterItem], int]:
    out: list[ParameterItem] = []
    rejected = 0
    for item in _list_items(payload, "parameters"):
        name = _text(item, "name", "parameter", "item")
        value = _text(item, "value", "requirement_value")
        quote = _text(item, "quote", "source_quote", "evidence")
        if not name and not value:
            continue
        if not _list_grounded(compact_text, quote, f"{name}{value}"):
            rejected += 1
            continue
        unit = _text(item, "unit") or _detect_parameter_unit(value)
        requirement = _text(item, "requirement", "requirement_text") or quote or name
        out.append(
            ParameterItem(
                name=(name or "技术参数")[:200],
                value=value[:300],
                unit=unit[:20],
                requirement=requirement[:500],
                source_quote=(quote or f"{name} {value}")[:300],
            )
        )
        if len(out) >= 300:
            break
    return out, rejected


def _parse_materials(
    payload: dict[str, Any], compact_text: str
) -> tuple[list[MaterialItem], int]:
    out: list[MaterialItem] = []
    rejected = 0
    for item in _list_items(payload, "materials", "boq"):
        name = _text(item, "name", "item")
        spec = _text(item, "spec", "specification", "model")
        quote = _text(item, "quote", "source_quote", "evidence")
        if not name or is_material_noise(name, spec):
            continue
        if not _list_grounded(compact_text, quote, name):
            rejected += 1
            continue
        qty = _num(str(item.get("qty") if item.get("qty") is not None else item.get("quantity") or ""))
        out.append(
            MaterialItem(
                name=name[:200],
                spec=spec[:200],
                unit=_text(item, "unit")[:20],
                qty=qty,
                source_quote=(quote or name)[:300],
            )
        )
        if len(out) >= 400:
            break
    return out, rejected


def _merge_chunk(
    target: ExtractionResult,
    chunk_payload: dict[str, Any],
    package: Package,
    compact_text: str,
    compacted_pages: list[str],
) -> int:
    """把单个片段的模型输出并入总结果，返回被丢弃的未溯源条数。"""

    rejected = 0
    fields, bad = _parse_fields(chunk_payload, package, compact_text, compacted_pages)
    rejected += bad
    for key, candidate in fields.items():
        existing = target.fields.get(key)
        if existing is None or candidate.confidence > existing.confidence:
            target.fields[key] = candidate

    parsers = (
        ("requirements", _parse_requirements, "reqs"),
        ("risks", _parse_risks, "risks"),
        ("scoring", _parse_scoring, "scoring"),
        ("parameters", _parse_parameters, "parameters"),
        ("materials", _parse_materials, "materials"),
    )
    for name, parser, bucket in parsers:
        if name == "requirements":
            items, bad = parser(chunk_payload, compact_text, compacted_pages)
        else:
            items, bad = parser(chunk_payload, compact_text)
        rejected += bad
        if bucket == "reqs":
            target.requirements.extend(items)
        elif bucket == "risks":
            target.risks.extend(items)
        elif bucket == "scoring":
            target.scoring.extend(items)
        elif bucket == "parameters":
            target.parameters.extend(items)
        elif bucket == "materials":
            target.materials.extend(items)
    return rejected


def extract_with_llm(
    raw_text: str,
    package: Package,
    *,
    pages: list[str] | None = None,
    endpoint: Any = None,
    client: Any = None,
    chunk_chars: int | None = None,
    max_chunks: int | None = None,
    max_tokens: int | None = None,
) -> LlmExtraction:
    """调用对话模型解析招标文件；未配置模型或调用失败时返回空结果 + warnings。"""

    meta = LlmExtraction()
    text = strip_noise(raw_text or "")
    if not text.strip():
        meta.warnings.append("文本为空，跳过模型解析")
        return meta

    if client is None:
        if endpoint is None or not getattr(endpoint, "model_configured", False):
            meta.warnings.append("未配置对话模型，仅使用规则解析")
            return meta
        try:
            client = ModelClient(endpoint)
        except Exception as exc:  # noqa: BLE001 - 模型不可用必须回退规则
            meta.warnings.append(f"模型客户端初始化失败：{exc}")
            return meta
    if not getattr(client, "available", True):
        meta.warnings.append("模型端点不可用，仅使用规则解析")
        return meta

    chunk_size = int(chunk_chars or getattr(settings, "parse_llm_chunk_chars", _DEFAULT_CHUNK_CHARS))
    chunk_limit = int(max_chunks or getattr(settings, "parse_llm_max_chunks", _DEFAULT_MAX_CHUNKS))
    token_limit = int(max_tokens or getattr(settings, "parse_llm_max_tokens", _DEFAULT_MAX_TOKENS))
    chunks = _chunk_text(text, chunk_size)
    selected, total = _select_chunks(chunks, package, chunk_limit)
    meta.chunks_total = total
    meta.chunks_used = len(selected)
    if not selected:
        return meta

    compact_text = _match_key(text)
    compacted_pages = _prepare_pages(pages or [raw_text])
    field_defs = _field_prompt(package)
    system = {"role": "system", "content": _SYSTEM_PROMPT}
    result = ExtractionResult()

    for index, chunk in selected:
        user = (
            f"{field_defs}\n\n"
            f"招标文件片段（第 {index + 1}/{total} 段）：\n<<<BEGIN>>>\n{chunk}\n<<<END>>>\n\n"
            "请输出上述结构的严格 JSON。"
        )
        try:
            raw = client.complete(
                [system, {"role": "user", "content": user}],
                max_tokens=token_limit,
                temperature=0,
            )
            meta.calls += 1
        except Exception as exc:  # noqa: BLE001 - 失败回退规则
            meta.warnings.append(f"模型调用失败：{exc}")
            break
        payload = _parse_json_object(str(raw or ""))
        if not payload:
            meta.warnings.append(f"第 {index + 1} 段模型输出无法解析为 JSON")
            continue
        try:
            meta.rejected += _merge_chunk(
                result, payload, package, compact_text, compacted_pages
            )
        except Exception as exc:  # noqa: BLE001 - 单段模型输出异常不能阻断解析
            meta.warnings.append(f"第 {index + 1} 段模型结果合并失败：{exc}")

    result.sections = []
    meta.result = result
    meta.used = meta.calls > 0
    if meta.rejected:
        meta.warnings.append(
            f"模型输出中有 {meta.rejected} 条内容未能在原文找到依据，已丢弃"
        )
    if meta.chunks_used < meta.chunks_total:
        meta.warnings.append(
            f"文档较长，模型仅解析了 {meta.chunks_used}/{meta.chunks_total} 个与字段最相关的片段"
        )
    return meta


def _dedupe_requirements(items: list[RequirementItem]) -> list[RequirementItem]:
    seen: set[str] = set()
    out: list[RequirementItem] = []
    for item in items:
        key = _match_key(item.text)[:200]
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out[:160]


def _dedupe_risks(items: list[RiskItem]) -> list[RiskItem]:
    seen: set[str] = set()
    out: list[RiskItem] = []
    for item in items:
        key = _match_key(item.text)[:200]
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out[:100]


def _dedupe_parameters(items: list[ParameterItem]) -> list[ParameterItem]:
    seen: set[str] = set()
    out: list[ParameterItem] = []
    for item in items:
        key = _match_key(item.name)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out[:300]


def _dedupe_materials(items: list[MaterialItem]) -> list[MaterialItem]:
    seen: set[str] = set()
    out: list[MaterialItem] = []
    for item in items:
        key = normalize_material_key(item.name, item.spec)
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out[:400]


def merge_extraction(base: ExtractionResult, llm: ExtractionResult) -> dict[str, int]:
    """把模型结果合并进规则结果：模型有依据的字段优先，列表并集去重。"""

    stats = {"fields_added": 0, "fields_replaced": 0, "requirements": 0, "risks": 0}
    for key, candidate in llm.fields.items():
        existing = base.fields.get(key)
        if existing is None:
            stats["fields_added"] += 1
        elif _match_key(existing.value) != _match_key(candidate.value):
            stats["fields_replaced"] += 1
        if existing is None or candidate.value:
            base.fields[key] = candidate

    before_req = len(base.requirements)
    base.requirements = _dedupe_requirements([*base.requirements, *llm.requirements])
    stats["requirements"] = max(0, len(base.requirements) - before_req)

    before_risks = len(base.risks)
    base.risks = _dedupe_risks([*base.risks, *llm.risks])
    stats["risks"] = max(0, len(base.risks) - before_risks)

    if llm.scoring:
        existing_scoring = {(item.name, item.score) for item in base.scoring}
        merged_scoring = list(base.scoring)
        for item in llm.scoring:
            if (item.name, item.score) not in existing_scoring:
                merged_scoring.append(item)
                existing_scoring.add((item.name, item.score))
        base.scoring = _normalize_scoring_models(merged_scoring)

    base.parameters = _dedupe_parameters([*base.parameters, *llm.parameters])
    base.materials = _dedupe_materials([*base.materials, *llm.materials])

    base.stats = {
        **base.stats,
        "fields": len(base.fields),
        "materials": len(base.materials),
        "parameters": len(base.parameters),
        "scoring": len(base.scoring),
        "requirements": len(base.requirements),
        "risks": len(base.risks),
    }
    return stats
