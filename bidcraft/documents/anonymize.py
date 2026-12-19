"""DOCX 脱敏扫描与清洗：在真实 DOCX 上识别身份/联系信息，生成脱敏副本。

设计要点
--------
* 扫描范围覆盖正文段落、表格与嵌套表格、页眉页脚、封面、文本框
  （``w:txbxContent`` 内的 ``w:t``）、超链接显示文本、图片（可选 OCR）、
  核心属性、自定义属性（``docProps/custom.xml``）、批注、修订
  （``w:ins``/``w:del`` 的作者与文本）、隐藏文字（``w:vanish``）、
  以及 ``docProps/app.xml``/``people.xml`` 等原始 XML 元数据。
* 每条发现（finding）记录类别、风险、原始文本、出现位置、建议动作与
  占位符；位置用稳定的 ``location``（如 ``body:p3``、``header:1``、
  ``table:0:r1c2``、``core:author``）以便报告与人工确认。
* 清洗：把文档按「文本上下文」聚合 w:t 文本再匹配，命中区间映射回每个
  ``w:t`` 字符级切片替换/删除，保留格式；跨 run 的命中也能正确处理。
  只改文本内容，不增删段落/表格结构，不删除技术内容。
* 原子落盘：先写临时文件并校验，成功后才 ``os.replace`` 到最终路径；
  失败清理临时文件，绝不覆盖原始文件。
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from .anonymize_rules import (
    ACTION_DELETE,
    ACTION_KEEP_FLAG,
    ACTION_REPLACE,
    HIGH_RISK_CATEGORIES,
    RISK_HIGH,
    RULES_VERSION,
    CustomTerm,
    Rule,
    all_rules,
    category_label,
    normalize_custom_terms,
    placeholder_for,
)

# WordprocessingML 命名空间
_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_PIC_NS = "http://schemas.openxmlformats.org/drawingml/2006/picture"
_WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
_DC_NS = "http://purl.org/dc/elements/1.1/"
_CP_NS = "http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
_DCTERMS_NS = "http://purl.org/dc/terms/"
_CUSTOM_NS = "http://schemas.openxmlformats.org/officeDocument/2006/custom-properties"
_VT_NS = "http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"
_EP_NS = "http://schemas.openxmlformats.org/officeDocument/2006/extended-properties"
_XML_NS = "http://www.w3.org/XML/1998/namespace"


def _w(tag: str) -> str:
    return f"{{{_W_NS}}}{tag}"


def _q(ns: str, tag: str) -> str:
    return f"{{{ns}}}{tag}"


#: 可能包含正文文本的部件（相对于 DOCX zip 包）。
_DOCUMENT_PART_RE = re.compile(
    r"^word/(document\d*|header\d*|footer\d*|footnotes|endnotes)\.xml$"
)
_COMMENTS_PART_RE = re.compile(r"^word/comments\.xml$")
_PEOPLE_PART_RE = re.compile(r"^word/people\.xml$")
_CORE_PART = "docProps/core.xml"
_CUSTOM_PART = "docProps/custom.xml"
_APP_PART = "docProps/app.xml"

#: 核心属性里可携带身份信息的字段。
_CORE_FIELDS = (
    "title",
    "subject",
    "creator",
    "lastModifiedBy",
    "keywords",
    "description",
    "category",
)

#: 图片文件名/描述中暗示公司 Logo 的线索。
_LOGO_HINT_RE = re.compile(
    r"(?:logo|商标|标识|徽标|标志|企业形象|公司形象|brand\s*mark|company\s*logo)",
    re.IGNORECASE,
)

_IMAGE_SUFFIXES = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tiff", ".tif", ".emf", ".wmf", ".svg"}
)

#: 修订/批注作者替换时使用的占位符（避免与「投标人名称」等规则自撞）。
_AUTHOR_PLACEHOLDER = "[作者已脱敏]"

#: 已脱敏的作者占位值集合：复扫时不再把占位符本身当作身份信息。
_REPLACED_AUTHOR_VALUES = frozenset({_AUTHOR_PLACEHOLDER})

#: 扫描时登记的元数据位置类别（用于把属性类发现映射回动作）。
_META_KIND_ATTR = "attribute"
_META_KIND_PROP = "property"
_META_KIND_PEOPLE = "people"


@dataclass
class Finding:
    """一条脱敏发现（对应一条待确认/待执行的脱敏项）。"""

    category: str
    risk: str
    action: str
    matched_text: str
    placeholder: str
    location: str
    finding_id: str = ""
    occurrences: int = 1
    confirmed: bool = False
    verdict: str = "pending"  # pending | confirmed | rejected | kept
    note: str = ""
    rule_label: str = ""
    context: str = ""
    #: 命中的原始规则动作（内置规则建议动作）；人工可覆盖。
    suggested_action: str = ""
    #: 预备动作：apply 时按 confirmed/verdict 决定最终改写方式。
    #: 内部记录出现的元数据位置（属性/属性元素/people），用于 apply 定位。
    meta_sites: list[dict[str, Any]] = field(default_factory=list)
    #: 图片类发现的定位信息（image_part / media / sha256 / ocr_text / ocr_status 等）。
    image: dict[str, Any] | None = None
    #: 图片内文字发现不允许通过纯文本确认完成——必须人工替换图片（replaced）。
    requires_image_replacement: bool = False
    #: 人工替换后的图片 SHA256 与操作人/时间（apply 前由 replace_image 写入）。
    replacement_sha256: str = ""
    replaced_by: str = ""
    replaced_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "id": self.finding_id,
            "category": self.category,
            "category_label": category_label(self.category),
            "risk": self.risk,
            "action": self.action,
            "suggested_action": self.suggested_action or self.action,
            "matched_text": self.matched_text,
            "placeholder": self.placeholder,
            "location": self.location,
            "occurrences": self.occurrences,
            "confirmed": self.confirmed,
            "verdict": self.verdict,
            "note": self.note,
            "rule_label": self.rule_label,
            "context": self.context,
            "requires_confirmation": self.risk == RISK_HIGH and self.verdict != "confirmed",
        }
        if self.image is not None:
            payload["image"] = dict(self.image)
        if self.requires_image_replacement:
            payload["requires_image_replacement"] = True
            payload["replacement_sha256"] = self.replacement_sha256
            payload["replaced_by"] = self.replaced_by
            payload["replaced_at"] = self.replaced_at
        return payload

    @property
    def key(self) -> tuple[str, str]:
        return (self.category, self.matched_text)

    def effective_action(self) -> str:
        """按人工确认结果计算最终动作（高风险未确认只能 keep_flag）。"""

        if self.verdict == "rejected":
            return ACTION_KEEP_FLAG
        chosen = self.action if self.action in {*ACTIONS_SET} else ""
        if not chosen:
            chosen = ACTION_KEEP_FLAG if self.risk == RISK_HIGH else self.suggested_action
        if self.risk == RISK_HIGH and self.verdict != "confirmed":
            return ACTION_KEEP_FLAG
        if self.verdict == "kept":
            return ACTION_KEEP_FLAG
        if self.requires_image_replacement and not self.replacement_sha256:
            # 图片内文字无法用文本替换处理：没有人工替换图片就绝不算已脱敏。
            return ACTION_KEEP_FLAG
        return chosen


ACTIONS_SET = frozenset({ACTION_REPLACE, ACTION_DELETE, ACTION_KEEP_FLAG})


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def assign_finding_id(category: str, matched_text: str) -> str:
    """发现 ID 是类别+原文的稳定标识，便于跨次扫描/确认对位。

    仅用于内容寻址/对位，不承担安全凭证职能，因此显式声明
    ``usedforsecurity=False``。
    """

    raw = f"{category}\x00{matched_text}".encode()
    return hashlib.sha1(raw, usedforsecurity=False).hexdigest()[:16]


def parse_docx_part_xml(data: bytes) -> ET.Element:
    """DOCX 部件 XML 的统一解析入口（安全加固）。

    DOCX 规范部件（``word/*.xml``、``docProps/*.xml``、``*.rels``）不应包含
    DTD 或 ENTITY 声明；这里显式拒绝带 DTD/外部实体的部件，杜绝实体展开类
    XML 攻击面。解析失败抛出 ``ET.ParseError``，调用方沿用既有逻辑把该部件
    登记为「未检查/跳过」，绝不视为通过。
    """

    head = data[:2048]
    if b"<!DOCTYPE" in head or b"<!ENTITY" in head:
        raise ET.ParseError("DOCX 部件包含 DTD/ENTITY 声明，拒绝解析")
    return ET.fromstring(data)  # nosec B314 - 仅限 DOCX 包内已知部件，DTD/外部实体已在上方拒绝


# --------------------------------------------------------------------------- #
# 文本上下文：把一组 w:t 节点聚合成文本 + 字符→节点偏移映射
# --------------------------------------------------------------------------- #
@dataclass
class _TextNode:
    element: Any
    start: int = 0
    end: int = 0
    hidden: bool = False
    revision: str | None = None
    revision_author: str = ""

    @property
    def text(self) -> str:
        return (self.element.text or "") if self.element is not None else ""


@dataclass
class _TextContext:
    """一段连续文本（一个段落、一个单元格、一条批注正文……）。"""

    location: str
    text: str = ""
    nodes: list[_TextNode] = field(default_factory=list)
    in_textbox: bool = False
    has_hidden: bool = False
    revision_authors: list[str] = field(default_factory=list)


def _run_is_vanish(run: Any) -> bool:
    rpr = run.find(_w("rPr"))
    if rpr is None:
        return False
    vanish = rpr.find(_w("vanish"))
    if vanish is None:
        return False
    return vanish.get(_w("val")) not in {"0", "false", "off"}


def _paragraph_is_vanish(paragraph: Any) -> bool:
    ppr = paragraph.find(_w("pPr"))
    if ppr is None:
        return False
    rpr = ppr.find(_w("rPr"))
    if rpr is None:
        return False
    vanish = rpr.find(_w("vanish"))
    if vanish is None:
        return False
    return vanish.get(_w("val")) not in {"0", "false", "off"}


def _paragraph_text_nodes(paragraph: Any) -> list[_TextNode]:
    """按文档顺序收集段落子树内所有 w:t / w:delText，并沿用修订/隐藏标记。"""

    nodes: list[_TextNode] = []
    paragraph_hidden = _paragraph_is_vanish(paragraph)

    def walk(element: Any, rev: str | None, author: str, hidden: bool) -> None:
        tag = element.tag
        if tag == _w("ins"):
            rev = "ins"
            author = element.get(_w("author")) or author
        elif tag == _w("del"):
            rev = "del"
            author = element.get(_w("author")) or author
        elif tag == _w("t"):
            nodes.append(
                _TextNode(element=element, hidden=hidden, revision=rev, revision_author=author)
            )
            return
        elif tag == _w("delText"):
            nodes.append(
                _TextNode(element=element, hidden=hidden, revision="del", revision_author=author)
            )
            return
        elif tag == _w("r"):
            r_hidden = hidden or _run_is_vanish(element)
            for child in list(element):
                walk(child, rev, author, r_hidden)
            return
        elif tag in (_w("p"), _w("tbl")):
            # 嵌套段落/表格（文本框、表格单元格内）由根遍历单独扫描，
            # 这里不再下钻，避免同一段文本被外层段落重复聚合。
            return
        for child in list(element):
            walk(child, rev, author, hidden)

    hidden_start = paragraph_hidden
    for child in list(paragraph):
        walk(child, None, "", hidden_start)
    return nodes


def _build_context(paragraph: Any, location: str, *, in_textbox: bool = False) -> _TextContext:
    nodes = _paragraph_text_nodes(paragraph)
    parts: list[str] = []
    cursor = 0
    for node in nodes:
        text = node.text
        node.start = cursor
        node.end = cursor + len(text)
        cursor = node.end
        parts.append(text)
    authors: list[str] = []
    for node in nodes:
        if node.revision and node.revision_author and node.revision_author not in authors:
            authors.append(node.revision_author)
    return _TextContext(
        location=location,
        text="".join(parts),
        nodes=nodes,
        in_textbox=in_textbox,
        has_hidden=any(node.hidden for node in nodes),
        revision_authors=authors,
    )


# --------------------------------------------------------------------------- #
# 规则匹配
# --------------------------------------------------------------------------- #
def compile_rules(rules: list[Rule]) -> list[tuple[Rule, re.Pattern[str]]]:
    compiled: list[tuple[Rule, re.Pattern[str]]] = []
    for rule in rules:
        try:
            compiled.append((rule, re.compile(rule.pattern, rule.flags)))
        except re.error:
            continue
    return compiled


def _is_excepted(text: str, rule: Rule) -> bool:
    for pattern in rule.except_patterns:
        try:
            if re.search(pattern, text):
                return True
        except re.error:
            continue
    return False


@dataclass
class _Match:
    rule: Rule
    start: int
    end: int
    text: str


def _find_matches(text: str, compiled: list[tuple[Rule, re.Pattern[str]]]) -> list[_Match]:
    """在单段文本中找出所有规则命中，长命中优先、区间去重叠。"""

    found: list[_Match] = []
    for rule, pattern in compiled:
        for match in pattern.finditer(text):
            try:
                start, end = match.span(rule.group)
            except IndexError:
                start, end = match.span(0)
            if start < 0 or end <= start:
                continue
            piece = text[start:end]
            if not piece.strip():
                continue
            if _is_excepted(piece, rule):
                continue
            found.append(_Match(rule=rule, start=start, end=end, text=piece))
    # 长命中优先、靠前者优先：避免短词切碎长命中（如公司名包含简称）。
    found.sort(key=lambda m: (-(m.end - m.start), m.start))
    accepted: list[_Match] = []
    occupied: list[tuple[int, int]] = []
    for match in found:
        if any(not (match.end <= a or match.start >= b) for a, b in occupied):
            continue
        accepted.append(match)
        occupied.append((match.start, match.end))
    accepted.sort(key=lambda m: m.start)
    return accepted


def _context_snippet(text: str, start: int, end: int, pad: int = 12) -> str:
    left = max(0, start - pad)
    right = min(len(text), end + pad)
    snippet = text[left:right].replace("\n", " ").replace("\r", " ")
    return ("…" if left > 0 else "") + snippet + ("…" if right < len(text) else "")


# --------------------------------------------------------------------------- #
# 扫描器
# --------------------------------------------------------------------------- #
class _Collector:
    """聚合扫描过程中的发现与上下文，供报告和清洗复用。"""

    def __init__(self) -> None:
        self.findings: dict[tuple[str, str], Finding] = {}
        self.issue_log: list[dict[str, Any]] = []
        self.unchecked: list[dict[str, Any]] = []
        self.seen_flags: set[str] = set()
        self.images: list[dict[str, Any]] = []

    def register_image(self, record: dict[str, Any]) -> dict[str, Any]:
        record.setdefault("ocr_status", "unchecked")
        record.setdefault("ocr_text", "")
        record.setdefault("ocr_result", "")
        record.setdefault("ocr_error", "")
        record.setdefault("part", "")
        record.setdefault("media", "")
        record.setdefault("sha256", "")
        record.setdefault("rel_id", "")
        record.setdefault("filename", "")
        record.setdefault("width", 0)
        record.setdefault("height", 0)
        # v0.35.3 RC2 合并验证（OCR-1）：OCR「已执行但未命中」不等于「图片安全」。
        # 真实环境 OCR 召回并非 100%（RC2 实测把「林若川」识别为「林若咱」），
        # 因此未替换图片一律要求人工复核图片内容后才可视为通过：
        #   * replaced          → 人工替换图片（替换图已复核）
        #   * reviewed_clean    → 人工复核确认图片不含身份信息/Logo
        #   * pending_review    → 待人工复核（默认：OCR 未命中/无文字/未配置）
        #   * ocr_detected      → OCR 命中敏感信息（必须替换图片）
        if not record.get("review_status"):
            if record.get("replacement_sha256"):
                record["review_status"] = IMAGE_REVIEW_REPLACED
            elif record.get("has_findings"):
                record["review_status"] = IMAGE_REVIEW_OCR_DETECTED
            else:
                record["review_status"] = IMAGE_REVIEW_PENDING
        self.images.append(record)
        return record

    def add_image_finding(self, record: dict[str, Any]) -> Finding | None:
        key = ("logo", record.get("media") or record.get("part") or "")
        finding = self.findings.get(key)
        if finding is None:
            finding = Finding(
                category="logo",
                risk=RISK_HIGH,
                action=ACTION_REPLACE,
                suggested_action=ACTION_REPLACE,
                matched_text=str(record.get("filename") or record.get("media") or "image"),
                placeholder=placeholder_for("logo"),
                location=f"image:{record.get('media') or record.get('part')}",
                finding_id=assign_finding_id("logo", str(record.get("media") or record.get("part"))),
                occurrences=1,
                rule_label="Logo 图片线索",
                context=str(record.get("ocr_text") or "")[:120],
                image=record,
                requires_image_replacement=True,
            )
            self.findings[key] = finding
        return finding

    def image_stats(self) -> dict[str, Any]:
        records = self.images
        total = len(records)
        failed = sum(1 for item in records if item.get("ocr_status") == "failed")
        # 未检查 = OCR 未启用/失败（二者都不允许判定通过）；已检查 = 其余。
        unchecked = sum(
            1 for item in records if item.get("ocr_status") in {"unchecked", "failed"}
        )
        checked = total - unchecked
        replaced = sum(1 for item in records if item.get("replacement_sha256"))
        pending_replace = sum(
            1
            for item in records
            if item.get("has_findings")
            and not item.get("replacement_sha256")
            and item.get("ocr_status") in {"ok", "text_found"}
        )
        review_pending = sum(
            1
            for item in records
            if effective_ocr_status(item) not in {"unchecked", "failed"}
            and image_review_status(item) == IMAGE_REVIEW_PENDING
        )
        review_required = image_review_required(records)
        reviewed_clean = sum(
            1 for item in records if image_review_status(item) == IMAGE_REVIEW_REVIEWED_CLEAN
        )
        return {
            "total": total,
            "checked": checked,
            "unchecked": unchecked,
            "failed": failed,
            "replaced": replaced,
            "pending_replace": pending_replace,
            "review_pending": review_pending,
            "review_required": review_required,
            "reviewed_clean": reviewed_clean,
        }

    def add_match(
        self,
        context: _TextContext,
        match: _Match,
        *,
        location: str | None = None,
    ) -> Finding:
        rule = match.rule
        category = rule.category
        risk = rule.risk
        if category in HIGH_RISK_CATEGORIES:
            risk = RISK_HIGH
        action = rule.action
        placeholder = placeholder_for(category, rule.placeholder)
        key = (category, match.text)
        loc = location or context.location
        finding = self.findings.get(key)
        if finding is None:
            finding = Finding(
                category=category,
                risk=risk,
                action=action,
                suggested_action=action,
                matched_text=match.text,
                placeholder=placeholder,
                location=loc,
                finding_id=assign_finding_id(category, match.text),
                occurrences=1,
                rule_label=rule.label or category_label(category),
                context=_context_snippet(context.text, match.start, match.end),
            )
            self.findings[key] = finding
        else:
            finding.occurrences += 1
        if context.has_hidden and "hidden_text" not in self.seen_flags:
            self.seen_flags.add("hidden_text")
            self.issue_log.append(
                {
                    "code": "hidden_text",
                    "severity": "warning",
                    "message": "文档包含隐藏文字（w:vanish），已纳入脱敏范围",
                }
            )
        for author in context.revision_authors:
            if author and ("rev", author) not in self.seen_flags:
                self.seen_flags.add(("rev", author))
        if (context.revision_authors or any(n.revision for n in context.nodes)) and (
            "tracked_changes" not in self.seen_flags
        ):
            self.seen_flags.add("tracked_changes")
            self.issue_log.append(
                {
                    "code": "tracked_changes",
                    "severity": "warning",
                    "message": "文档包含修订记录（w:ins/w:del），已纳入脱敏范围",
                }
            )
        return finding

    def add_meta_finding(
        self,
        category: str,
        matched_text: str,
        location: str,
        site: dict[str, Any],
        *,
        rule_label: str,
    ) -> Finding:
        risk = RISK_HIGH if category in HIGH_RISK_CATEGORIES else RISK_MEDIUM
        key = (category, matched_text)
        finding = self.findings.get(key)
        if finding is None:
            finding = Finding(
                category=category,
                risk=risk,
                action=ACTION_REPLACE,
                suggested_action=ACTION_REPLACE,
                matched_text=matched_text,
                placeholder=placeholder_for(category),
                location=location,
                finding_id=assign_finding_id(category, matched_text),
                occurrences=1,
                rule_label=rule_label,
                context=matched_text[:60],
            )
            self.findings[key] = finding
        else:
            finding.occurrences += 1
        finding.meta_sites.append(site)
        return finding


RISK_MEDIUM = "medium"

#: v0.35.3 RC2 合并验证：图片人工复核状态（OCR 未命中 ≠ 通过）。
IMAGE_REVIEW_PENDING = "pending_review"
IMAGE_REVIEW_REVIEWED_CLEAN = "reviewed_clean"
IMAGE_REVIEW_REPLACED = "replaced"
IMAGE_REVIEW_OCR_DETECTED = "ocr_detected"
IMAGE_REVIEW_STATUSES = (
    IMAGE_REVIEW_PENDING,
    IMAGE_REVIEW_REVIEWED_CLEAN,
    IMAGE_REVIEW_REPLACED,
    IMAGE_REVIEW_OCR_DETECTED,
)


def effective_ocr_status(record: dict[str, Any]) -> str:
    """图片 OCR 状态：已人工替换的图片视为已复核（replaced），不再算未检查。

    复扫时替换图会真实 OCR；但历史数据/OCR 不可用时替换本身就是人工核验，
    不能被计入 ``unchecked``，否则替换图片后仍无法通过。
    """

    if (
        record.get("replacement_sha256")
        and str(record.get("replacement_recheck") or "") != "failed"
        and str(record.get("ocr_status") or "") in {"", "unchecked", "failed", "replaced"}
    ):
        return "replaced"
    if str(record.get("ocr_status") or "") == "replaced" and not record.get("replacement_sha256"):
        return "unchecked"
    return str(record.get("ocr_status") or "unchecked")


def image_review_status(record: dict[str, Any]) -> str:
    """图片当前复核状态（兼容无 review_status 的历史记录：未替换即待复核）。

    * 替换图片但替换内容复核失败（replacement_recheck == failed）→ 待替换；
    * 已人工替换且复核通过 → replaced；
    * OCR 命中敏感信息且未替换 → ocr_detected（必须替换）；
    * 人工复核确认无身份信息 → reviewed_clean；
    * 其余（OCR 未命中/无文字/未配置/历史记录）→ pending_review（OCR 未命中 ≠ 安全）。
    """

    if record.get("replacement_sha256"):
        if str(record.get("replacement_recheck") or "") == "failed":
            return IMAGE_REVIEW_OCR_DETECTED
        return IMAGE_REVIEW_REPLACED
    status = str(record.get("review_status") or "")
    if status in {IMAGE_REVIEW_PENDING, IMAGE_REVIEW_REVIEWED_CLEAN, IMAGE_REVIEW_OCR_DETECTED}:
        if status == IMAGE_REVIEW_REVIEWED_CLEAN and record.get("has_findings"):
            return IMAGE_REVIEW_OCR_DETECTED
        return status
    if record.get("has_findings"):
        return IMAGE_REVIEW_OCR_DETECTED
    return IMAGE_REVIEW_PENDING


def image_reviewed_clean(record: dict[str, Any]) -> bool:
    """图片已被认可（人工替换且复核通过，或人工确认不含身份信息）。"""

    return image_review_status(record) in {IMAGE_REVIEW_REPLACED, IMAGE_REVIEW_REVIEWED_CLEAN}


def image_review_pending(records: list[dict[str, Any]]) -> int:
    """已检查（OCR 已执行）但尚未人工复核、也未被替换/未命中敏感信息的图片数。"""

    return sum(1 for item in records if image_review_status(item) == IMAGE_REVIEW_PENDING)


def image_review_required(records: list[dict[str, Any]]) -> int:
    """OCR 命中敏感信息但尚未完成替换的图片数（含替换图复核失败）。"""

    return sum(1 for item in records if image_review_status(item) == IMAGE_REVIEW_OCR_DETECTED)


class ScanResult:
    """扫描结果：发现列表 + 统计 + 隐患日志。"""

    def __init__(self, collector: _Collector) -> None:
        self.collector = collector

    @property
    def findings(self) -> list[Finding]:
        return sorted(
            self.collector.findings.values(),
            key=lambda f: (0 if f.risk == RISK_HIGH else 1, f.category, f.matched_text),
        )

    @property
    def unchecked(self) -> list[dict[str, Any]]:
        return list(self.collector.unchecked)

    @property
    def issues(self) -> list[dict[str, Any]]:
        return list(self.collector.issue_log)

    @property
    def images(self) -> list[dict[str, Any]]:
        return list(self.collector.images)

    def image_stats(self) -> dict[str, Any]:
        return self.collector.image_stats()

    def counts(self) -> dict[str, Any]:
        findings = self.findings
        stats = self.collector.image_stats()
        return {
            "found": sum(f.occurrences for f in findings),
            "unique": len(findings),
            "high_risk": sum(1 for f in findings if f.risk == RISK_HIGH),
            "auto": sum(1 for f in findings if f.risk != RISK_HIGH),
            "manual": sum(1 for f in findings if f.risk == RISK_HIGH),
            "pending": sum(1 for f in findings if f.verdict == "pending"),
            "confirmed": sum(1 for f in findings if f.verdict == "confirmed"),
            "unchecked": stats["unchecked"],
            "images_total": stats["total"],
            "images_checked": stats["checked"],
            "images_unchecked": stats["unchecked"],
            "images_ocr_failed": stats["failed"],
            "images_replaced": stats["replaced"],
            "images_pending_replace": stats["pending_replace"],
            "images_review_pending": stats["review_pending"],
            "images_review_required": stats["review_required"],
            "images_reviewed_clean": stats["reviewed_clean"],
        }


def _nearest_textbox(paragraph: Any, parent_map: dict[Any, Any]) -> bool:
    node = parent_map.get(paragraph)
    while node is not None:
        if node.tag == _w("txbxContent"):
            return True
        node = parent_map.get(node)
    return False


def _parent_map(root: Any) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    stack: list[Any] = [root]
    while stack:
        node = stack.pop()
        for child in list(node):
            mapping[child] = node
            stack.append(child)
    return mapping


def _part_short_name(part: str) -> str:
    if part == "word/document.xml":
        return "body"
    base = Path(part).stem
    return base


def _scan_paragraph_tree(
    root: Any,
    part: str,
    collector: _Collector,
    compiled: list[tuple[Rule, re.Pattern[str]]],
) -> None:
    """扫描一个 XML 部件里的全部段落文本节点（含表格/文本框内的段落）。"""

    parents = _parent_map(root)
    short = _part_short_name(part)
    for index, paragraph in enumerate(root.iter(_w("p"))):
        in_tb = _nearest_textbox(paragraph, parents)
        prefix = f"{short}:txbx" if in_tb else short
        location = f"{prefix}:p{index}"
        context = _build_context(paragraph, location, in_textbox=in_tb)
        if not context.text.strip():
            continue
        for match in _find_matches(context.text, compiled):
            collector.add_match(context, match)


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _scan_core_properties(
    archive: zipfile.ZipFile,
    collector: _Collector,
    compiled: list[tuple[Rule, re.Pattern[str]]],
) -> None:
    names = archive.namelist()
    if _CORE_PART not in names:
        return
    try:
        root = parse_docx_part_xml(archive.read(_CORE_PART))
    except (KeyError, ET.ParseError):
        collector.issue_log.append(
            {"code": "core_properties_unreadable", "severity": "warning", "message": "核心属性读取失败"}
        )
        return
    children = {_local_name(child.tag): child for child in list(root)}
    for prop_field in _CORE_FIELDS:
        element = children.get(prop_field)
        if element is None or not (element.text or "").strip():
            continue
        value = element.text or ""
        for match in _find_matches(value, compiled):
            collector.add_meta_finding(
                match.rule.category,
                match.text,
                f"core:{field}",
                {"kind": _META_KIND_PROP, "part": _CORE_PART, "field": field},
                rule_label="核心属性",
            )


def _scan_custom_properties(
    archive: zipfile.ZipFile,
    collector: _Collector,
    compiled: list[tuple[Rule, re.Pattern[str]]],
) -> None:
    names = archive.namelist()
    if _CUSTOM_PART not in names:
        return
    try:
        root = parse_docx_part_xml(archive.read(_CUSTOM_PART))
    except (KeyError, ET.ParseError):
        collector.issue_log.append(
            {"code": "custom_properties_unreadable", "severity": "warning", "message": "自定义属性读取失败"}
        )
        return
    for prop in root.iter():
        if _local_name(prop.tag) != "property":
            continue
        prop_name = prop.get("name") or ""
        for value_el in list(prop):
            value = value_el.text or ""
            if not value.strip():
                continue
            for match in _find_matches(value, compiled):
                collector.add_meta_finding(
                    match.rule.category,
                    match.text,
                    f"custom:{prop_name}",
                    {"kind": _META_KIND_PROP, "part": _CUSTOM_PART, "field": prop_name},
                    rule_label="自定义属性",
                )


def _scan_app_properties(
    archive: zipfile.ZipFile,
    collector: _Collector,
    compiled: list[tuple[Rule, re.Pattern[str]]],
) -> None:
    names = archive.namelist()
    if _APP_PART not in names:
        return
    try:
        root = parse_docx_part_xml(archive.read(_APP_PART))
    except (KeyError, ET.ParseError):
        return
    for element in root.iter():
        if element is root:
            continue
        value = element.text or ""
        if not value.strip():
            continue
        for match in _find_matches(value, compiled):
            collector.add_meta_finding(
                match.rule.category,
                match.text,
                f"app:{_local_name(element.tag)}",
                {"kind": _META_KIND_PROP, "part": _APP_PART, "field": _local_name(element.tag)},
                rule_label="扩展属性",
            )


def _scan_people(archive: zipfile.ZipFile, collector: _Collector) -> None:
    """``word/people.xml`` 记录批注/修订作者，属于原始元数据，需脱敏。"""

    for name in archive.namelist():
        if not _PEOPLE_PART_RE.match(name):
            continue
        try:
            root = parse_docx_part_xml(archive.read(name))
        except (KeyError, ET.ParseError):
            continue
        for person in root.iter(_w("person")):
            author = person.get(_w("author")) or ""
            if not author.strip() or author in _REPLACED_AUTHOR_VALUES:
                continue
            collector.add_meta_finding(
                "company",
                author,
                f"people:{author}",
                {"kind": _META_KIND_PEOPLE, "part": name, "index": len(collector.findings)},
                rule_label="批注/修订作者（people.xml）",
            )


def _scan_comments(
    archive: zipfile.ZipFile,
    collector: _Collector,
    compiled: list[tuple[Rule, re.Pattern[str]]],
) -> None:
    """批注（comments.xml）正文文本与作者按段落扫描。"""

    for name in archive.namelist():
        if not _COMMENTS_PART_RE.match(name):
            continue
        try:
            root = parse_docx_part_xml(archive.read(name))
        except (KeyError, ET.ParseError):
            continue
        for index, comment in enumerate(root.iter(_w("comment"))):
            author = comment.get(_w("author")) or ""
            if author.strip():
                collector.add_meta_finding(
                    "company",
                    author,
                    f"comment_author:{index}",
                    {"kind": _META_KIND_ATTR, "part": name, "index": index, "attribute": "author"},
                    rule_label="批注作者",
                )
        parents = _parent_map(root)
        for index, paragraph in enumerate(root.iter(_w("p"))):
            context = _build_context(paragraph, f"comment:p{index}")
            if not context.text.strip():
                continue
            for match in _find_matches(context.text, compiled):
                collector.add_match(context, match)
        _ = parents


def _scan_revision_authors(archive: zipfile.ZipFile, collector: _Collector) -> None:
    """修订作者（w:ins/@w:author、w:del/@w:author）必须脱敏。"""

    for name in archive.namelist():
        if not _DOCUMENT_PART_RE.match(name):
            continue
        try:
            root = parse_docx_part_xml(archive.read(name))
        except (KeyError, ET.ParseError):
            continue
        for tag in ("ins", "del"):
            for node in root.iter(_w(tag)):
                author = node.get(_w("author")) or ""
                if not author.strip() or author in _REPLACED_AUTHOR_VALUES:
                    continue
                collector.add_meta_finding(
                    "company",
                    author,
                    f"{_part_short_name(name)}:{tag}_author",
                    {"kind": _META_KIND_ATTR, "part": name, "attribute": tag, "author": author},
                    rule_label="修订作者",
                )


def _image_size(data: bytes) -> tuple[int, int]:
    """尝试读取图片尺寸；无法解码返回 (0, 0)。"""

    try:
        import io

        from PIL import Image

        with Image.open(io.BytesIO(data)) as img:
            return int(img.width or 0), int(img.height or 0)
    except Exception:  # noqa: BLE001 - 解码失败不影响扫描
        return 0, 0


def _image_rel_id(archive: zipfile.ZipFile, media_name: str) -> tuple[str, str]:
    """从 word/_rels/document.xml.rels 找指向该 media 的 rId 与 Target。"""

    rels_name = "word/_rels/document.xml.rels"
    if rels_name not in archive.namelist():
        return "", ""
    try:
        root = parse_docx_part_xml(archive.read(rels_name))
    except ET.ParseError:
        return "", ""
    for rel in root:
        target = (rel.get("Target") or "").replace("\\", "/").lstrip("./")
        if not target.startswith("word/"):
            candidate = f"word/{target}"
        else:
            candidate = target
        if candidate == media_name:
            return rel.get("Id") or "", rel.get("Target") or ""
    return "", ""


def _scan_images(
    archive: zipfile.ZipFile,
    collector: _Collector,
    compiled: list[tuple[Rule, re.Pattern[str]]],
    *,
    ocr: Callable[[bytes, str], str] | None,
    image_replacements: dict[str, str] | None = None,
    image_replacement_bytes: dict[str, bytes] | None = None,
) -> None:
    """扫描图片：文件名/描述/alt 线索判 Logo；OCR 识别文字（可选）。

    * OCR 不可用或失败 → 登记 ``unchecked``（绝不视为通过）；OCR 成功但无文字
      属于「已检查」（ocr_status=no_text）。
    * 图片内发现的身份文字必须人工替换图片后才能清除（无坐标则不做自动遮盖）。
    * ``image_replacements``：``{part 或 media: 替换图片 SHA256}``；被替换的图片
      不再按原图线索/原图 OCR 判定，若有替换字节则对替换后的内容做 OCR 复核。
    """

    names = archive.namelist()
    replacements = dict(image_replacements or {})
    replacement_bytes = dict(image_replacement_bytes or {})
    alt_texts: dict[str, str] = {}
    for name in names:
        if not name.startswith("word/") or not name.endswith(".xml"):
            continue
        try:
            raw = archive.read(name).decode("utf-8", errors="replace")
        except KeyError:
            continue
        for tag_name in ("descr", "name", "title"):
            for match in re.finditer(rf'{tag_name}="([^"]+)"', raw):
                value = match.group(1)
                if _LOGO_HINT_RE.search(value):
                    alt_texts.setdefault(value, name)

    images = [
        name
        for name in names
        if name.startswith("word/media/") and Path(name).suffix.lower() in _IMAGE_SUFFIXES
    ]
    for name in images:
        base = Path(name).name
        try:
            data = archive.read(name)
            digest = _sha256_bytes(data)
        except KeyError:
            continue
        width, height = _image_size(data)
        rel_id, rel_target = _image_rel_id(archive, name)
        record: dict[str, Any] = {
            "part": name,
            "media": base,
            "filename": base,
            "sha256": digest,
            "rel_id": rel_id,
            "rel_target": rel_target,
            "size": len(data),
            "width": width,
            "height": height,
            "ocr_status": "unchecked",
            "ocr_text": "",
            "ocr_result": "",
            "ocr_error": "",
            "has_findings": False,
        }
        # 1) 人工已替换：按替换内容复核（有字节就 OCR），不再按原图线索判定。
        replacement_sha = replacements.get(base) or replacements.get(name) or ""
        if replacement_sha:
            record["ocr_status"] = "replaced"
            record["replacement_sha256"] = replacement_sha
            record["review_status"] = IMAGE_REVIEW_REPLACED
            replaced_data = replacement_bytes.get(base) or replacement_bytes.get(name)
            if replaced_data is not None and ocr is not None:
                # v0.35.3 RC2 合并验证：替换图片也必须经过 OCR 复核；
                # OCR 失败或替换图仍命中身份信息时，替换不视为完成。
                try:
                    replaced_text = ocr(replaced_data, name) or ""
                except Exception:  # noqa: BLE001 - 替换图片 OCR 失败按未检查
                    record["ocr_status"] = "failed"
                    record["ocr_error"] = "替换图片 OCR 失败"
                    record["replacement_recheck"] = "failed"
                    collector.unchecked.append(
                        {
                            "kind": "image_ocr",
                            "part": name,
                            "reason": "替换图片 OCR 失败",
                            "unchecked": True,
                        }
                    )
                    collector.register_image(record)
                    continue
                record["ocr_text"] = replaced_text[:4000]
                matches = (
                    _find_matches(replaced_text, compiled) if replaced_text.strip() else []
                )
                if matches:
                    record["has_findings"] = True
                    record["ocr_status"] = "ok"
                    record["ocr_result"] = "text_found"
                    record["replacement_recheck"] = "failed"
                    for match in matches:
                        finding = collector.add_match(
                            _TextContext(location=f"image_ocr:{base}", text=replaced_text),
                            match,
                            location=f"image_ocr:{base}",
                        )
                        finding.requires_image_replacement = True
                        finding.risk = RISK_HIGH
                        finding.image = record
                        finding.replacement_sha256 = ""
                        finding.replaced_by = ""
                        finding.replaced_at = ""
                else:
                    record["ocr_status"] = "replaced"
                    record["replacement_recheck"] = "ok"
            collector.register_image(record)
            continue
        # 2) 原图 Logo 线索（仅未替换时）。
        logo_labels = [label for label in alt_texts if _LOGO_HINT_RE.search(label)]
        if _LOGO_HINT_RE.search(base) or logo_labels:
            label = logo_labels[0] if logo_labels else base
            record["logo_hint"] = label
            record["has_findings"] = True
            record["review_status"] = IMAGE_REVIEW_OCR_DETECTED
            collector.add_image_finding(record)
        # 3) 原图 OCR（不可用 → unchecked）。
        if ocr is None:
            collector.unchecked.append(
                {
                    "kind": "image_ocr",
                    "part": name,
                    "reason": "OCR 未启用，图片内文字未检查",
                    "unchecked": True,
                }
            )
            collector.register_image(record)
            continue
        try:
            text = ocr(data, name) or ""
        except Exception as exc:  # noqa: BLE001 - OCR 失败绝不视作通过
            record["ocr_status"] = "failed"
            record["ocr_error"] = f"OCR 失败：{type(exc).__name__}"
            collector.unchecked.append(
                {
                    "kind": "image_ocr",
                    "part": name,
                    "reason": f"OCR 失败：{type(exc).__name__}",
                    "unchecked": True,
                }
            )
            collector.register_image(record)
            continue
        record["ocr_text"] = text[:4000]
        if not text.strip():
            # OCR 正常执行但无文字：属于「已检查且通过」，不算未检查。
            record["ocr_status"] = "no_text"
            record["ocr_result"] = "no_text"
            collector.register_image(record)
            continue
        record["ocr_status"] = "ok"
        record["ocr_result"] = "text_found"
        matches = _find_matches(text, compiled)
        if matches:
            record["has_findings"] = True
            record["review_status"] = IMAGE_REVIEW_OCR_DETECTED
            for match in matches:
                finding = collector.add_match(
                    _TextContext(location=f"image_ocr:{base}", text=text),
                    match,
                    location=f"image_ocr:{base}",
                )
                finding.requires_image_replacement = True
                finding.risk = RISK_HIGH
                finding.image = record
                record["findings"] = sorted(
                    set(record.get("findings") or []) | {finding.finding_id}
                )
        collector.register_image(record)


def scan_docx(
    path: str | Path,
    *,
    custom_terms: list[CustomTerm] | list[str] | list[dict[str, Any]] | None = None,
    ocr: Callable[[bytes, str], str] | None = None,
    image_replacements: dict[str, str] | None = None,
    image_replacement_bytes: dict[str, bytes] | None = None,
) -> ScanResult:
    """扫描 DOCX 包，返回 ``ScanResult``（含发现列表与统计）。"""

    package_path = Path(path)
    normalized_terms = _normalize_terms(custom_terms)
    rules = all_rules(normalized_terms)
    compiled = compile_rules(rules)
    collector = _Collector()
    with zipfile.ZipFile(package_path, "r") as archive:
        for name in archive.namelist():
            if _DOCUMENT_PART_RE.match(name):
                try:
                    root = parse_docx_part_xml(archive.read(name))
                except (KeyError, ET.ParseError):
                    collector.issue_log.append(
                        {"code": "xml_unreadable", "severity": "warning", "message": f"{name} 解析失败"}
                    )
                    continue
                _scan_paragraph_tree(root, name, collector, compiled)
        _scan_comments(archive, collector, compiled)
        _scan_core_properties(archive, collector, compiled)
        _scan_custom_properties(archive, collector, compiled)
        _scan_app_properties(archive, collector, compiled)
        _scan_people(archive, collector)
        _scan_revision_authors(archive, collector)
        _scan_images(
            archive,
            collector,
            compiled,
            ocr=ocr,
            image_replacements=image_replacements,
            image_replacement_bytes=image_replacement_bytes,
        )
    return ScanResult(collector)


def _normalize_terms(
    custom_terms: list[CustomTerm] | list[str] | list[dict[str, Any]] | None,
) -> list[CustomTerm]:
    if custom_terms and all(isinstance(item, CustomTerm) for item in custom_terms):
        return list(custom_terms)
    return normalize_custom_terms(custom_terms)


# --------------------------------------------------------------------------- #
# 清洗：按确认的动作改写文本（保留格式、跨 run 正确切片）
# --------------------------------------------------------------------------- #
def _apply_replacements_to_nodes(
    nodes: list[_TextNode], match: _Match, replacement: str
) -> None:
    """把一个命中区间映射到各 w:t 节点并替换/删除。"""

    for node in nodes:
        if node.element is None:
            continue
        if node.end <= match.start or node.start >= match.end:
            continue
        local_start = max(match.start, node.start) - node.start
        local_end = min(match.end, node.end) - node.start
        if local_end <= local_start:
            continue
        text = node.element.text or ""
        node.element.text = text[:local_start] + replacement + text[local_end:]
        _preserve_space(node.element)
        # 修正同一上下文内其它节点的偏移（替换后长度变化）。
        delta = len(replacement) - (local_end - local_start)
        if delta:
            for other in nodes:
                if other is node:
                    continue
                if other.start >= node.end:
                    other.start += delta
                    other.end += delta
            node.end += delta


def _preserve_space(element: Any) -> None:
    text = element.text or ""
    if text and (text[:1].isspace() or text[-1:].isspace()):
        element.set(f"{{{_XML_NS}}}space", "preserve")


def _action_lookup(scan: ScanResult) -> dict[tuple[str, str], str]:
    return {
        (finding.category, finding.matched_text): finding.effective_action()
        for finding in scan.findings
    }


def _rewrite_document_part(root: Any, part: str, scan: ScanResult, custom_terms: list[CustomTerm],
                           actions: dict[tuple[str, str], str]) -> bool:
    """重写一个部件里的段落文本：重新扫描后用与 scan 一致的规则集执行动作。"""

    compiled = compile_rules(all_rules(custom_terms))
    parents = _parent_map(root)
    short = _part_short_name(part)
    changed = False
    for index, paragraph in enumerate(root.iter(_w("p"))):
        in_tb = _nearest_textbox(paragraph, parents)
        prefix = f"{short}:txbx" if in_tb else short
        location = f"{prefix}:p{index}"
        context = _build_context(paragraph, location, in_textbox=in_tb)
        if not context.text.strip():
            continue
        matches = _find_matches(context.text, compiled)
        if not matches:
            continue
        # 从后往前应用，避免前面替换影响后面偏移。
        for match in sorted(matches, key=lambda m: m.start, reverse=True):
            action = actions.get((match.rule.category, match.text), ACTION_KEEP_FLAG)
            if action == ACTION_KEEP_FLAG:
                continue
            replacement = (
                "" if action == ACTION_DELETE else placeholder_for(match.rule.category, match.rule.placeholder)
            )
            _apply_replacements_to_nodes(context.nodes, match, replacement)
            changed = True
    return changed


def _rewrite_meta_part(
    root: Any,
    part: str,
    scan: ScanResult,
    custom_terms: list[CustomTerm],
    actions: dict[tuple[str, str], str],
) -> bool:
    """重写核心/自定义/扩展属性里的文本。"""

    compiled = compile_rules(all_rules(custom_terms))
    changed = False

    def rewrite_text(element: Any) -> None:
        nonlocal changed
        text = element.text or ""
        if not text.strip():
            return
        matches = _find_matches(text, compiled)
        if not matches:
            return
        for match in sorted(matches, key=lambda m: m.start, reverse=True):
            action = actions.get((match.rule.category, match.text), ACTION_KEEP_FLAG)
            if action == ACTION_KEEP_FLAG:
                continue
            replacement = (
                "" if action == ACTION_DELETE else placeholder_for(match.rule.category, match.rule.placeholder)
            )
            text = text[: match.start] + replacement + text[match.end :]
            changed = True
        element.text = text

    if part == _CORE_PART:
        children = {_local_name(child.tag): child for child in list(root)}
        for prop_field in _CORE_FIELDS:
            element = children.get(prop_field)
            if element is not None:
                rewrite_text(element)
    elif part == _CUSTOM_PART:
        for prop in root.iter():
            if _local_name(prop.tag) != "property":
                continue
            for value_el in list(prop):
                rewrite_text(value_el)
    elif part == _APP_PART:
        for element in root.iter():
            if element is not root:
                rewrite_text(element)
    return changed


def _rewrite_people_part(root: Any, scan: ScanResult, actions: dict[tuple[str, str], str]) -> bool:
    changed = False
    for person in root.iter(_w("person")):
        author = person.get(_w("author")) or ""
        if not author.strip():
            continue
        action = actions.get(("company", author), ACTION_KEEP_FLAG)
        if action == ACTION_DELETE:
            current = person.get(_w("author")) or ""
            if current:
                person.set(_w("author"), "")
                changed = True
        elif action == ACTION_REPLACE:
            current = person.get(_w("author")) or ""
            if current:
                person.set(_w("author"), _AUTHOR_PLACEHOLDER)
                changed = True
    return changed


def _rewrite_revision_authors(root: Any, scan: ScanResult, actions: dict[tuple[str, str], str]) -> bool:
    changed = False
    for tag in ("ins", "del"):
        for node in root.iter(_w(tag)):
            author = node.get(_w("author")) or ""
            if not author.strip():
                continue
            action = actions.get(("company", author), ACTION_KEEP_FLAG)
            if action == ACTION_DELETE:
                node.set(_w("author"), "")
                changed = True
            elif action == ACTION_REPLACE:
                node.set(_w("author"), _AUTHOR_PLACEHOLDER)
                changed = True
    return changed


def _rewrite_comments_part(
    root: Any, scan: ScanResult, custom_terms: list[CustomTerm], actions: dict[tuple[str, str], str]
) -> bool:
    changed = False
    for index, comment in enumerate(root.iter(_w("comment"))):
        author = comment.get(_w("author")) or ""
        if author.strip():
            action = actions.get(("company", author), ACTION_KEEP_FLAG)
            if action == ACTION_DELETE:
                comment.set(_w("author"), "")
                changed = True
            elif action == ACTION_REPLACE:
                comment.set(_w("author"), _AUTHOR_PLACEHOLDER)
                changed = True
    compiled = compile_rules(all_rules(custom_terms))
    for index, paragraph in enumerate(root.iter(_w("p"))):
        context = _build_context(paragraph, f"comment:p{index}")
        if not context.text.strip():
            continue
        matches = _find_matches(context.text, compiled)
        for match in sorted(matches, key=lambda m: m.start, reverse=True):
            action = actions.get((match.rule.category, match.text), ACTION_KEEP_FLAG)
            if action == ACTION_KEEP_FLAG:
                continue
            replacement = (
                "" if action == ACTION_DELETE else placeholder_for(match.rule.category, match.rule.placeholder)
            )
            _apply_replacements_to_nodes(context.nodes, match, replacement)
            changed = True
    return changed


def _serialize_xml(original: bytes, root: Any) -> bytes:
    """序列化 XML，保留原 XML 声明，并恢复常用命名空间前缀。"""

    declaration = re.match(rb"<\?xml[^?]*\?>\s*", original)
    for prefix, uri in (
        ("w", _W_NS),
        ("r", _R_NS),
        ("a", _A_NS),
        ("pic", _PIC_NS),
        ("wp", _WP_NS),
        ("dc", _DC_NS),
        ("cp", _CP_NS),
        ("dcterms", _DCTERMS_NS),
        ("custom", _CUSTOM_NS),
        ("vt", _VT_NS),
        ("ep", _EP_NS),
    ):
        ET.register_namespace(prefix, uri)
    body = ET.tostring(root, encoding="utf-8", xml_declaration=False)
    if declaration is not None:
        return declaration.group(0) + body
    return b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n' + body


def _verify_image_relations(path: Path, replacements: dict[str, tuple[bytes, str]]) -> None:
    """替换后校验：被替换的图片 part 存在且内容哈希匹配，关系文件仍指向它。"""

    with zipfile.ZipFile(path, "r") as archive:
        names = set(archive.namelist())
        for part, (data, _by) in replacements.items():
            if part not in names:
                raise RuntimeError(f"替换图片后 DOCX 缺少媒体部件：{part}")
            if _sha256_bytes(archive.read(part)) != _sha256_bytes(data):
                raise RuntimeError(f"替换图片内容校验失败：{part}")
        rels = "word/_rels/document.xml.rels"
        if rels in names:
            try:
                root = parse_docx_part_xml(archive.read(rels))
            except ET.ParseError:
                return
            targets = {
                f"word/{(rel.get('Target') or '').replace(chr(92), '/').lstrip('./')}"
                for rel in root
                if rel.get("Target")
            }
            for part in replacements:
                if not part.startswith("word/media/"):
                    continue
                if part not in targets:
                    # 允许 header/footer 等其他 part 的关系；只在 document.xml.rels 中找不到且
                    # 没有其它 _rels 引用时才判失败。
                    other = any(
                        name.startswith("word/_rels/")
                        and name.endswith(".rels")
                        and Path(part).name in archive.read(name).decode("utf-8", errors="replace")
                        for name in names
                    )
                    if not other:
                        raise RuntimeError(f"替换图片后 DOCX 图片关系失效：{part}")


def sanitize_docx(
    source_path: str | Path,
    output_path: str | Path,
    scan: ScanResult,
    *,
    custom_terms: list[CustomTerm] | list[str] | list[dict[str, Any]] | None = None,
    image_replacements: dict[str, tuple[bytes, str]] | None = None,
) -> dict[str, Any]:
    """把扫描结果按人工确认结果写入新 DOCX 副本。

    每个发现的最终动作由 :meth:`Finding.effective_action` 计算：高质量高风险
    发现只有 ``verdict == "confirmed"`` 才会被改写；未确认/被拒绝/keep 的项
    原文保持不变。

    写入采用「临时文件 + 校验 + 原子重命名」，失败时清理临时文件，
    绝不触碰 ``source_path``。
    """

    normalized_terms = _normalize_terms(custom_terms)
    actions = _action_lookup(scan)
    # 图片替换：{media 名或 part: (新图片字节, 操作人)}；仅当该 finding 已确认/替换时生效。
    replacements: dict[str, tuple[bytes, str]] = {}
    for key, value in (image_replacements or {}).items():
        if isinstance(value, tuple) and len(value) == 2:
            replacements[str(key)] = (value[0], str(value[1]))
        else:  # pragma: no cover - defensive
            continue
    for finding in scan.findings:
        if finding.image and finding.replacement_sha256:
            media = str(finding.image.get("media") or "")
            part = str(finding.image.get("part") or "")
            for key in (media, part):
                if key and key in replacements:
                    data, _by = replacements[key]
                    if _sha256_bytes(data) != finding.replacement_sha256:
                        raise ValueError("替换图片内容哈希与记录不一致")
    rewriting = any(action != ACTION_KEEP_FLAG for action in actions.values()) or bool(replacements)
    source = Path(source_path)
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix="bidcraft-anonymize-"))
    tmp_target = tmp_dir / ("." + target.name + ".tmp")
    changed_findings: list[dict[str, Any]] = []
    try:
        if not rewriting:
            shutil.copyfile(source, tmp_target)
        else:
            with zipfile.ZipFile(source, "r") as archive:  # noqa: SIM117
                infos = archive.infolist()
                rewritten: dict[str, bytes] = {}
                for name in archive.namelist():
                    if _DOCUMENT_PART_RE.match(name):
                        raw = archive.read(name)
                        try:
                            root = parse_docx_part_xml(raw)
                        except ET.ParseError:
                            continue
                        changed = _rewrite_document_part(
                            root, name, scan, normalized_terms, actions
                        )
                        changed |= _rewrite_revision_authors(root, scan, actions)
                        if changed:
                            rewritten[name] = _serialize_xml(raw, root)
                    elif _COMMENTS_PART_RE.match(name):
                        raw = archive.read(name)
                        try:
                            root = parse_docx_part_xml(raw)
                        except ET.ParseError:
                            continue
                        if _rewrite_comments_part(root, scan, normalized_terms, actions):
                            rewritten[name] = _serialize_xml(raw, root)
                    elif name in {_CORE_PART, _CUSTOM_PART, _APP_PART}:
                        raw = archive.read(name)
                        try:
                            root = parse_docx_part_xml(raw)
                        except ET.ParseError:
                            continue
                        if _rewrite_meta_part(root, name, scan, normalized_terms, actions):
                            rewritten[name] = _serialize_xml(raw, root)
                    elif _PEOPLE_PART_RE.match(name):
                        raw = archive.read(name)
                        try:
                            root = parse_docx_part_xml(raw)
                        except ET.ParseError:
                            continue
                        if _rewrite_people_part(root, scan, actions):
                            rewritten[name] = _serialize_xml(raw, root)
                with zipfile.ZipFile(tmp_target, "w", compression=zipfile.ZIP_DEFLATED) as out:
                    for info in infos:
                        if info.filename in replacements and info.filename.startswith("word/media/"):
                            out.writestr(info, replacements[info.filename][0])
                            continue
                        data = rewritten.get(info.filename)
                        if data is None:
                            data = archive.read(info.filename)
                        out.writestr(info, data)

        from .validator import validate_docx_package

        validation = validate_docx_package(tmp_target)
        issues = validation.get("issues") or []
        fatal = [i for i in issues if i.get("severity") == "error" and i.get("code") == "invalid_docx"]
        if fatal:
            raise RuntimeError("脱敏后的 DOCX 包校验失败：" + str(fatal[0].get("message")))
        if replacements:
            _verify_image_relations(tmp_target, replacements)
        os.replace(tmp_target, target)
    except BaseException:
        tmp_target.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    for finding in scan.findings:
        action = finding.effective_action()
        if action != ACTION_KEEP_FLAG:
            changed_findings.append(
                {
                    "id": finding.finding_id,
                    "category": finding.category,
                    "action": action,
                    "occurrences": finding.occurrences,
                }
            )
    replaced_images = [
        {"part": part, "sha256": _sha256_bytes(data)}
        for part, (data, _by) in sorted(replacements.items())
    ]
    return {
        "changed": len(changed_findings),
        "edited_findings": changed_findings,
        "replaced_images": replaced_images,
    }


# --------------------------------------------------------------------------- #
# 残差复扫 / 报告计数
# --------------------------------------------------------------------------- #
def rescan_docx(
    path: str | Path,
    *,
    custom_terms: list[CustomTerm] | list[str] | list[dict[str, Any]] | None = None,
    ocr: Callable[[bytes, str], str] | None = None,
    image_replacements: dict[str, str] | None = None,
    image_replacement_bytes: dict[str, bytes] | None = None,
) -> ScanResult:
    """对脱敏后的副本重新扫描，返回完整 ScanResult（含复扫 unchecked）。"""

    return scan_docx(
        path,
        custom_terms=custom_terms,
        ocr=ocr,
        image_replacements=image_replacements,
        image_replacement_bytes=image_replacement_bytes,
    )


def rescan_residual(
    path: str | Path,
    *,
    custom_terms: list[CustomTerm] | list[str] | list[dict[str, Any]] | None = None,
    ocr: Callable[[bytes, str], str] | None = None,
    image_replacements: dict[str, str] | None = None,
    image_replacement_bytes: dict[str, bytes] | None = None,
) -> list[dict[str, Any]]:
    """对脱敏后的副本重新扫描，返回仍命中的敏感项（残留风险）。"""

    result = rescan_docx(
        path,
        custom_terms=custom_terms,
        ocr=ocr,
        image_replacements=image_replacements,
        image_replacement_bytes=image_replacement_bytes,
    )
    return [finding.to_dict() for finding in result.findings]


__all__ = [
    "RULES_VERSION",
    "Finding",
    "ScanResult",
    "assign_finding_id",
    "compile_rules",
    "rescan_docx",
    "rescan_residual",
    "sanitize_docx",
    "scan_docx",
    "sha256_file",
]
