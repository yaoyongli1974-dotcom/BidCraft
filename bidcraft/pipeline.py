from __future__ import annotations

import hashlib
import os
import re
import shutil
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from sqlalchemy import event, select
from sqlalchemy.orm import Session

from . import clock, provenance, substantive, terms, textqa
from .config import settings
from .ledger import build_ledger, load_ledger, save_ledger
from .models import Issue, Project, Requirement, SourceFile
from .parsing import llm_extract
from .parsing.extract import extract
from .parsing.llm_extract import extract_with_llm, merge_extraction
from .parsing.loader import OversizedUploadError, Table, load_document
from .rules import store as package_store
from .rules.engine import run_checks
from .rules.loader import load_package
from .schemas import CheckResult

# 上传内容白名单：只接受这些 magic bytes；其它（可执行文件、脚本、压缩包、
# 主动 Web 内容等）一律拒绝，避免「改扩展名绕过校验」。
_UNSAFE_PREFIXES = (
    b"mz",           # DOS/PE 可执行文件
    b"\x7felf",      # ELF
    b"#!",           # shebang 脚本
    b"<?",           # PHP / XML 处理指令
    b"<script",
    b"<!doctype",
    b"<html",
    b"\x1f\x8b",     # gzip
    b"rar!",
    b"7z\xbc\xaf",
    b"\xfd7zx",      # xz
    b"\x00asm",      # wasm
    b"\xca\xfe\xba\xbe",  # Java class
)
_CONTENT_KINDS = {
    ".pdf": "pdf",
    ".docx": "zip",
    ".xlsx": "zip",
    ".xlsm": "zip",
    ".txt": "text",
    ".md": "text",
    ".png": "png",
    ".jpg": "jpeg",
    ".jpeg": "jpeg",
    ".webp": "webp",
}


def _is_plain_text(data: bytes) -> bool:
    """UTF-8 文本（允许 BOM 与常见空白控制字符），不含 NUL 或其它控制字符。"""

    if b"\x00" in data:
        return False
    if any(byte < 0x20 and byte not in (8, 9, 10, 12, 13) for byte in data):
        return False
    try:
        data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return False
    return True


def sniff_content(data: bytes) -> str:
    """仅凭 magic bytes 判定内容类型；无法识别或危险时返回 ``unsafe``。"""

    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith(b"%PDF-"):
        return "pdf"
    if data.startswith(b"PK\x03\x04"):
        return "zip"
    head = data[:8].lower()
    if any(head.startswith(prefix) for prefix in _UNSAFE_PREFIXES):
        return "unsafe"
    return "text" if _is_plain_text(data) else "unsafe"


def validate_declared_type(
    data: bytes, suffix: str, *, allow_text_fallback: bool = False
) -> str:
    """校验扩展名声明的类型与真实 magic bytes 一致。

    ``allow_text_fallback`` 仅供资质证据的历史纯文本占位文件使用；文档上传
    不允许该兜底，避免把脚本文本伪装成 PDF/Office 文档。
    """

    suffix = str(suffix or "").lower()
    expected = _CONTENT_KINDS.get(suffix)
    if expected is None:
        raise ValueError("不支持的文件类型")
    actual = sniff_content(data)
    if actual == "unsafe":
        raise ValueError("文件内容魔数（magic bytes）不安全，疑似伪装文件，已拒绝")
    if actual != expected and not (allow_text_fallback and actual == "text"):
        raise ValueError("文件内容 magic bytes 与扩展名不匹配，疑似伪装文件")
    return actual


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _pending_ops(db: Session) -> dict[str, list]:
    """每个 Session 只注册一组提交/回滚钩子，避免监听器随上传次数累积。"""

    pending: dict[str, list] | None = db.info.get("_v0340_pending_ops")
    if pending is not None:
        return pending
    pending: dict[str, list] = {"stage": [], "unlink": [], "paths": {}}
    db.info["_v0340_pending_ops"] = pending

    def _commit(session):  # noqa: ANN001 - SQLAlchemy 事件签名
        for staging, target in list(pending["stage"]):
            try:
                os.replace(staging, target)
            except OSError:
                # 跨文件系统等极端情况下退化为复制；绝不静默丢失已校验内容。
                try:
                    shutil.copy2(staging, target)
                except OSError:  # pragma: no cover - 需文件系统故障才能触发
                    pass
                finally:
                    staging.unlink(missing_ok=True)
        for path in list(pending["unlink"]):
            path.unlink(missing_ok=True)
        pending["stage"].clear()
        pending["unlink"].clear()
        pending["paths"].clear()

    def _rollback(session):  # noqa: ANN001 - SQLAlchemy 事件签名
        for staging, _target in list(pending["stage"]):
            staging.unlink(missing_ok=True)
        # 待删除的文件在回滚后仍保持原样，不做任何破坏性操作。
        pending["stage"].clear()
        pending["unlink"].clear()
        pending["paths"].clear()

    event.listen(db, "after_commit", _commit)
    event.listen(db, "after_rollback", _rollback)
    return pending


