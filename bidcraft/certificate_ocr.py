"""证书/资质图片识别：规则抽取为主，可选模型校正。

上传文件只在临时目录停留，识别完成后立即删除；本模块不写数据库、不落证据。
规则抽取完全确定（同输入同输出），模型只在管理员配置了 chat 端点时作为
可选增强；模型失败绝不阻断识别，只会追加一条 warning。
"""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path

from . import model_config
from .knowledge_assets import _PATTERNS, _iso_date
from .parsing.loader import load_document
from .parsing.ocr import OcrError, ocr_image
from .qualifications import EVIDENCE_SUFFIXES, KINDS, MAX_EVIDENCE_BYTES

TARGETS = ("qualification", "personnel")

#: 证书名称（比 knowledge_assets 的「项目名称」更贴近证书）。
_NAME = re.compile(
    r"(?:资质名称|资质证书名称|证书名称|证书名|资质类别|证书类别|"
    r"(?<!单位)(?<!企业)(?<!公司)名称)\s*[:：]?\s*([^\n\r，,。；;]+)"
)
_HOLDER = re.compile(
    r"(?:持证人|持证单位|单位名称|企业名称|公司名称|姓名)\s*[:：]?\s*"
    r"([^\n\r，,。；;]+)"
)
_ISSUER = re.compile(
    r"(?:发证机关|发证单位|颁发机关|颁发单位|发证机构)\s*[:：]?\s*"
    r"([^\n\r，,。；;]+)"
)
_VALID_FROM = re.compile(
    r"(?:发证日期|有效期起|起始日期|生效日期|开始日期|有效期自)\s*[:：]?\s*"
    r"((?:19|20)\d{2}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}\s*日?)"
)
_TITLE = re.compile(
    r"(?:职务|岗位|职称|拟任职务)\s*[:：]?\s*([^\n\r，,。；;]+)"
)
_SPECIALTY = re.compile(
    r"(?:注册专业|执业专业|专业)\s*[:：]?\s*([^\n\r，,。；;]+)"
)
_SOCIAL_MONTHS = re.compile(
    r"(?:社保|社会保险)[^\n\r]{0,20}?(\d{1,3})\s*个?月"
)

_MODEL_FIELDS = (
    "kind",
    "name",
    "holder",
    "cert_no",
    "issuer",
    "valid_from",
    "valid_to",
    "title",
    "specialty",
)
_TEXT_LIMITS = {
    "name": 120,
    "holder": 120,
    "cert_no": 80,
    "issuer": 120,
    "title": 80,
    "specialty": 80,
}

_SYSTEM_CERTIFICATE = """你是一名投标资质证书信息抽取助手。只依据用户给出的证书文字
抽取字段，不要编造。输出严格 JSON 对象，不要 Markdown 代码块，不要解释文字。
字段：kind（license|safety|person|performance|credit|other）、name（资质/证书名称）、
holder（持证人/单位名称/姓名）、cert_no（证书编号）、issuer（发证机关）、
valid_from、valid_to（YYYY-MM-DD；找不到留空）、title（职务）、specialty（注册专业）、
social_months（整数；找不到填 0）。找不到的字段输出空字符串或 null。"""


def _first(pattern: re.Pattern[str], text: str) -> str:
    match = pattern.search(text or "")
    if match is None:
        return ""
    return re.sub(r"\s+", " ", match.group(1)).strip(" \t\r\n#*")


def _iso_or_none(value: str) -> str | None:
    return _iso_date(value) or None


def classify_kind(text: str) -> str:
    """按关键词顺序判定资质类型，命中不了返回 ``other``。"""

    folded = str(text or "")
    if any(word in folded for word in ("营业执照", "建筑业企业资质", "资质证书")):
        return "license"
    if "安全生产许可证" in folded:
        return "safety"
    if any(word in folded for word in ("建造师", "注册", "监理", "工程师")):
        return "person"
    if any(word in folded for word in ("中标", "合同", "验收")):
        return "performance"
    if "信用" in folded:
        return "credit"
    return "other"


def extract_fields(text: str, target: str = "qualification") -> dict:
    """从证书文字中确定性抽取字段（不调用模型、不访问数据库）。"""

    name = _first(_NAME, text)
    if not name:
        name = _first(_PATTERNS["title"], text)
    holder = _first(_HOLDER, text)
    cert_no = _first(_PATTERNS["cert_no"], text)
    issuer = _first(_ISSUER, text)
    valid_from = _iso_or_none(_first(_VALID_FROM, text))
    valid_to = _iso_or_none(_first(_PATTERNS["valid_to"], text))
    title = _first(_TITLE, text)
    specialty = _first(_SPECIALTY, text)
    social_raw = _first(_SOCIAL_MONTHS, text)
    try:
        social_months = max(0, min(600, int(social_raw or 0)))
    except ValueError:  # pragma: no cover - regex only captures digits
        social_months = 0
    return {
        "kind": classify_kind(text),
        "name": name,
        "holder": holder,
        "cert_no": cert_no,
        "issuer": issuer,
        "valid_from": valid_from,
        "valid_to": valid_to,
        "title": title,
        "specialty": specialty,
        "social_months": social_months,
    }


