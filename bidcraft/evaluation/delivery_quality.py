"""最终交付文件独立质检（P0-02）：解析真实 DOCX/PDF 字节流的规则引擎。

设计边界
========

1. **输入是文件，不是项目状态**：所有检查都从 artifact 登记的真实字节流出发
   （``sha256`` 先重算校验，防止拿到替换后的文件）。项目状态只作为「比对
   基准」参与一致性检查（台账/已审批报价/条款清单），绝不参与评分。
2. **与项目过程质量报告的关系**：报告落 :class:`QualityReport` 同一张表，
   ``source='delivery'`` 与 ``artifact_id/artifact_sha256`` 区分口径；项目
   过程报告（``build_quality_report``）的语义与分值完全不受影响。
3. **规则化，无 LLM**：每条 finding 必须有真实证据（原文引文/页码 None 兜底
   /位置），判定失败就是失败，绝不把「没有读到」当成「通过」。
4. **页码诚实原则**：DOCX 段落没有可靠页码（分页由渲染器决定），``page``
   一律为 ``None``；只有 PDF 能由 pdfplumber 给出真实页码。绝不编造页码。
"""

from __future__ import annotations

import hashlib
import logging
import re
import zipfile
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import clock
from ..documents.validator import validate_docx_package
from ..models import (
    DeliveryArtifact,
    DeliveryQaCheck,
    DeliveryQaWaiver,
    Fact,
    Project,
    QualityFinding,
    QualityReport,
    Requirement,
)

#: 报告类型白名单（report_type 参数）。
REPORT_TYPES = ("full", "critical", "scoring", "commercial", "format", "anonymization")
#: 文件级质检的 finding 稳定键前缀（与项目过程报告的 stable_key 命名空间隔离）。
DELIVERY_STABLE_KEY_PREFIX = "delivery_qa"
logger = logging.getLogger("bidcraft.delivery_qa")
#: anonymization 报告类型依赖暗标检查（P0-01 并行车道）；未接入时按未测量处理。
ANONYMIZATION_UNMEASURED_NOTE = "暗标检查模块尚未接入：本类报告暂无独立规则，请以 full 报告为准"

# 待填占位符（与 documents.document_ir 同一口径，这里不 import 避免渲染层耦合）。
PLACEHOLDER_PATTERN = re.compile(r"\{\{待填:[^}]*\}\}")
# 疑似未替换的模板/生成占位（如 XXX、待补充、TODO、[、] 成对包裹的空槽）。
SUSPICIOUS_PLACEHOLDER_PATTERN = re.compile(
    r"(XX+|xx+|【待|（待|待补充|待填写|待完善|TODO|TBD)"
)
# 疑似引用占位的表格空单元格过多（一行表格全空视为空行内容）。
_HEADING_STYLE_RE = re.compile(r"^(?:heading|标题)\s*([1-9])$", re.IGNORECASE)

#: 上传文件大小上限（与招标文件上传一致：50MB）。
MAX_ARTIFACT_BYTES = 50 * 1024 * 1024
#: 允许的交付文件格式（最终交付件只有这两种）。
ALLOWED_FORMATS = ("docx", "pdf")


class DeliveryQaError(Exception):
    """文件质检的可读失败；``status`` 沿用 HTTP 语义。"""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def detect_format(filename: str, head: bytes) -> str:
    """按扩展名 + 魔数识别 docx/pdf；识别失败返回空串（调用方拒绝）。"""
    suffix = Path(filename).suffix.lower().lstrip(".")
    if suffix not in ALLOWED_FORMATS:
        suffix = ""
    if head.startswith(b"%PDF-"):
        fmt = "pdf"
    elif len(head) >= 2 and head[:2] == b"PK":
        fmt = "docx"
    else:
        fmt = ""
    if suffix and fmt and suffix != fmt:
        return ""
    return fmt or suffix


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _norm(value: Any) -> str:
    return re.sub(r"\s+", "", _text(value))


# --------------------------------------------------------------------------- #
# finding 组装
# --------------------------------------------------------------------------- #


def _finding(
    rule_id: str,
    level: str,
    title: str,
    description: str,
    recommendation: str,
    *,
    evidence: str = "",
    page: int | None = None,
    location: str = "",
    tender_basis: str = "",
    confidence: float = 1.0,
    needs_manual: bool = False,
) -> dict[str, Any]:
    """组装一条文件级 finding；evidence 为空时自动回填描述（保证可举证）。"""
    quote = _text(evidence).strip() or _text(description).strip()[:160]
    return {
        "rule_id": rule_id,
        "level": level,
        "title": title,
        "description": description,
        "recommendation": recommendation,
        "evidence_quote": quote,
        # DOCX 段落没有可靠页码：保持 None，绝不编造。PDF 用真实页码。
        "page": page if (page is None or int(page) > 0) else None,
        "location": _text(location),
        "tender_basis": _text(tender_basis),
        "confidence": float(confidence),
        "needs_manual": bool(needs_manual),
        "sha256": "",  # 运行时由 build_delivery_report 统一补齐
    }