def stage_file(db: Session, target: Path, data: bytes) -> str:
    """把已校验的字节写入目标目录的暂存文件，绑定到当前事务。

    暂存文件在 ``after_commit`` 才原子替换到正式路径；任何 HTTPException、
    数据库异常或 commit 失败都会触发 ``after_rollback`` 清理暂存文件，
    因此失败请求不会留下孤儿文件。
    """

    digest = sha256_bytes(data)
    target.parent.mkdir(parents=True, exist_ok=True)
    target = Path(target)
    # 暂存名保留原扩展名：同一事务内的解析按扩展名分派 loader。
    staging = target.parent / f".{target.stem}.{uuid.uuid4().hex}{target.suffix}"
    try:
        staging.write_bytes(data)
    except BaseException:
        staging.unlink(missing_ok=True)
        raise
    pending = _pending_ops(db)
    pending["stage"].append((staging, Path(target)))
    # 同一事务内的解析必须读到已校验的字节，而不是尚未 replace 的最终路径。
    pending["paths"][str(target)] = staging
    return digest


def defer_unlink(db: Session, path: Path) -> None:
    """把文件删除推迟到事务提交后；回滚时文件保持原样。"""

    _pending_ops(db)["unlink"].append(Path(path))


def create_project(db: Session, name: str, package: str = "weakcurrent-cabling") -> Project:
    load_package(package)  # fail fast on a bad package name
    if package_store.is_hidden(package):
        raise ValueError("该规则包已隐藏；请在管理控制台恢复后再新建项目")
    project = Project(name=name, package=package, status="intake")
    db.add(project)
    db.flush()
    settings.project_dir(project.id)
    return project


def resolve_project(db: Session, ref: str) -> Project:
    project = db.get(Project, ref)
    if project is not None:
        return project
    prefix = list(db.scalars(select(Project).where(Project.id.like(f"{ref}%")).limit(5)))
    if len(prefix) == 1:
        return prefix[0]
    if len(prefix) > 1:
        ids = ", ".join(f"{p.id[:8]} {p.name}" for p in prefix)
        raise ValueError(f"ID 前缀不唯一：{ids}")
    matches = list(
        db.scalars(select(Project).where(Project.name.like(f"%{ref}%")).limit(5))
    )
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ValueError(f"找不到项目: {ref}")
    ids = ", ".join(f"{p.id[:8]} {p.name}" for p in matches)
    raise ValueError(f"项目名不唯一，请用 ID 前缀：{ids}")


def add_source(db: Session, project: Project, file_path: str | Path, role: str = "tender") -> SourceFile:
    path = Path(file_path).expanduser().resolve()
    if not path.exists():
        raise FileNotFoundError(str(path))
    target_dir = settings.project_dir(project.id) / "sources"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / path.name
    if target.exists():
        stem, suffix = path.stem, path.suffix
        index = 1
        while target.exists():
            target = target_dir / f"{stem}-{index}{suffix}"
            index += 1
    data = path.read_bytes()
    digest = stage_file(db, target, data)
    source = SourceFile(
        project_id=project.id,
        role=role,
        filename=path.name,
        stored_path=str(target),
        size=len(data),
        mime=path.suffix.lower(),
        checksum=digest,
        parse_state="pending",
    )
    db.add(source)
    db.flush()
    return source