def _extract_text(
    suffix: str, data: bytes, *, probe, warnings: list[str]
) -> str:
    with tempfile.TemporaryDirectory(prefix="bidcraft-cert-") as tmp:
        path = Path(tmp) / f"certificate{suffix}"
        path.write_bytes(data)
        if suffix == ".pdf":
            parsed = load_document(path)
            return str(parsed.text or "").strip()
        try:
            return ocr_image(path, probe=probe).strip()
        except OcrError as exc:
            warnings.append(f"OCR 不可用，请手动填写证书信息：{exc}")
            return ""


def _parse_model_json(raw: str) -> dict:
    """与 chapter_plan 相同的宽松 JSON 解析（容忍 ```json 围栏）。"""

    if not raw:
        return {}
    text = raw.strip()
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


def _refine_with_llm(db, text: str, draft: dict, warnings: list[str]) -> None:
    """可选模型校正；任何失败都只记 warning，不改变规则结果。"""

    if db is None or not text:
        return
    try:
        endpoint = model_config.resolve_chat_endpoint(db)
        if endpoint is None:
            return
        from .generation.agent import ModelClient

        client = ModelClient(endpoint)
        raw = client.complete(
            [
                {"role": "system", "content": _SYSTEM_CERTIFICATE},
                {"role": "user", "content": text[:6000]},
            ],
            max_tokens=600,
            temperature=0,
        )
        parsed = _parse_model_json(raw)
    except Exception:  # noqa: BLE001 - 模型是可选增强，失败必须回退规则
        warnings.append("模型辅助识别失败，已使用规则识别结果")
        return
    if not parsed:
        return

    kind = str(parsed.get("kind") or "").strip()
    if kind in KINDS:
        draft["kind"] = kind
    for field in _MODEL_FIELDS:
        if field == "kind" or field not in parsed:
            continue
        value = str(parsed.get(field) or "").strip()
        if not value:
            continue
        if field in {"valid_from", "valid_to"}:
            iso = _iso_or_none(value)
            if iso:
                draft[field] = iso
            continue
        draft[field] = value[: _TEXT_LIMITS.get(field, 120)]
    if "social_months" in parsed:
        try:
            months = int(parsed.get("social_months"))
        except (TypeError, ValueError):
            months = draft.get("social_months", 0)
        draft["social_months"] = max(0, min(600, months))


def _preview(text: str, limit: int = 1000) -> str:
    cleaned = re.sub(r"[ \t]+\n", "\n", str(text or "")).strip()
    return cleaned[:limit]


def recognize_certificate(
    db,
    *,
    target: str,
    filename: str,
    content: bytes,
    probe=None,
) -> dict:
    """识别一张证书并返回草稿；不写库、不保存上传文件。"""

    wanted_target = str(target or "").strip()
    if wanted_target not in TARGETS:
        raise ValueError("识别目标无效，应为 qualification 或 personnel")
    name = Path(str(filename or "").replace("\\", "/")).name.strip()
    suffix = Path(name).suffix.lower()
    if suffix not in EVIDENCE_SUFFIXES:
        raise ValueError("仅支持 PNG/JPG/JPEG/WEBP/PDF 格式的证书文件")
    data = content or b""
    if not data:
        raise ValueError("上传文件不能为空")
    if len(data) > MAX_EVIDENCE_BYTES:
        raise ValueError("证书文件不能超过 10MB")

    warnings: list[str] = []
    text = _extract_text(suffix, data, probe=probe, warnings=warnings)
    if not text:
        warnings.append("识别到的文字为空，请确认图片清晰")

    fields = extract_fields(text, wanted_target)
    draft: dict = {
        "target": wanted_target,
        "name": fields["name"],
        "holder": fields["holder"],
        "cert_no": fields["cert_no"],
        "issuer": fields["issuer"],
        "valid_from": fields["valid_from"],
        "valid_to": fields["valid_to"],
        "title": fields["title"],
        "specialty": fields["specialty"],
        "social_months": fields["social_months"],
        "warnings": warnings,
        "raw_text_preview": _preview(text),
    }
    if wanted_target == "qualification":
        draft["kind"] = fields["kind"]
    _refine_with_llm(db, text, draft, warnings)
    if wanted_target == "qualification":
        if draft.get("kind") not in KINDS:
            draft["kind"] = "other"
    else:
        draft.pop("kind", None)
    if draft.get("cert_no") and draft.get("valid_to"):
        draft["confidence"] = "high"
    elif draft.get("cert_no") or draft.get("valid_to"):
        draft["confidence"] = "medium"
    else:
        draft["confidence"] = "low"
    return draft