def _level_counts(findings: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in findings:
        counts[item["level"]] = counts.get(item["level"], 0) + 1
    return counts


def _grade_from(counts: dict[str, int]) -> tuple[float, str, str]:
    """只按文件级规则与证据定级：有阻断即 blocked，major≥1 即 needs_fix 口径的 warn。"""
    if counts.get("blocking"):
        return 0.0, "D", "blocked"
    penalty = counts.get("critical", 0) * 15.0 + counts.get("major", 0) * 8.0 + counts.get("minor", 0) * 2.0
    score = max(0.0, round(100.0 - penalty, 2))
    if score >= 90:
        grade, verdict = "A", "pass"
    elif score >= 75:
        grade, verdict = "B", "pass"
    elif score >= 60:
        grade, verdict = "C", "warn"
    else:
        grade, verdict = "D", "warn"
    if counts.get("critical"):
        verdict = "warn"
    return score, grade, verdict


# --------------------------------------------------------------------------- #
# DOCX 解析
# --------------------------------------------------------------------------- #


class _DocxDocument:
    """python-docx + zip/XML 的只读解析结果（正文、表格、页眉页脚、TOC 域）。"""

    def __init__(self, path: Path) -> None:
        from docx import Document as _Document
        from docx.oxml.ns import qn as _qn

        self.qn = _qn
        self.path = path
        self.document = _Document(str(path))
        self.paragraphs = [p for p in self.document.paragraphs]
        self.tables = [t for t in self.document.tables]
        self.zip = zipfile.ZipFile(path, "r")
        self.part_names = set(self.zip.namelist())

    # ---- 文本 ----
    def full_text(self) -> str:
        parts = [p.text for p in self.paragraphs]
        for table in self.tables:
            for row in table.rows:
                for cell in row.cells:
                    parts.append(cell.text)
        # v0.35.0 RC1 P1-04：文本框（w:txbxContent）与嵌套表格
        # （表格单元格内表格）的文本也要纳入，否则占位符/一致性会漏检。
        try:
            from ..documents.anonymize import parse_docx_part_xml

            w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
            for name in sorted(self.part_names):
                if not (
                    name == "word/document.xml"
                    or name.startswith(("word/header", "word/footer"))
                ) or not name.endswith(".xml"):
                    continue
                try:
                    root = parse_docx_part_xml(self.zip.read(name))
                except Exception:  # noqa: BLE001
                    logger.debug("delivery_qa textbox parse skipped: %s", name)
                    continue
                for txbx in root.iter(f"{{{w_ns}}}txbxContent"):
                    text = "".join(
                        node.text or "" for node in txbx.iter(f"{{{w_ns}}}t")
                    )
                    if text.strip():
                        parts.append(text)
        except Exception:  # noqa: BLE001 - 失败不阻断非文本框规则
            logger.debug("delivery_qa textbox scan failed", exc_info=True)
        return "\n".join(parts)

    def header_footer_text(self) -> str:
        """页眉页脚文本（含文本框内文本）；用于一致性/暗标文本检查覆盖面。"""
        parts: list[str] = []
        for section in self.document.sections:
            for part in (section.header, section.footer):
                for paragraph in part.paragraphs:
                    if paragraph.text.strip():
                        parts.append(paragraph.text)
                for table in part.tables:
                    for row in table.rows:
                        for cell in row.cells:
                            if cell.text.strip():
                                parts.append(cell.text)
        return "\n".join(parts)

    def nested_tables(self) -> list:
        """返回所有嵌套表格（单元格内 table）。"""
        out = []
        for table in self.tables:
            for row in table.rows:
                for cell in row.cells:
                    for inner in cell.tables:
                        out.append(inner)
                        for r in inner.rows:
                            for c in r.cells:
                                out.extend(c.tables)
        return out

    def heading_levels(self) -> list[tuple[int, str, int]]:
        """[(level, text, paragraph_index)]；只取 Heading 样式段落。"""
        out: list[tuple[int, str, int]] = []
        for index, paragraph in enumerate(self.paragraphs):
            style = paragraph.style.name if paragraph.style is not None else ""
            match = _HEADING_STYLE_RE.match(str(style or ""))
            if match:
                out.append((int(match.group(1)), paragraph.text.strip(), index))
        return out

    def has_page_number_field(self) -> bool:
        """页脚里是否有 PAGE 域（页码完整性）；只认 instrText 里的 PAGE 指令。"""
        instr = self.qn("w:instrText")
        for section in self.document.sections:
            for paragraph in section.footer.paragraphs:
                for node in paragraph._p.findall(f".//{instr}"):
                    if "PAGE" in (node.text or ""):
                        return True
        return False

    def has_toc_field(self) -> bool:
        """正文里是否有 TOC 域（目录域指令在 w:instrText 中）。"""
        instr = self.qn("w:instrText")
        for paragraph in self.paragraphs:
            for node in paragraph._p.findall(f".//{instr}"):
                text = (node.text or "").strip().upper()
                if text.startswith("TOC"):
                    return True
        return False

    def header_footer_empty(self) -> list[str]:
        """没有任何文字内容的页眉/页脚标签（页脚有 PAGE 域但无文字时不报）。"""
        labels: list[str] = []
        for index, section in enumerate(self.document.sections):
            for label, part in (("页眉", section.header), ("页脚", section.footer)):
                texts = [p.text for p in part.paragraphs]
                has_field = "instrText" in part._element.xml
                if not has_field and not any(t.strip() for t in texts):
                    labels.append(f"节{index + 1}{label}")
        return labels

    def empty_paragraph_run(self) -> tuple[int, int] | None:
        """连续 ≥4 个空段落（可能是空白页）。返回 (起始段, 连续数)。"""
        start, length = None, 0
        worst: tuple[int, int] | None = None
        for index, paragraph in enumerate(self.paragraphs):
            has_drawing = bool(paragraph._p.findall(f".//{self.qn('w:drawing')}"))
            empty = not paragraph.text.strip() and not has_drawing
            if empty:
                if start is None:
                    start = index
                length += 1
            else:
                if length >= 4 and (worst is None or length > worst[1]):
                    worst = (start or 0, length)
                start, length = None, 0
        if length >= 4 and (worst is None or length > worst[1]):
            worst = (start or 0, length)
        return worst

    def count_images(self) -> int:
        return len(self.document.element.body.findall(f".//{self.qn('a:blip')}"))

    def close(self) -> None:
        try:
            self.zip.close()
        except Exception:  # noqa: BLE001 - close 尽力而为
            return


# --------------------------------------------------------------------------- #
# 检查器：每条返回 (findings, stats)；数据不足时返回空且记 measured=False
# --------------------------------------------------------------------------- #


def _check_package_integrity(docx: _DocxDocument) -> list[dict[str, Any]]:
    report = validate_docx_package(docx.path)
    findings: list[dict[str, Any]] = []
    mapping = {
        "placeholder": ("DQ-PLACEHOLDER", "major", "残留待填占位符", "文件中仍有 {{待填:…}} 占位符，必须全部替换为真实内容", "补齐全部待填内容后重新导出"),
        "empty_paragraphs": ("DQ-BLANK-RUN", "minor", "连续空段落", "存在连续空段落，可能产生空白页", "删除多余空段落或在分页处使用「段前分页」"),
        "heading_skip": ("DQ-HEADING-SKIP", "critical", "标题层级跳级", "标题层级不连续，评审目录与导航会混乱", "调整标题层级为逐级递进"),
        "table_missing_header": ("DQ-TABLE-HEADER", "major", "表格缺少表头", "数据表格首行存在空单元格，缺少有效表头", "为数据表格补充表头行"),
        "missing_image_relationship": ("DQ-IMAGE-BROKEN", "critical", "图片引用损坏", "图片关系在包内不存在，导出/打印会显示异常", "重新插入该图片后导出"),
        "empty_image": ("DQ-IMAGE-BROKEN", "critical", "图片数据为空", "图片关系对应的图片数据为空", "重新插入该图片后导出"),
        "blank_document": ("DQ-BLANK-DOC", "blocking", "文档没有正文", "文档没有任何正文内容或表格，不能作为交付件", "检查导出内容与章节确认状态后重新导出"),
        "external_image": ("DQ-IMAGE-EXTERNAL", "minor", "图片引用外部链接", "图片引用指向外部链接，交付后可能失效", "将图片改为嵌入方式"),
    }
    for issue in report.get("issues", []):
        entry = mapping.get(str(issue.get("code") or ""))
        if entry is None:
            continue
        rule_id, level, title, description, recommendation = entry
        location = str(issue.get("location") or "")
        if not location and issue.get("paragraph_index") is not None:
            location = f"paragraph:{issue['paragraph_index']}"
        if not location and issue.get("table_index") is not None:
            location = f"table:{issue['table_index']}"
        findings.append(
            _finding(
                rule_id,
                level,
                title,
                str(issue.get("message") or description),
                recommendation,
                evidence=str(issue.get("text") or issue.get("message") or ""),
                location=location,
            )
        )
    return findings


def _check_headings(docx: _DocxDocument) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    headings = docx.heading_levels()
    stats = {"heading_count": len(headings)}
    if not headings:
        return [], {**stats, "measured": False}
    findings: list[dict[str, Any]] = []
    previous = 0
    for level, text, index in headings:
        if previous and level > previous + 1:
            findings.append(
                _finding(
                    "DQ-HEADING-SKIP",
                    "critical",
                    "标题层级跳级",
                    f"H{previous} 之后直接出现 H{level}：{text[:40]}",
                    "调整标题层级为逐级递进",
                    evidence=text[:120],
                    location=f"paragraph:{index}",
                )
            )
        previous = level
    first_h1 = next((item for item in headings if item[0] == 1), None)
    if first_h1 is None:
        findings.append(
            _finding(
                "DQ-NO-H1",
                "major",
                "缺少一级标题",
                "文档没有任何 Heading 1 样式的章节标题",
                "用 Heading 1 样式标记各章标题",
                evidence=headings[0][1][:120],
                location=f"paragraph:{headings[0][2]}",
            )
        )
    return findings, {**stats, "measured": True}


def _check_scoring_chapters(
    docx: _DocxDocument, scoring_names: list[str]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """评分项 → 章节覆盖：招标评分表里的每一项都应有对应章节标题。"""
    if not scoring_names:
        return [], {"scoring_total": 0, "measured": False}
    headings = [item[1] for item in docx.heading_levels()]
    body_text = _norm(docx.full_text())
    findings: list[dict[str, Any]] = []
    covered = 0
    for name in scoring_names:
        key = _norm(name)[:40]
        if not key:
            continue
        hit = any(key in _norm(heading) for heading in headings) or key in body_text
        if hit:
            covered += 1
        else:
            findings.append(
                _finding(
                    "DQ-SCORING-MISSING",
                    "major",
                    "评分项缺少对应章节",
                    f"评分项「{name[:60]}」在交付文件中找不到对应章节或正文",
                    "为该评分项补充或调整章节内容",
                    tender_basis=f"评分项：{name[:80]}",
                )
            )
    return findings, {
        "scoring_total": len(scoring_names),
        "scoring_covered": covered,
        "measured": True,
    }


def _check_requirements(
    docx: _DocxDocument, requirements: list[tuple[str, str, str]]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """★/▲ 实质性条款 → 交付文件响应覆盖（只在条款清单可用时检查）。"""
    if not requirements:
        return [], {"requirement_total": 0, "measured": False}
    body_text = _norm(docx.full_text())
    findings: list[dict[str, Any]] = []
    covered = 0
    for text, marker, clause_no in requirements:
        key = _norm(text)[:40]
        if not key:
            continue
        hit = key in body_text
        if hit:
            covered += 1
        elif marker in {"★", "▲"}:
            findings.append(
                _finding(
                    "DQ-REQ-UNCOVERED",
                    "blocking" if marker == "★" else "critical",
                    "实质性条款未在交付文件中响应",
                    f"{'★' if marker == '★' else '▲'} 实质性条款「{text[:60]}」在交付文件正文中找不到响应内容",
                    "补充该条款的实质响应内容后重新导出",
                    tender_basis=f"实质性标记 {marker}；条款编号 {clause_no or '—'}",
                    needs_manual=True,
                )
            )
        else:
            findings.append(
                _finding(
                    "DQ-REQ-UNCOVERED",
                    "major",
                    "条款未在交付文件中响应",
                    f"条款「{text[:60]}」在交付文件正文中找不到响应内容",
                    "补充该条款的响应内容",
                    tender_basis=f"条款编号 {clause_no or '—'}",
                )
            )
    return findings, {
        "requirement_total": len(requirements),
        "requirement_covered": covered,
        "measured": True,
    }


def _check_placeholders(
    docx: _DocxDocument, already: set[str] | None = None
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    text = docx.full_text()
    matches = PLACEHOLDER_PATTERN.findall(text)
    suspicious = SUSPICIOUS_PLACEHOLDER_PATTERN.findall(text)
    findings: list[dict[str, Any]] = []
    if matches and "DQ-PLACEHOLDER" not in (already or set()):
        first = next(
            (
                paragraph.text.strip()
                for paragraph in docx.paragraphs
                if PLACEHOLDER_PATTERN.search(paragraph.text)
            ),
            matches[0],
        )
        findings.append(
            _finding(
                "DQ-PLACEHOLDER",
                "major",
                "残留待填占位符",
                f"交付文件中有 {len(matches)} 处 {{待填:…}} 占位符未替换",
                "补齐全部待填内容后重新导出",
                evidence=str(first)[:160],
            )
        )
    if suspicious:
        sample = ""
        for paragraph in docx.paragraphs:
            if SUSPICIOUS_PLACEHOLDER_PATTERN.search(paragraph.text):
                sample = paragraph.text.strip()
                break
        findings.append(
            _finding(
                "DQ-SUSPICIOUS-PLACEHOLDER",
                "minor",
                "疑似未替换的模板文字",
                f"发现 {len(suspicious)} 处疑似占位文字（XX/待补充/TODO 等）",
                "逐处核对并替换为真实内容",
                evidence=sample[:160],
                confidence=0.6,
                needs_manual=True,
            )
        )
    return findings, {"placeholder_count": len(matches), "suspicious_count": len(suspicious)}


def _check_blank_content(docx: _DocxDocument) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    short_chapters = 0
    for level, text, index in docx.heading_levels():
        if level != 1:
            continue
        # H1 章节正文：取该标题后到下一个 H1 之间的非标题段落。
        body_chars = 0
        for paragraph in docx.paragraphs[index + 1 :]:
            style = paragraph.style.name if paragraph.style is not None else ""
            if _HEADING_STYLE_RE.match(str(style or "")):
                match = _HEADING_STYLE_RE.match(str(style or ""))
                if match and int(match.group(1)) == 1:
                    break
            body_chars += len(paragraph.text.strip())
        # 表格承载的章节（清单/一览表）不是空白章节：只要正文有表格即可。
        if body_chars < 20 and not docx.tables:
            short_chapters += 1
            findings.append(
                _finding(
                    "DQ-BLANK-CHAPTER",
                    "major",
                    "章节内容疑似空白",
                    f"章节「{text[:40]}」正文少于 20 字，疑似未完成",
                    "补齐该章内容后重新导出",
                    evidence=text[:120],
                    location=f"paragraph:{index}",
                )
            )
    run = docx.empty_paragraph_run()
    if run is not None:
        findings.append(
            _finding(
                "DQ-BLANK-RUN",
                "minor",
                "连续空段落",
                f"从第 {run[0]} 段起连续 {run[1]} 个空段落，可能产生空白页",
                "删除多余空段落或改用「段前分页」",
                location=f"paragraph:{run[0]}",
            )
        )
    return findings, {"short_chapters": short_chapters}


def _check_page_and_media(
    docx: _DocxDocument, headings: list[tuple[int, str, int]] | None = None
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    # TOC 与正文一致性：有 Heading 1 章节却没有目录域时提示（目录只能来自真实域）。
    if headings and docx.has_toc_field() is False:
        h1 = [text for level, text, _idx in headings if level == 1 and text.strip()]
        if len(h1) >= 2 and not any("目" in p.text and "录" in p.text for p in docx.paragraphs[:5]):
            findings.append(
                _finding(
                    "DQ-TOC-MISSING",
                    "minor",
                    "缺少目录",
                    f"文档有 {len(h1)} 个一级标题章节，但没有任何目录（TOC 域）",
                    "在正文前插入自动目录（TOC 域）后重新导出",
                    evidence=h1[0][:120],
                )
            )
    if not docx.has_page_number_field():
        findings.append(
            _finding(
                "DQ-PAGE-NUMBER",
                "minor",
                "页脚缺少页码",
                "页脚没有 PAGE 域，评审人翻阅纸质件时难以定位",
                "在页脚插入自动页码后重新导出",
                confidence=0.9,
            )
        )
    empty = docx.header_footer_empty()
    if empty:
        findings.append(
            _finding(
                "DQ-HEADER-FOOTER",
                "minor",
                "页眉/页脚为空",
                f"{'、'.join(empty)}没有任何内容，通常交付件需要页眉页脚信息",
                "补充页眉页脚内容（项目名/页码）后重新导出",
                evidence="、".join(empty),
            )
        )
    return findings


def _check_consistency(
    docx: _DocxDocument,
    facts: dict[str, str],
    project: Project,
    quote_summary: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """公司名/项目名/项目编号/投标日期 与台账定稿值一致性。"""
    text = docx.full_text()
    squashed = _norm(text)
    findings: list[dict[str, Any]] = []
    checks = [
        ("bidder.name", "投标人名称", facts.get("bidder.name", "")),
        ("project.name", "项目名称", facts.get("project.name", "") or project.name),
        ("project.number", "项目编号", facts.get("project.number", "")),
    ]
    mismatches: list[dict[str, Any]] = []
    for key, label, value in checks:
        if not _norm(value):
            continue
        if _norm(value) not in squashed:
            mismatches.append({"key": key, "label": label, "expected": value[:80]})
            findings.append(
                _finding(
                    "DQ-CONSISTENCY",
                    "critical",
                    f"{label}与定稿口径不一致",
                    f"交付文件中找不到与台账一致的{label}「{value[:60]}」",
                    "核对并统一全文的公司名/项目名/项目编号后重新导出",
                    tender_basis=f"事实台账 {key}",
                    evidence=f"期望：{value[:120]}",
                    needs_manual=True,
                )
            )
    # 已审批报价版本金额（可审计的商务一致性）
    total = quote_summary.get("total_with_tax") or quote_summary.get("total_amount")
    if total is not None:
        expected = f"{float(total):.2f}"
        normalized_total = _norm(f"{float(total):,.2f}")
        if normalized_total not in squashed and expected not in squashed and _norm(f"{float(total):g}") not in squashed:
            findings.append(
                _finding(
                    "DQ-PRICE-MISMATCH",
                    "blocking",
                    "投标报价与已审批报价版本不一致",
                    "交付文件中找不到与已审批报价一致的报价金额，商务标可能引用了旧版本",
                    "核对报价来源并使用已审批报价版本重新导出",
                    tender_basis="已审批报价版本汇总",
                    evidence=f"期望金额：{expected}",
                    needs_manual=True,
                )
            )
    return findings, {
        "consistency_checked": len(checks),
        "consistency_mismatched": len(mismatches),
        "mismatches": mismatches,
    }


def _check_commercial(docx: _DocxDocument) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """商务响应完整性：金额、投标函关键字段、分项报价表存在性。"""
    text = docx.full_text()
    findings: list[dict[str, Any]] = []
    has_amount = bool(
        re.search(r"(投标报价|投标总价|报价合计|含税合计)\s*[：:]?\s*\d", _norm(text))
        or re.search(r"(投标总价|大写|人民币|¥|￥|元)", text)
        or any(
            "金额" in " ".join(cell.text for row in table.rows for cell in row.cells)
            or "报价" in " ".join(cell.text for row in table.rows for cell in row.cells)
            for table in docx.tables
        )
    )
    has_sign = bool(re.search(r"(投标人|法定代表人|授权代表|盖章|签字)", text))
    has_price_table = any(len(table.rows) >= 2 and len(table.columns) >= 3 for table in docx.tables)
    if not has_amount:
        findings.append(
            _finding(
                "DQ-COMMERCIAL-AMOUNT",
                "critical",
                "缺少投标报价内容",
                "交付文件中找不到投标报价相关内容",
                "补齐投标函/开标一览表/分项报价表",
            )
        )
    if not has_sign:
        findings.append(
            _finding(
                "DQ-COMMERCIAL-SIGN",
                "major",
                "缺少签署要素",
                "交付文件中找不到投标人/法定代表人/盖章/签字等签署要素",
                "补充投标函签署栏",
            )
        )
    if not has_price_table:
        findings.append(
            _finding(
                "DQ-COMMERCIAL-PRICE-TABLE",
                "major",
                "缺少分项报价表",
                "交付文件中没有包含金额列的多行表格，分项报价明细疑似缺失",
                "补充分项报价明细表",
            )
        )
    return findings, {
        "commercial_amount": has_amount,
        "commercial_sign": has_sign,
        "commercial_price_table": has_price_table,
    }


def _check_attachments(docx: _DocxDocument) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """附件/资格证明引用：正文提到「见附件」却没有对应图片或附件式表格。"""
    text = docx.full_text()
    mentions = len(re.findall(r"(附件|附表|详见附|资格证明|证书复印件)", text))
    images = docx.count_images()
    tables = len(docx.tables)
    findings: list[dict[str, Any]] = []
    if mentions >= 3 and images == 0 and tables == 0:
        findings.append(
            _finding(
                "DQ-ATTACHMENT-MISSING",
                "major",
                "疑似缺少附件材料",
                f"正文 {mentions} 处提到附件/证书材料，但文件里没有图片或附表",
                "核对附件是否齐全（扫描件/证书/业绩表）",
                confidence=0.7,
                needs_manual=True,
            )
        )
    return findings, {"attachment_mentions": mentions, "images": images, "tables": tables}


# --------------------------------------------------------------------------- #
# PDF 解析（pypdf/pdfplumber）
# --------------------------------------------------------------------------- #


class _PdfDocument:
    def __init__(self, path: Path) -> None:
        import pdfplumber

        from ..config import settings
        from ..parsing.loader import _guard_pdf_input

        _guard_pdf_input(path)
        page_limit = max(1, int(settings.pdf_max_pages))
        self.pdf = pdfplumber.open(
            str(path), pages=list(range(1, page_limit + 2))
        )
        try:
            pages = list(self.pdf.pages)
            if len(pages) > page_limit:
                raise DeliveryQaError(422, f"PDF 页数超过安全上限（{page_limit} 页）")
            self.pages = pages
            self.texts = [(page.extract_text() or "") for page in pages]
            self.full_text_value = "\n".join(self.texts)
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        try:
            self.pdf.close()
        except Exception:  # noqa: BLE001 - close 尽力而为
            return


def _pdf_check_placeholders(pdf: _PdfDocument) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    total = 0
    for index, text in enumerate(pdf.texts, start=1):
        matches = PLACEHOLDER_PATTERN.findall(text)
        total += len(matches)
        if matches:
            findings.append(
                _finding(
                    "DQ-PLACEHOLDER",
                    "major",
                    "残留待填占位符",
                    f"PDF 第 {index} 页有 {len(matches)} 处 {{待填:…}} 占位符",
                    "补齐待填内容后重新导出 PDF",
                    evidence=str(matches[0]),
                    page=index,
                )
            )
    return findings, {"placeholder_count": total}


def _pdf_check_blank_pages(pdf: _PdfDocument) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    blank: list[int] = []
    for index, text in enumerate(pdf.texts, start=1):
        page = pdf.pages[index - 1]
        has_text = bool(text.strip())
        has_objects = bool(getattr(page, "chars", None) or getattr(page, "images", None) or getattr(page, "rects", None))
        if not has_text and not has_objects:
            blank.append(index)
    if blank:
        findings.append(
            _finding(
                "DQ-BLANK-PAGE",
                "minor",
                "疑似空白页",
                f"第 {'、'.join(str(i) for i in blank[:10])} 页没有任何文本/图片/图形",
                "删除空白页或检查分页设置后重新导出",
                evidence="空白页：" + "、".join(str(i) for i in blank[:10]),
                page=blank[0],
                confidence=0.9,
            )
        )
    return findings, {"blank_pages": blank, "page_count": len(pdf.pages)}


def _pdf_check_consistency(
    pdf: _PdfDocument, facts: dict[str, str], project: Project, quote_summary: dict[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    squashed = _norm(pdf.full_text_value)
    findings: list[dict[str, Any]] = []
    checks = [
        ("bidder.name", "投标人名称", facts.get("bidder.name", "")),
        ("project.name", "项目名称", facts.get("project.name", "") or project.name),
        ("project.number", "项目编号", facts.get("project.number", "")),
    ]
    for key, label, value in checks:
        if not _norm(value):
            continue
        if _norm(value) not in squashed:
            page = next((i for i, t in enumerate(pdf.texts, 1) if _norm(value) and _norm(value) in _norm(t)), None)
            findings.append(
                _finding(
                    "DQ-CONSISTENCY",
                    "critical",
                    f"{label}与定稿口径不一致",
                    f"交付 PDF 中找不到与台账一致的{label}「{value[:60]}」",
                    "核对并统一全文口径后重新导出",
                    tender_basis=f"事实台账 {key}",
                    evidence=f"期望：{value[:120]}",
                    page=page,  # 找不到时为 None（不编造）
                    needs_manual=True,
                )
            )
    return findings, {"consistency_checked": len(checks)}


def _pdf_check_text_quality(pdf: _PdfDocument) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """PDF 文本层质量：无文本层（扫描件）不能判为合规，按未测量/需人工复核处理。

    P1-04 要求区分「已检查且通过 / 发现问题 / 未检查 / 需人工确认」：
    整册或页面几乎没有文本层时，占位符/一致性/评分/商务等基于文本的规则都无法
    可靠执行——必须产出阻断级 finding 且标记 ``measured=False``，不能因为提取
    文本为空而“没有 finding → 通过”。
    """
    text_chars = sum(len(t) for t in pdf.texts)
    page_count = len(pdf.pages)
    per_page = [len(t.strip()) for t in pdf.texts]
    empty_pages = [i + 1 for i, n in enumerate(per_page) if n < 10]
    findings: list[dict[str, Any]] = []
    measured = bool(page_count) and text_chars >= max(20, page_count * 10)
    stats = {
        "page_count": page_count,
        "text_chars": text_chars,
        "measured": measured,
        "text_layer_pages": page_count - len(empty_pages),
        "no_text_pages": empty_pages[:20],
    }
    if page_count and not measured:
        findings.append(
            _finding(
                "DQ-PDF-NO-TEXT",
                "blocking",
                "PDF 缺少文本层（无法完成规则质检）",
                (
                    f"整册 PDF 共 {page_count} 页仅提取到 {text_chars} 个字符，"
                    "疑似扫描件；文本规则无法可靠执行，不能判为合格"
                ),
                "从 DOCX 重新导出可检索 PDF，或人工逐页复核后走豁免流程",
                page=None,
                confidence=0.95,
                needs_manual=True,
            )
        )
    elif page_count and empty_pages:
        findings.append(
            _finding(
                "DQ-PDF-NO-TEXT",
                "major",
                "PDF 部分页面缺少文本层",
                f"共 {len(empty_pages)} 页几乎无文本层（第 {empty_pages[:5]} 页等），这些页内容未检查",
                "人工复核这些页面，或重新从 DOCX 导出",
                page=empty_pages[0],
                confidence=0.9,
                needs_manual=True,
            )
        )
    return findings, stats


# --------------------------------------------------------------------------- #
# 汇编
# --------------------------------------------------------------------------- #


def load_facts(db: Session, project_id: str) -> dict[str, str]:
    rows = db.scalars(select(Fact).where(Fact.project_id == project_id))
    return {row.key: _text(row.value) for row in rows if _text(row.value)}


def load_substantive_requirements(db: Session, project_id: str) -> list[tuple[str, str, str]]:
    rows = db.scalars(select(Requirement).where(Requirement.project_id == project_id))
    return [
        (row.text or "", (row.marker or "").strip(), row.clause_no or "")
        for row in rows
        if _text(row.text)
    ]


def load_quote_summary(db: Session, project_id: str) -> dict[str, Any]:
    from ..models import BoqQuoteVersion

    version = db.scalar(
        select(BoqQuoteVersion)
        .where(
            BoqQuoteVersion.project_id == project_id,
            BoqQuoteVersion.status == "approved",
        )
        .order_by(BoqQuoteVersion.created_at.desc(), BoqQuoteVersion.id.desc())
    )
    return dict(version.summary or {}) if version is not None else {}


def load_scoring_names(db: Session, project_id: str) -> list[str]:
    from ..models import ScoringItem

    rows = db.scalars(select(ScoringItem).where(ScoringItem.project_id == project_id))
    return [row.name for row in rows if _text(row.name)]


#: 可作为有效暗标证据的状态。
ANONYMIZATION_APPLIED_STATUS = "applied"


def match_anonymization_job(
    db: Session, project_id: str, artifact_sha256: str
) -> tuple[Any | None, list[dict[str, Any]]]:
    """按最终交付文件 SHA256 精确匹配脱敏副本（sanitized_sha256）。

    规则（P0-02）：
    * ``artifact_sha256 == sanitized_sha256`` 才允许关联；source_sha256 只用于
      证明原始文件来源，绝不能被当作「最终文件已脱敏」。
    * 只接受 ``status == 'applied'`` 且 ``passed == True`` 的任务；取消/失败/
      未完成的任务不参与匹配。
    * 找不到精确匹配时返回 (None, 候选排查信息)，绝不回退到「最近一次任务」
      或其它项目/版本的任务兜底。
    """

    from ..models import AnonymizationJob

    if not artifact_sha256:
        return None, [{"reason": "缺少交付文件 SHA256，无法匹配暗标任务"}]
    jobs = list(
        db.scalars(
            select(AnonymizationJob)
            .where(AnonymizationJob.project_id == project_id)
            .order_by(AnonymizationJob.created_at.desc(), AnonymizationJob.id.desc())
        )
    )
    exact = [
        job
        for job in jobs
        if job.sanitized_sha256
        and job.sanitized_sha256 == artifact_sha256
        and job.status == ANONYMIZATION_APPLIED_STATUS
    ]
    if exact:
        # 多个任务产生同一脱敏副本时取最新且 passed=true 的。
        exact.sort(key=lambda job: (bool(job.passed), job.applied_at or job.created_at), reverse=True)
        chosen = exact[0]
        return chosen, []
    candidates: list[dict[str, Any]] = []
    for job in jobs[:5]:
        reason = ""
        if job.sanitized_sha256 and job.sanitized_sha256 == artifact_sha256:
            reason = f"任务状态为 {job.status}，未完成脱敏"
        elif job.source_sha256 == artifact_sha256:
            reason = "交付文件等于原始文件指纹（尚未脱敏，不能用 source_sha256 匹配）"
        elif job.sanitized_sha256:
            reason = "脱敏副本指纹与交付文件不一致（可能是旧版本或其它文件）"
        else:
            reason = "任务没有脱敏副本指纹"
        candidates.append(
            {
                "job_id": job.id,
                "status": job.status,
                "passed": bool(job.passed),
                "source_sha256": job.source_sha256 or "",
                "sanitized_sha256": job.sanitized_sha256 or "",
                "reason": reason,
            }
        )
    return None, candidates


def _anonymization_findings(
    db: Session, project_id: str, artifact_sha256: str = ""
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """anonymization 报告类型：按最终交付文件 SHA256 精确关联脱敏任务。

    只汇总真实行（``AnonymizationJob`` / ``AnonymizationFinding``），不重复
    实现脱敏规则，也不编造通过/不通过：没有精确匹配的有效任务时按「未测量」
    并产出阻断项，绝不因为 finding 为空就给出通过结论。
    """

    from ..models import AnonymizationFinding

    matched, candidates = match_anonymization_job(db, project_id, artifact_sha256)
    if matched is None:
        finding = _finding(
            "DQ-ANONYMIZATION-UNCHECKED",
            "critical",
            "未找到与交付文件匹配的暗标脱敏证据",
            (
                "最终交付文件 SHA256 与任何已通过暗标任务生成的脱敏副本（sanitized_sha256）"
                "均不一致；无法证明该文件已完成暗标脱敏"
            ),
            "对最终交付文件先执行暗标扫描、确认并生成脱敏副本，再用脱敏副本作为交付文件并重新质检",
            evidence=(candidates[0]["reason"] if candidates else "项目没有暗标任务"),
            page=None,
            needs_manual=True,
        )
        return [finding], {
            "anonymization": "未找到匹配脱敏副本的暗标任务（未测量）",
            "measured": False,
            "anonymization_sha256_match": False,
            "anonymization_expected_sha256": artifact_sha256,
            "anonymization_candidates": candidates,
        }
    stats: dict[str, Any] = {
        "anonymization_job_id": matched.id,
        "anonymization_status": matched.status,
        "anonymization_passed": bool(matched.passed),
        "anonymization_rules_version": matched.rules_version or "",
        "anonymization_source_sha256": matched.source_sha256 or "",
        "anonymization_sanitized_sha256": matched.sanitized_sha256 or "",
        "anonymization_artifact_sha256": artifact_sha256,
        "anonymization_sha256_match": bool(
            artifact_sha256 and matched.sanitized_sha256 == artifact_sha256
        ),
        "anonymization_applied_by": matched.applied_by or "",
        "anonymization_applied_at": clock.iso_beijing(matched.applied_at),
        "anonymization_created_by": matched.created_by or "",
        "measured": True,
    }
    findings: list[dict[str, Any]] = []
    counts = dict(matched.counts or {})
    unchecked = list(matched.unchecked or [])
    pending = int(counts.get("pending") or 0)
    residual = list(matched.residual or [])
    images_unchecked = int(counts.get("images_unchecked") or 0)
    image_pending = int(counts.get("image_pending") or counts.get("images_pending_replace") or 0)
    image_review_pending = int(counts.get("images_review_pending") or 0)
    image_review_required = int(counts.get("images_review_required") or 0)
    if (
        pending
        or unchecked
        or residual
        or image_pending
        or images_unchecked
        or image_review_pending
        or image_review_required
        or not matched.passed
    ):
        rows = list(
            db.scalars(
                select(AnonymizationFinding)
                .where(AnonymizationFinding.job_id == matched.id)
                .order_by(AnonymizationFinding.id)
            )
        )
        open_rows = [
            row
            for row in rows
            if row.risk == "high" and row.verdict not in {"confirmed", "rejected", "kept"}
        ]
        sample = (open_rows[0].matched_text if open_rows else "") or ""
        location = (open_rows[0].location if open_rows else "") or ""
        if pending or open_rows:
            findings.append(
                _finding(
                    "DQ-ANONYMIZATION-UNCHECKED",
                    "critical",
                    "存在未脱敏的身份信息",
                    (
                        f"暗标检查任务 {matched.id[:8]} 仍有 {max(pending, len(open_rows))} 处"
                        "高风险身份信息未确认处置，交付前必须处理"
                    ),
                    "在暗标检查页确认处置全部高风险身份信息后重新生成脱敏副本",
                    evidence=sample[:160],
                    location=location,
                    needs_manual=True,
                )
            )
        if residual:
            findings.append(
                _finding(
                    "DQ-ANONYMIZATION-RESIDUAL",
                    "critical",
                    "脱敏副本仍有残留身份信息",
                    f"脱敏后复扫仍有 {len(residual)} 处残留命中",
                    "核对残留项并重新应用脱敏",
                    evidence=str(
                        residual[0].get("matched_text")
                        if isinstance(residual[0], dict)
                        else residual[0]
                    )[:160],
                    page=None,
                    needs_manual=True,
                )
            )
        if unchecked or images_unchecked:
            total_unchecked = max(len(unchecked), images_unchecked)
            findings.append(
                _finding(
                    "DQ-ANONYMIZATION-UNCHECKED",
                    "critical",
                    "存在未检查的图片",
                    f"暗标检查有 {total_unchecked} 张图片未能检查（OCR 不可用或失败）",
                    "确保 OCR 可用后重新扫描，或人工替换图片后重新生成脱敏副本",
                    evidence=str((unchecked or [matched.id])[0])[:160],
                    needs_manual=True,
                )
            )
        if image_pending or image_review_required:
            count_replace = max(image_pending, image_review_required)
            findings.append(
                _finding(
                    "DQ-ANONYMIZATION-UNCHECKED",
                    "critical",
                    "图片内身份信息尚未完成替换脱敏",
                    f"有 {count_replace} 张图片识别出身份信息或 Logo，但尚未人工替换图片",
                    "在暗标检查页上传替换后的图片并重新生成脱敏副本",
                    needs_manual=True,
                )
            )
        if image_review_pending:
            findings.append(
                _finding(
                    "DQ-ANONYMIZATION-UNCHECKED",
                    "critical",
                    "图片未经人工复核",
                    (
                        f"有 {image_review_pending} 张图片 OCR 未命中敏感信息，但 OCR 召回并非 100%，"
                        "未经人工复核不能视为通过"
                    ),
                    "在暗标检查页逐张复核图片内容（确认无身份信息/Logo 或上传替换图片）后重新生成脱敏副本",
                    needs_manual=True,
                )
            )
        if not findings:
            findings.append(
                _finding(
                    "DQ-ANONYMIZATION-UNCHECKED",
                    "critical",
                    "暗标任务未通过",
                    f"暗标任务 {matched.id[:8]} 状态为 {matched.status} / passed={bool(matched.passed)}",
                    "完成暗标确认与脱敏并对生成的副本重新质检",
                    needs_manual=True,
                )
            )
    return findings, stats


def build_delivery_report(
    db: Session,
    project: Project,
    artifact,
    *,
    report_type: str = "full",
    created_by: str = "",
    previous_report_id: str | None = None,
) -> tuple[QualityReport, DeliveryQaCheck]:
    """解析 artifact 登记的真实文件，落库一份 ``source='delivery'`` 报告。

    返回 (QualityReport, DeliveryQaCheck)；调用方负责同一事务提交。
    任何文件读取失败都以 ``DeliveryQaError`` 抛出，不产生「假通过」报告。
    """

    if not isinstance(artifact, DeliveryArtifact):
        raise DeliveryQaError(400, "artifact 不存在")
    if report_type not in REPORT_TYPES:
        raise DeliveryQaError(400, f"report_type 只能是 {'/'.join(REPORT_TYPES)}")
    path = Path(artifact.stored_path or "")
    if not path.is_file():
        raise DeliveryQaError(404, "交付文件不存在或已被移动，无法质检")
    size = path.stat().st_size
    if int(artifact.size or 0) and int(artifact.size) != size:
        raise DeliveryQaError(409, "文件大小与登记不一致，疑似被替换，请重新上传")
    digest = sha256_file(path)
    if artifact.sha256 and digest != artifact.sha256:
        raise DeliveryQaError(409, "文件内容与登记的 sha256 不一致，疑似被替换，请重新上传并重新质检")

    fmt = artifact.file_format
    findings: list[dict[str, Any]] = []
    stats: dict[str, Any] = {"file_format": fmt, "size": size, "sha256": digest}
    document = None
    try:
        if fmt == "docx":
            document = _DocxDocument(path)
            findings.extend(_check_package_integrity(document))
            heading_findings, heading_stats = _check_headings(document)
            findings.extend(heading_findings)
            stats.update(heading_stats)
            scoring_names = load_scoring_names(db, project.id)
            scoring_findings, scoring_stats = _check_scoring_chapters(document, scoring_names)
            findings.extend(scoring_findings)
            stats.update(scoring_stats)
            requirements = load_substantive_requirements(db, project.id)
            requirement_findings, requirement_stats = _check_requirements(document, requirements)
            findings.extend(requirement_findings)
            stats.update(requirement_stats)
            placeholder_findings, placeholder_stats = _check_placeholders(
                document, {item["rule_id"] for item in findings}
            )
            findings.extend(placeholder_findings)
            stats.update(placeholder_stats)
            blank_findings, blank_stats = _check_blank_content(document)
            findings.extend(blank_findings)
            stats.update(blank_stats)
            toc_findings = _check_page_and_media(document, document.heading_levels())
            findings.extend(toc_findings)
            facts = load_facts(db, project.id)
            quote_summary = load_quote_summary(db, project.id)
            consistency_findings, consistency_stats = _check_consistency(
                document, facts, project, quote_summary
            )
            findings.extend(consistency_findings)
            stats.update(consistency_stats)
            commercial_findings, commercial_stats = _check_commercial(document)
            findings.extend(commercial_findings)
            stats.update(commercial_stats)
            attachment_findings, attachment_stats = _check_attachments(document)
            findings.extend(attachment_findings)
            stats.update(attachment_stats)
        elif fmt == "pdf":
            document = _PdfDocument(path)
            pdf_findings, pdf_stats = _pdf_check_placeholders(document)
            findings.extend(pdf_findings)
            stats.update(pdf_stats)
            blank_findings, blank_stats = _pdf_check_blank_pages(document)
            findings.extend(blank_findings)
            stats.update(blank_stats)
            facts = load_facts(db, project.id)
            quote_summary = load_quote_summary(db, project.id)
            consistency_findings, consistency_stats = _pdf_check_consistency(
                document, facts, project, quote_summary
            )
            findings.extend(consistency_findings)
            stats.update(consistency_stats)
            text_findings, text_stats = _pdf_check_text_quality(document)
            findings.extend(text_findings)
            stats.update(text_stats)
        else:
            raise DeliveryQaError(400, "只支持 DOCX/PDF 交付文件质检")
    except DeliveryQaError:
        raise
    except Exception as exc:  # noqa: BLE001 - 解析失败是质检结论：失败，不伪装通过
        logger.warning("交付文件解析失败：%s", type(exc).__name__, exc_info=True)
        raise DeliveryQaError(
            422, f"交付文件解析失败（{type(exc).__name__}），请确认文件有效且未损坏"
        ) from exc
    finally:
        if document is not None:
            document.close()

    if report_type == "anonymization":
        findings, anon_stats = _anonymization_findings(db, project.id, digest)
        stats.update(anon_stats)
    elif report_type in {"critical", "scoring", "commercial", "format"}:
        keep = {
            "critical": {"DQ-REQ-UNCOVERED", "DQ-CONSISTENCY", "DQ-PRICE-MISMATCH", "DQ-ANONYMIZATION-UNCHECKED", "DQ-BLANK-DOC"},
            "scoring": {"DQ-SCORING-MISSING"},
            "commercial": {"DQ-COMMERCIAL-AMOUNT", "DQ-COMMERCIAL-SIGN", "DQ-COMMERCIAL-PRICE-TABLE", "DQ-PRICE-MISMATCH"},
            "format": {"DQ-PLACEHOLDER", "DQ-SUSPICIOUS-PLACEHOLDER", "DQ-HEADING-SKIP", "DQ-NO-H1", "DQ-BLANK-RUN", "DQ-BLANK-CHAPTER", "DQ-BLANK-PAGE", "DQ-PAGE-NUMBER", "DQ-HEADER-FOOTER", "DQ-TABLE-HEADER", "DQ-IMAGE-BROKEN", "DQ-IMAGE-EXTERNAL", "DQ-PDF-NO-TEXT"},
        }[report_type]
        findings = [item for item in findings if item["rule_id"] in keep]

    counts = _level_counts(findings)
    score, grade, verdict = _grade_from(counts)

    summary = {
        "kind": "delivery_qa",
        "report_type": report_type,
        "artifact_id": artifact.id,
        "artifact_sha256": digest,
        "filename": artifact.filename,
        "file_format": fmt,
        "size": size,
        "rules_version": 1,
        "stats": stats,
        "note": "最终交付文件独立质检：解析真实文件字节流的规则化检查，不是项目过程质量分",
    }
    report = QualityReport(
        project_id=project.id,
        report_version=_next_delivery_version(db, project.id),
        overall_score=score,
        grade=grade,
        verdict=verdict,
        dimensions=[],
        summary=summary,
        risk_summary={
            "by_level": counts,
            "has_hard_risk": bool(counts.get("blocking")),
            "blocking_open": counts.get("blocking", 0),
        },
        created_by=created_by or "system",
        created_at=clock.utc_now(),
        source="delivery",
        artifact_id=artifact.id,
        artifact_sha256=digest,
        previous_report_id=previous_report_id,
    )
    db.add(report)
    db.flush()

    for item in findings:
        item["sha256"] = digest
        db.add(
            QualityFinding(
                report_id=report.id,
                category="交付文件质检",
                level=item["level"],
                title=item["title"],
                description=item["description"],
                evidence=item,
                recommendation=item["recommendation"],
                status="open",
            )
        )

    status = "passed" if verdict == "pass" else ("blocked" if verdict == "blocked" else "needs_fix")
    check = DeliveryQaCheck(
        project_id=project.id,
        artifact_id=artifact.id,
        artifact_sha256=digest,
        status=status,
        report_type=report_type,
        report_id=report.id,
        created_by=created_by or "system",
        created_at=clock.utc_now(),
    )
    db.add(check)
    db.flush()
    return report, check


def _next_delivery_version(db: Session, project_id: str) -> int:
    current = db.scalar(
        select(QualityReport.report_version)
        .where(QualityReport.project_id == project_id)
        .order_by(QualityReport.report_version.desc())
    )
    return (current or 0) + 1


# --------------------------------------------------------------------------- #
# 门禁读取端：最新有效报告 / 失效判定
# --------------------------------------------------------------------------- #


def latest_check(db: Session, project_id: str) -> DeliveryQaCheck | None:
    return db.scalar(
        select(DeliveryQaCheck)
        .where(DeliveryQaCheck.project_id == project_id)
        .order_by(DeliveryQaCheck.created_at.desc(), DeliveryQaCheck.id.desc())
    )


def check_is_stale(
    db: Session, check: DeliveryQaCheck, artifact
) -> tuple[bool, str]:
    """检查是否已失效：文件 sha256 与检查时的指纹不一致即失效。"""
    if not isinstance(artifact, DeliveryArtifact) or artifact.id != check.artifact_id:
        return True, "检查对应的交付文件已不存在"
    path = Path(artifact.stored_path or "")
    if not path.is_file():
        return True, "交付文件已被移动或删除"
    if not artifact.sha256:
        return True, "交付文件缺少 sha256 指纹"
    if sha256_file(path) != artifact.sha256:
        return True, "交付文件内容已变更（sha256 不一致），历史质检报告不再代表当前文件"
    return False, ""


def latest_artifact(db: Session, project_id: str):
    """项目最近登记的交付文件（「当前交付件」）；没有则返回 None。"""
    return db.scalar(
        select(DeliveryArtifact)
        .where(DeliveryArtifact.project_id == project_id)
        .order_by(DeliveryArtifact.created_at.desc(), DeliveryArtifact.id.desc())
    )


def gate_status(db: Session, project_id: str) -> dict[str, Any]:
    """导出门禁读取的交付质检状态（纯只读，无副作用）。

    状态的判定基准是「当前交付件」= 最近登记的 artifact：

    * 从未登记过交付件（``engaged=False``）：项目尚未接入交付质检工作流，
      门禁不适用（``state='not_required'``），保持历史导出行为不变；
    * 当前交付件没有已完成的有效检查 → ``unchecked``/``checking``（拦截）；
    * 文件被替换（重算 sha256 与登记不一致）→ 报告失效 → ``blocked``（拦截）；
    * 检查结论 passed / needs_fix / blocked 原样透出；存在豁免行 → ``waived``。
    """
    artifact = latest_artifact(db, project_id)
    if artifact is None:
        return {
            "state": "not_required",
            "engaged": False,
            "check_id": None,
            "report_id": None,
            "artifact_id": None,
            "artifact_sha256": None,
            "stale": False,
            "stale_reason": "",
            "reason": "项目尚未登记最终交付文件，交付质检门禁不适用",
            "waiver": None,
        }
    check = db.scalar(
        select(DeliveryQaCheck)
        .where(
            DeliveryQaCheck.project_id == project_id,
            DeliveryQaCheck.artifact_id == artifact.id,
        )
        .order_by(DeliveryQaCheck.created_at.desc(), DeliveryQaCheck.id.desc())
    )
    waiver = (
        db.scalar(
            select(DeliveryQaWaiver)
            .where(DeliveryQaWaiver.check_id == check.id)
            .order_by(DeliveryQaWaiver.waived_at.desc(), DeliveryQaWaiver.id.desc())
        )
        if check is not None
        else None
    )
    stale, reason = check_is_stale(db, check, artifact) if check is not None else (False, "")
    if check is None:
        state = "unchecked"
    elif waiver is not None:
        state = "waived"
    elif stale:
        state = "blocked"
    elif (check.status or "unchecked") in {"unchecked", "checking"}:
        state = check.status or "unchecked"
    elif check.status in {"passed", "needs_fix", "blocked", "waived"}:
        state = check.status
    else:
        state = "unchecked"
    if state == "waived" and stale:
        # 文件被替换后，旧豁免与旧报告一样失效（不能代表新文件）。
        state = "blocked"
    return {
        "state": state,
        "engaged": True,
        "check_id": check.id if check is not None else None,
        "report_id": check.report_id if check is not None else None,
        "artifact_id": artifact.id,
        "artifact_sha256": artifact.sha256,
        "stale": bool(stale),
        "stale_reason": reason,
        "reason": reason,
        "waiver": {
            "id": waiver.id,
            "reason": waiver.reason,
            "waived_by": waiver.waived_by,
            "waived_at": clock.iso_beijing(waiver.waived_at),
        }
        if waiver is not None
        else None,
    }


__all__ = [
    "ALLOWED_FORMATS",
    "ANONYMIZATION_UNMEASURED_NOTE",
    "DELIVERY_STABLE_KEY_PREFIX",
    "MAX_ARTIFACT_BYTES",
    "REPORT_TYPES",
    "DeliveryQaError",
    "build_delivery_report",
    "check_is_stale",
    "detect_format",
    "gate_status",
    "latest_artifact",
    "latest_check",
    "load_facts",
    "load_quote_summary",
    "load_scoring_names",
    "load_substantive_requirements",
    "sha256_file",
]