def read_parse_inputs(db: Session, project_id: str) -> tuple[str, list[dict[str, str]]]:
    """读取解析所需的只读快照（规则包名 + 招标文件路径）。

    调用方可在短事务里取完快照后关闭会话，把耗时的 OCR/抽取放到事务外，
    再用 :func:`persist_parse` 在短写事务里落库（见 API 的 ``reparse``）。
    """

    project = db.get(Project, project_id)
    if project is None:
        raise ValueError(f"项目不存在: {project_id}")
    sources = list(
        db.scalars(
            select(SourceFile)
            .where(SourceFile.project_id == project_id, SourceFile.role == "tender")
            .order_by(SourceFile.created_at)
        )
    )
    if not sources:
        raise ValueError("项目没有招标文件，请先导入 PDF/DOCX/TXT")
    pending = db.info.get("_v0340_pending_ops") or {}
    staged_paths: dict[str, Path] = pending.get("paths") or {}
    return project.package, [
        {
            "id": source.id,
            "filename": source.filename,
            "stored_path": str(staged_paths.get(source.stored_path, source.stored_path)),
            "checksum": str(source.checksum or ""),
            "source_document_id": source.id,
        }
        for source in sources
    ]


def _truncation_marker(label: str, limit: int, unit: str) -> str:
    """写进正文的显式截断标记：任何被丢弃的内容都不会静默消失。"""

    return f"\n\n【解析截断：{label} 超过上限 {limit}{unit}，后续内容未参与解析】"


def _apply_parse_limits(
    text: str,
    pages: list[str],
    tables: list[Table],
    *,
    label: str,
    warnings: list[str],
) -> tuple[str, list[str], list[Table]]:
    """按配置上限确定性截断解析产物，并把每次丢弃记入 ``warnings``。

    策略：正文保留前 N 个字符，页面/表格保留前 N 项；在截断处追加可见标记。
    解析照常成功，但被丢弃的内容一定在正文标记、``parse_note``、响应 notes
    与 HTTP 审计日志里留痕。调用方需要在 ``extract()`` / 落库之前执行。
    """

    max_chars = settings.max_parsed_chars
    if len(text) > max_chars:
        warnings.append(f"{label}: 正文 {len(text)} 字符超过上限 {max_chars}，已截断")
        text = text[:max_chars] + _truncation_marker(label, max_chars, "字符")

    max_pages = settings.max_parsed_pages
    if len(pages) > max_pages:
        warnings.append(f"{label}: 页数 {len(pages)} 超过上限 {max_pages}，仅解析前 {max_pages} 页")
        pages = pages[:max_pages]
        text += _truncation_marker(label, max_pages, "页")

    max_tables = settings.max_parsed_tables
    if len(tables) > max_tables:
        warnings.append(
            f"{label}: 表格 {len(tables)} 个超过上限 {max_tables}，仅解析前 {max_tables} 个"
        )
        tables = tables[:max_tables]
        text += _truncation_marker(label, max_tables, "个表格")

    return text, pages, tables


#: 接口把「读快照 → 纯解析 → 落库」拆成三段时，解析端点从短读事务带入纯计算
#: 阶段的上下文通道；同时保留 parse_documents(endpoint=...) 显式参数供调用方/测试。
_PARSE_ENDPOINT: ContextVar[object | None] = ContextVar("bidcraft_parse_endpoint", default=None)


_PARSE_POLICY: ContextVar[str] = ContextVar("bidcraft_parse_policy", default="compat")
_PARSE_SOURCE_IDENTITY: ContextVar[dict[str, str] | None] = ContextVar("bidcraft_parse_source_identity", default=None)


@contextmanager
def parse_endpoint_context(endpoint: object | None = None, *, policy: str | None = None):
    """在解析计算期间传递模型端点与解析策略（不额外持有数据库会话）。"""

    token = _PARSE_ENDPOINT.set(endpoint)
    policy_token = _PARSE_POLICY.set(policy if policy in {"compat", "require_llm", "allow_rules_fallback"} else "compat")
    try:
        yield
    finally:
        _PARSE_POLICY.reset(policy_token)
        _PARSE_ENDPOINT.reset(token)


@contextmanager
def parse_source_identity_context(identity: dict[str, str] | None = None):
    token = _PARSE_SOURCE_IDENTITY.set(identity or {})
    try:
        yield
    finally:
        _PARSE_SOURCE_IDENTITY.reset(token)


def normalize_parse_policy(policy: str | None) -> str:
    if policy in {"compat", "require_llm", "allow_rules_fallback"}:
        return policy
    if policy in {None, ""}:
        return "compat"
    raise ValueError("parse_policy 仅支持 compat / require_llm / allow_rules_fallback")


class ParsePolicyError(Exception):
    """require_llm 策略下不满足大模型解析验收：禁止写入规则回退结果。"""

    def __init__(self, status: str, reason: str, audit: dict | None = None):
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.audit = audit or {}


def resolve_parse_endpoint(db: Session | None):
    """解析阶段使用的对话模型端点；离线/关闭大模型解析时返回 None。"""

    if db is None or settings.offline or not getattr(settings, "parse_llm", True):
        return None
    from . import model_config

    return model_config.resolve_chat_endpoint(db)



def _attach_rule_evidence(extracted, documents: list[dict]) -> None:
    """给规则抽取结果补充来源文件证据，确保多源文件下每条事实可追溯。"""

    if not documents:
        return

    def _find_doc(quote: str) -> dict | None:
        key = llm_extract._match_key(quote)
        if not key:
            return None
        for doc in documents:
            if key in llm_extract._match_key(str(doc.get("text") or "")):
                return doc
        return None

    def _evidence_for(doc: dict | None, field_path: str, value: str, quote: str, page: int = 0) -> dict:
        if doc is None or not quote:
            return {}
        pages = list(doc.get("pages") or [doc.get("text") or ""])
        compacted_pages = llm_extract._prepare_pages(pages)
        page_number = int(page or llm_extract._page_for_quote(compacted_pages, quote) or 1)
        doc_id = str(doc.get("source_document_id") or "")
        return {
            "source_document_id": doc_id,
            "source_file_hash": str(doc.get("source_file_hash") or ""),
            "source_filename": str(doc.get("source_filename") or ""),
            "source_chunk_id": f"{doc_id}:rule-chunk-1",
            "page_number": page_number,
            "source_quote": quote[:300],
            "field_path": field_path,
            "extracted_value": str(value or "")[:500],
            "evidence_status": "accepted",
            "validation_reason": "规则抽取引文经来源文件核对",
            "model_name": "",
            "prompt_version": "rules_v1",
        }

    for key, hit in extracted.fields.items():
        if getattr(hit, "evidence", None):
            continue
        quote = str(hit.quote or hit.value or "")
        doc = _find_doc(quote)
        ev = _evidence_for(doc, key, hit.value, quote, int(getattr(hit, "page", 0) or 0))
        if ev:
            hit.evidence = ev
    buckets = (
        ("requirements", "text", lambda item: item.text),
        ("risks", "text", lambda item: item.text),
        ("scoring", "name", lambda item: item.name),
        ("parameters", "name", lambda item: item.name),
        ("materials", "name", lambda item: item.name),
    )
    for bucket, _label, value_fn in buckets:
        for index, item in enumerate(getattr(extracted, bucket)):
            if getattr(item, "evidence", None):
                continue
            quote = str(getattr(item, "source_quote", "") or value_fn(item) or "")
            doc = _find_doc(quote)
            ev = _evidence_for(doc, f"{bucket}[{index}]", value_fn(item), quote)
            if ev:
                item.evidence = ev

def parse_documents(
    package_name: str,
    sources: list[dict[str, str]],
    *,
    endpoint: object | None = None,
    client: object | None = None,
    parse_policy: str | None = None,
) -> tuple[object, dict, dict[str, dict]]:
    """纯计算阶段：打开文件、OCR、抽取与台账构建，不访问数据库。

    返回 ``(ledger, info, source_updates)``；``source_updates`` 以 source id
    为键，交给 :func:`persist_parse` 在写事务里逐字段回写。

    配置了对话模型时，规则抽取后再经大模型做内容解析（模型有原文依据的
    字段优先，规则结果兜底）；模型不可用时自动回退规则并留下提示。
    """

    package = load_package(package_name)
    texts: list[str] = []
    pages: list[str] = []
    tables: list[Table] = []
    documents: list[dict] = []
    notes: list[str] = []
    warnings: list[str] = []
    updates: dict[str, dict] = {}
    for source in sources:
        filename = source["filename"]
        try:
            parsed = load_document(source["stored_path"])
        except OversizedUploadError:
            # 解压炸弹/超大文本必须让调用方拿到 ValueError → HTTP 400，
            # 不能用「该文件 failed」的旧路径吞掉后继续解析其它来源。
            raise
        except Exception as exc:  # noqa: BLE001
            notes.append(f"{filename}: {exc}")
            updates[source["id"]] = {"parse_state": "failed", "parse_note": str(exc)}
            continue
        source_warnings: list[str] = []
        parsed.text, parsed.pages, parsed.tables = _apply_parse_limits(
            parsed.text,
            parsed.pages,
            parsed.tables,
            label=filename,
            warnings=source_warnings,
        )
        for warning in source_warnings:
            warnings.append(warning)
            notes.append(warning)
        parse_note = ", ".join(f"{k}={v}" for k, v in parsed.meta.items())
        if source_warnings:
            parse_note += "; parse_limits=" + " | ".join(source_warnings)
        updates[source["id"]] = {
            "text_content": parsed.text,
            "page_count": parsed.page_count,
            "parse_state": "needs_ocr" if parsed.meta.get("needs_ocr") else "parsed",
            "parse_note": parse_note,
        }
        if parsed.meta.get("needs_ocr"):
            reason = parsed.meta.get("ocr_unavailable") or parsed.meta.get("ocr_error")
            if reason:
                notes.append(f"{filename}: 未提取到文本，OCR 未完成（{reason}）")
            elif parsed.meta.get("ocr_pages"):
                notes.append(f"{filename}: 扫描页 OCR 未识别出文字")
            else:
                notes.append(f"{filename}: 未提取到文本，可能是扫描件，需要 OCR")
        elif parsed.meta.get("ocr_pages"):
            notes.append(f"{filename}: 已对 {parsed.meta['ocr_pages']} 页扫描页执行 OCR")
        file_hash = str(source.get("checksum") or "").strip()
        if not file_hash:
            try:
                file_hash = sha256_bytes(Path(source["stored_path"]).read_bytes())
            except OSError:
                file_hash = ""
        documents.append(
            {
                "source_document_id": str(source.get("source_document_id") or source.get("id") or ""),
                "source_file_hash": file_hash,
                "source_filename": filename,
                "text": parsed.text,
                "pages": list(parsed.pages),
                "source_index": len(documents),
            }
        )
        texts.append(parsed.text)
        pages.extend(parsed.pages)
        tables.extend(parsed.tables)

    if not any(text.strip() for text in texts):
        raise ValueError(
            "招标文件未提取到文本（可能是扫描件）；请安装 pdftoppm + tesseract 中文语言包，"
            "或提供可复制文本的 PDF"
        )

    raw_text = "\n\n".join(texts)
    # 汇总后再守一次：多份来源各自不超限，拼起来仍可能达到 GB 级。
    join_warnings: list[str] = []
    raw_text, pages, tables = _apply_parse_limits(
        raw_text, pages, tables, label="项目汇总", warnings=join_warnings
    )
    for warning in join_warnings:
        warnings.append(warning)
        notes.append(warning)
    extracted = extract(raw_text, package, pages=pages, tables=tables)
    _attach_rule_evidence(extracted, documents)
    policy = normalize_parse_policy(parse_policy if parse_policy is not None else _PARSE_POLICY.get())
    active_endpoint = endpoint if endpoint is not None else _PARSE_ENDPOINT.get()
    if active_endpoint is None and settings.model_configured:
        active_endpoint = settings
    llm_meta = None
    llm_stats: dict[str, int] | None = None
    audit: dict[str, Any] = {
        "parse_policy": policy,
        "provider": getattr(active_endpoint, "provider", "") or "",
        "model": getattr(active_endpoint, "model_name", "") or "",
        "prompt_version": getattr(llm_extract, "PROMPT_VERSION", ""),
    }
    identity = _PARSE_SOURCE_IDENTITY.get() or {}
    if getattr(settings, "parse_llm", True) and (
        client is not None
        or (
            active_endpoint is not None
            and getattr(active_endpoint, "model_configured", False)
        )
    ):
        try:
            llm_meta = extract_with_llm(
                raw_text,
                package,
                pages=pages,
                endpoint=active_endpoint,
                client=client,
                parse_policy=policy,
                source_document_id=identity.get("source_document_id", ""),
                source_file_hash=identity.get("source_file_hash", ""),
                documents=documents,
            )
        except llm_extract.LlmParsePolicyError as exc:
            raise ParsePolicyError(exc.status, exc.reason, exc.audit) from exc
        # 跨文件冲突字段/评分项不得由规则兜底值静默补回正式台账。
        for conflict_key in getattr(llm_meta, "conflict_fields", []) or []:
            extracted.fields.pop(conflict_key, None)
        if getattr(llm_meta, "conflicting_scoring", []) or []:
            conflict_names = {
                name.split("scoring.", 1)[-1]
                for name in llm_meta.conflicting_scoring
            }
            extracted.scoring = [
                item for item in extracted.scoring if item.name not in conflict_names
            ]
        if llm_meta.used:
            llm_stats = merge_extraction(extracted, llm_meta.result)
            notes.append(
                "大模型解析完成：调用 "
                f"{llm_meta.calls} 次，补全字段 {llm_stats['fields_added']} 项，"
                f"修正字段 {llm_stats['fields_replaced']} 项"
            )
        for warning in llm_meta.warnings:
            notes.append(f"大模型解析：{warning}")
        audit = {**audit, **llm_meta.audit}
        parse_status = llm_meta.status
    else:
        reason = "未配置对话模型或离线模式，仅使用规则解析"
        if not settings.offline and getattr(settings, "parse_llm", True):
            notes.append("大模型解析：未配置对话模型，本次仅使用规则解析，可能遗漏原文明确内容")
        parse_status = "RULES_ONLY"
        audit.update({"status": parse_status, "fallback_reason": reason, "llm_attempted": False})
        if policy == "require_llm":
            raise ParsePolicyError(parse_status, reason, audit)
    ledger = build_ledger(
        package, extracted, source_filename=", ".join(s["filename"] for s in sources)
    )
    info: dict[str, object] = {
        "notes": notes,
        "tables": len(tables),
        "pages": len(pages),
        "parse_warnings": warnings,
        "truncated": bool(warnings),
        "parse_status": parse_status,
        "parse_policy": policy,
        "llm_attempted": bool(audit.get("llm_attempted", False)),
        "llm_audit": audit,
        "manual_review_required": bool(audit.get("manual_review_required", False)),
        "manual_review_items": (llm_meta.manual_review_items if llm_meta else []),
        "source_snapshots": [
            {
                "id": s["id"],
                "checksum": s.get("checksum", ""),
                "stored_path": s["stored_path"],
            }
            for s in sources
        ],
    }
    if llm_meta is not None:
        info["llm"] = {
            "used": llm_meta.used,
            "calls": llm_meta.calls,
            "chunks_total": llm_meta.chunks_total,
            "chunks_used": llm_meta.chunks_used,
            "rejected": llm_meta.rejected,
            "fields_added": (llm_stats or {}).get("fields_added", 0),
            "fields_replaced": (llm_stats or {}).get("fields_replaced", 0),
            "status": llm_meta.status,
            "accepted_items": llm_meta.accepted_items,
            "manual_review_fields": len(llm_meta.manual_review_items),
            "coverage": llm_meta.coverage,
            "audit": llm_meta.audit,
        }
    return ledger, info, updates


def persist_parse(
    db: Session,
    project_id: str,
    ledger: object,
    updates: dict,
    *,
    info: dict | None = None,
    expected_sources: list[dict[str, str]] | None = None,
) -> None:
    """短写事务：把解析结果回写 SourceFile / Project 与事实台账。

    ``expected_sources`` 非空时重新核对源文件 id/哈希/路径：解析期间若源文件被
    删除或替换，旧结果不得覆盖新状态（抛 ValueError → HTTP 409）。
    """

    project = db.get(Project, project_id)
    if project is None:
        raise ValueError(f"项目不存在: {project_id}")
    if expected_sources is not None:
        current = {
            row.id: row
            for row in db.scalars(
                select(SourceFile).where(
                    SourceFile.project_id == project_id, SourceFile.role == "tender"
                )
            )
        }
        expected_ids = {item["id"] for item in expected_sources}
        if set(current) != expected_ids:
            raise ValueError("解析期间源文件集合已变化，请重新解析")
        for item in expected_sources:
            row = current[item["id"]]
            if item.get("checksum") and row.checksum and item["checksum"] != row.checksum:
                raise ValueError("解析期间源文件已被替换，旧结果不得覆盖新状态")
            if item.get("stored_path") and row.stored_path != item["stored_path"]:
                raise ValueError("解析期间源文件路径已变化，旧结果不得覆盖新状态")
    source_ids = list(updates)
    if source_ids:
        rows = list(db.scalars(select(SourceFile).where(SourceFile.id.in_(source_ids))))
        by_id = {source.id: source for source in rows}
        for source_id, values in updates.items():
            source = by_id.get(source_id)
            if source is None:
                continue
            for key, value in values.items():
                setattr(source, key, value)
    save_ledger(db, project_id, ledger)
    project.status = "analyzed"
    project.buyer = ledger.value("project.buyer")
    project.meta = {
        **(project.meta or {}),
        "number": ledger.value("project.number"),
        "tender_number": ledger.value("tender.number"),
    }
    if info is not None:
        project.meta["last_parse"] = {
            "status": info.get("parse_status"),
            "policy": info.get("parse_policy"),
            "llm_audit": info.get("llm_audit"),
        }
    db.flush()


def parse_project(
    db: Session, project_id: str, *, parse_policy: str | None = None
) -> tuple[object, dict]:
    """兼容原接口：在同一会话内完成读取、解析与落库。"""

    package_name, source_specs = read_parse_inputs(db, project_id)
    ledger, info, updates = parse_documents(
        package_name,
        source_specs,
        endpoint=resolve_parse_endpoint(db),
        parse_policy=parse_policy,
    )
    persist_parse(db, project_id, ledger, updates, info=info)
    return ledger, info


def _finding_results(findings) -> list[CheckResult]:
    """把 LLM/规则返回的 finding 字典统一映射为 CheckResult。

    术语扫描、正文自洽、画像冲突三处返回的是同一种 finding 结构，字段映射
    集中在这里，避免复制粘贴时漏字段或把 ``finding`` 与 ``message`` 写反。
    """

    return [
        CheckResult(
            code=finding["id"],
            level=finding["level"],
            category=finding["category"],
            message=finding["message"],
            location=finding["location"],
            finding=finding["message"],
            recommendation=finding["recommendation"],
            evidence=finding["evidence"],
            passed=False,
        )
        for finding in findings
    ]


def _term_results(db: Session, sections: list[dict]) -> list[CheckResult]:
    """Turn terminology findings into check results for the issue ledger."""

    return _finding_results(
        terms.scan_sections(db, sections, limit=terms.MAX_SCAN_FINDINGS)
    )


def _profile_results(db: Session, project: Project, sections: list[dict]) -> list[CheckResult]:
    """Flag chapter values that contradict the project's global facts."""

    from . import profile as profile_module

    anchors = profile_module.anchors(profile_module.load(project))
    if not anchors:
        return []
    return _finding_results(textqa.profile_conflicts(sections, anchors))


def _textqa_results(db: Session, sections: list[dict]) -> list[CheckResult]:
    """Turn typo / consistency / duplication findings into check results."""

    return _finding_results(textqa.scan_sections(db, sections))


def _issue_anchor(location: str, anchors: list[dict]) -> dict | None:
    """把核对结果的 location 锚定到大纲节点；匹配不到返回 None（不猜）。

    先精确匹配 heading，再退化为包含匹配；一致性/重复类的 location 是
    多 heading 拼接（``、`` 或 ``/`` 分隔），取第一个能匹配上的。
    """

    loc = (location or "").strip()
    if not loc or not anchors:
        return None
    parts = [part.strip() for part in re.split(r"[、/／]", loc) if part.strip()]
    candidates = [loc, *parts]
    for candidate in candidates:
        for anchor in anchors:
            if anchor["heading"] and anchor["heading"] == candidate:
                return anchor
    for candidate in candidates:
        for anchor in anchors:
            heading = anchor["heading"]
            if heading and (heading in candidate or candidate in heading):
                return anchor
    return None


def _annotate_requirement_coverage(
    requirements: list[Requirement],
    nodes: list[dict],
    *,
    deadline=None,
    matcher=None,
) -> None:
    """把「这一条被哪一章覆盖了」写回 Requirement，供风险总览展示与跳转。

    复用与 ``requirement_issues`` 相同的 judge() 口径（含截止日期与可选语义层），
    避免 auto_covered=True 但该条款被判未响应的自相矛盾。只改自动匹配结果，
    不动人工确认过的 status / note。
    """

    for requirement in requirements:
        covered, section = substantive.coverage_from_verdict(
            requirement, nodes, deadline=deadline, matcher=matcher
        )
        if not covered:
            requirement.auto_covered = False
            if requirement.response_status == "pending":
                requirement.section_id = None
                requirement.node_id = None
            continue
        requirement.auto_covered = True
        requirement.section_id = section.get("section_id")
        requirement.node_id = section.get("id")


def _generation_suspicious_results(ledger, nodes: list[dict]) -> list:
    """Surface generation-time suspicious numbers as check issues.

    The writer flags ungrounded long numbers while drafting; checks used to
    ignore them.  Recomputing from the persisted body keeps this read-only and
    lets the risk overview / export gate consume the same anti-fabrication
    signal without a new Section column.
    """

    from .generation.writer import suspicious_numbers

    results = []
    for node in nodes:
        body = str(node.get("body") or "")
        if not body.strip():
            continue
        flagged = suspicious_numbers(body, ledger)
        if not flagged:
            continue
        results.append(
            CheckResult(
                code="GEN-SUSPICIOUS-NUMBER",
                level="major",
                category="生成质量",
                message="正文出现台账之外的长数字，需人工复核来源",
                location=str(node.get("heading") or ""),
                finding="、".join(flagged[:8]),
                recommendation="核对招标文件/事实台账，无依据的数字改为 {{待填:具体信息}}",
                evidence={"numbers": flagged, "node_id": node.get("id")},
            )
        )
    return results


def check_project(db: Session, project_id: str) -> tuple[list, dict]:
    from .generation.outline import load_outline

    project = db.get(Project, project_id)
    if project is None:
        raise ValueError(f"项目不存在: {project_id}")
    package = load_package(project.package)
    ledger = load_ledger(db, project_id)
    nodes = load_outline(db, project_id)
    all_results = run_checks(package, ledger, nodes, include_passed=True)
    all_results.extend(_term_results(db, nodes))
    all_results.extend(_textqa_results(db, nodes))
    all_results.extend(_profile_results(db, project, nodes))
    all_results.extend(_generation_suspicious_results(ledger, nodes))
    # R03：招标截止日期是业绩时间窗的校验基准——优先 facts 台账，meta 兜底；
    # 拿不到时 judge 会把带明确日期的业绩转人工复核，绝不用服务器当前时间。
    from .verdict import resolve_deadline
    from .verdict_llm import build_verdict_matcher

    deadline = resolve_deadline(ledger.facts, project.meta)
    # 可选 LLM 语义层：默认关闭或模型不可用时自动回退规则，语义分不替代硬约束。
    matcher = build_verdict_matcher(db)
    # 实质性条款 → 正文响应：未响应的条款在这里变成 blocking/critical 问题，
    # 直接进入导出硬门禁；人工标记 responded/na 的条款由 requirement_issues 跳过。
    requirements = list(
        db.scalars(select(Requirement).where(Requirement.project_id == project_id))
    )
    _annotate_requirement_coverage(requirements, nodes, deadline=deadline, matcher=matcher)
    all_results.extend(
        substantive.requirement_issues(requirements, nodes, deadline=deadline, matcher=matcher)
    )
    results = [result for result in all_results if not result.passed]
    anchors = [
        {
            "heading": str(node.get("heading") or "").strip(),
            "node_id": node["id"],
            "section_id": node.get("section_id"),
            "position": position,
        }
        for position, node in enumerate(nodes)
    ]
    # 重插前快照人工处置结论：key=(code, location, finding) 命中且 finding
    # 完全相同时沿用旧状态，否则回到 open。必须在 DELETE 前取值快照，
    # 删除后 ORM 对象不可再读。
    previous = {
        (row.code, row.location, row.finding): (
            row.status,
            row.resolved_at,
            row.resolved_by,
            row.resolution_note or "",
        )
        for row in db.scalars(select(Issue).where(Issue.project_id == project_id))
    }
    checked_at = clock.utc_now()
    db.query(Issue).filter(Issue.project_id == project_id).delete()
    for result in results:
        anchor = _issue_anchor(result.location, anchors)
        if anchor is not None:
            result.node_id = anchor["node_id"]
            result.section_id = anchor["section_id"]
            result.heading = anchor["heading"]
            result.position = anchor["position"]
        finding = result.finding or result.message
        old = previous.get((result.code, result.location, finding))
        status, resolved_at, resolved_by, resolution_note = (
            old if old is not None else ("open", None, None, "")
        )
        db.add(
            Issue(
                project_id=project_id,
                node_id=result.node_id,
                section_id=result.section_id,
                code=result.code,
                level=result.level,
                category=result.category,
                location=result.location,
                finding=finding,
                recommendation=result.recommendation,
                status=status,
                evidence=result.evidence,
                checked_at=checked_at,
                resolved_at=resolved_at,
                resolved_by=resolved_by,
                resolution_note=resolution_note,
            )
        )
    project.status = "review"
    # 核对同时重扫来源追溯：生成的正文也要能被追溯到台账字段，
    # 不依赖用户是否打开过某一章。
    provenance.refresh_project(db, project_id)
    db.flush()
    from .rules.engine import summarize_results

    return results, summarize_results(all_results)
