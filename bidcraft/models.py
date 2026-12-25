from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
    select,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from .clock import utc_now


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def new_id() -> str:
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    pass


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    package: Mapped[str] = mapped_column(String(80), default="weakcurrent-cabling")
    owner_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(24), default="intake")
    buyer: Mapped[str] = mapped_column(String(255), default="")
    meta: Mapped[dict] = mapped_column(JSON, default=dict)
    # R23 项目模板库：设为模板后全员可浏览并从模板创建新项目。
    is_template: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    files: Mapped[list[SourceFile]] = relationship(back_populates="project")
    facts: Mapped[list[Fact]] = relationship(back_populates="project")


class SourceFile(Base):
    __tablename__ = "source_files"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    role: Mapped[str] = mapped_column(String(20), default="tender")
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    stored_path: Mapped[str] = mapped_column(String(500), nullable=False)
    size: Mapped[int] = mapped_column(Integer, default=0)
    mime: Mapped[str] = mapped_column(String(120), default="")
    checksum: Mapped[str] = mapped_column(String(64), default="")
    page_count: Mapped[int] = mapped_column(Integer, default=0)
    text_content: Mapped[str | None] = mapped_column(Text, nullable=True)
    parse_state: Mapped[str] = mapped_column(String(20), default="pending")
    parse_note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    project: Mapped[Project] = relationship(back_populates="files")


class Fact(Base):
    """One row of the project fact ledger (C1 schema, flattened for querying)."""

    __tablename__ = "facts"
    __table_args__ = (UniqueConstraint("project_id", "key", name="uq_fact_project_key"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    key: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    label: Mapped[str] = mapped_column(String(120), default="")
    value: Mapped[str] = mapped_column(Text, default="")
    unit: Mapped[str] = mapped_column(String(40), default="")
    # extracted | confirmed | manual | missing | conflict
    status: Mapped[str] = mapped_column(String(20), default="extracted")
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    required: Mapped[bool] = mapped_column(Boolean, default=False)
    source_file_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    source_page: Mapped[int] = mapped_column(Integer, default=0)
    source_quote: Mapped[str] = mapped_column(Text, default="")
    # 来源口径：tender_extract=招标文件原文；user_supplied=招标文件确实缺失时由
    # 编制人补充。user_supplied 不写 source_*，绝不把用户补充伪装成招标原文。
    # 历史行 NULL 一律按 tender_extract 解释，迁移不回填、不伪造来源。
    provenance_kind: Mapped[str | None] = mapped_column(
        String(24),
        nullable=True,
        comment="事实来源类型：tender_extract / user_supplied（历史 NULL 视为招标文件原文）",
    )
    supplier_note: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        default="",
        comment="编制人补充说明；仅 user_supplied 必填，历史 NULL 视为空说明",
    )
    #: 字段级证据（v0.35.5 PR#30 加固）：来源文件/哈希/分片/页码/引文/校验结果；
    #: 历史行 NULL 按空对象读取，不伪造来源。
    evidence: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=dict)
    # 人工确认治理：只有 confirmed/manual 才由服务端盖章；重解析默认保留原确认，
    # 取值/单位被改写时清空这两个字段并让引用章节退回复核。
    confirmed_by: Mapped[str | None] = mapped_column(
        String(80), nullable=True, comment="人工确认人（服务端盖章，不接受客户端传入）"
    )
    confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="人工确认时间（naive UTC，服务端盖章）"
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    project: Mapped[Project] = relationship(back_populates="facts")


class FactCitation(Base):
    """正文引用某条事实取值的记录（来源追溯的基础数据）。

    ``value`` 是扫描时正文里出现的取值。台账字段被改写后，``value`` 与当前
    ``Fact.value`` 不一致即视为 stale：正文还写着旧值，所在章节提示「需复核」。
    判定只认「正文里出现了台账里的这个值」，不做语义推断。
    """

    __tablename__ = "fact_citations"
    __table_args__ = (UniqueConstraint("node_id", "fact_key", name="uq_citation_node_fact"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    node_id: Mapped[str] = mapped_column(ForeignKey("outline_nodes.id"), index=True)
    fact_key: Mapped[str] = mapped_column(String(120), index=True)
    value: Mapped[str] = mapped_column(Text, default="")
    occurrences: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Material(Base):
    __tablename__ = "materials"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    spec: Mapped[str] = mapped_column(String(255), default="")
    unit: Mapped[str] = mapped_column(String(40), default="")
    qty: Mapped[float | None] = mapped_column(Float, nullable=True)
    note: Mapped[str] = mapped_column(Text, default="")
    source_quote: Mapped[str] = mapped_column(Text, default="")
    evidence: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=dict)


class BidPackage(Base):
    """One 标段/包件 (bid package) of a project.

    The material ledger (``Material``) stays shared at project level; only BOQ
    snapshots are separated per package, so each package may carry its own
    uploaded 工程量清单 and response workbook.
    """

    __tablename__ = "bid_packages"
    __table_args__ = (
        UniqueConstraint("project_id", "name", name="uq_bid_package_project_name"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    number: Mapped[str] = mapped_column(String(40), default="")
    position: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class BoqSnapshot(Base):
    """One imported 工程量清单 workbook per project/package (replaced on re-upload).

    Stores the parsed BOQ rows only; alignment against the material ledger is
    recomputed from the live ``materials`` rows on every request, because a
    tender reparse rebuilds those rows. ``package_id`` is NULL for projects
    that never enabled bid packages (legacy single-snapshot semantics).
    """

    __tablename__ = "boq_snapshots"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    package_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    source_file_id: Mapped[str] = mapped_column(String(36), default="")
    filename: Mapped[str] = mapped_column(String(255), default="")
    sheet: Mapped[str] = mapped_column(String(255), default="")
    header_row: Mapped[int] = mapped_column(Integer, default=0)
    items: Mapped[list] = mapped_column(JSON, default=list)
    warnings: Mapped[list] = mapped_column(JSON, default=list)
    ignored: Mapped[list] = mapped_column(JSON, default=list)
    # User-entered unit prices keyed by ``sheet!row``; never generated by the app.
    prices: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class BoqQuoteVersion(Base):
    """A named snapshot of one package's entered unit prices and quote summary.

    Versions are immutable history: restoring one copies its ``prices`` back
    onto the active :class:`BoqSnapshot` of the same package. ``package_id`` is
    NULL for projects that never enabled bid packages.
    """

    __tablename__ = "boq_quote_versions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    package_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    note: Mapped[str] = mapped_column(String(200), default="")
    prices: Mapped[dict] = mapped_column(JSON, default=dict)
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    # 不可变计算依据（单价已在 prices，这里存数量/税率/币种/汇率/系数/舍入位）：
    # save_version 时冻结，供审计与复算，避免"只存结果不存依据"。
    basis: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    status: Mapped[str] = mapped_column(
        String(16), default="draft", server_default="draft"
    )
    submit_note: Mapped[str] = mapped_column(String(200), default="", server_default="")
    submitted_by: Mapped[str] = mapped_column(String(80), default="", server_default="")
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    review_note: Mapped[str] = mapped_column(String(200), default="", server_default="")
    reviewed_by: Mapped[str] = mapped_column(String(80), default="", server_default="")
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # R18 多级审批记录：[{stage, user_id, name, decision, note, at}]，逐级 append；
    # 空链（单级负责人审批）时保持 []。重新提交会清空以重启审批链。
    approvals: Mapped[list] = mapped_column(JSON, default=list)


class Qualification(Base):
    """投标资质/业绩台账（owner 私有）。

    证书本身不联网核验；用户在此登记结构化信息，并把官方查询截图/证书扫描件
    作为证据附件留档。``evidence`` 元素形如
    ``{filename, path, size, mime, uploaded_at}``，文件落在
    ``<home>/qualifications/<user_id>/``。
    """

    __tablename__ = "qualifications"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    # license | safety | person | performance | credit | other
    kind: Mapped[str] = mapped_column(String(20), default="other")
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    holder: Mapped[str] = mapped_column(String(120), default="")
    cert_no: Mapped[str] = mapped_column(String(80), default="")
    issuer: Mapped[str] = mapped_column(String(120), default="")
    valid_from: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    valid_to: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 企业共享：非 NULL 时该资产在企业内共享；NULL = owner 私有（向后兼容）。
    enterprise_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    note: Mapped[str] = mapped_column(String(500), default="")
    evidence: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class Personnel(Base):
    """投标人员台账（owner 私有）。

    与 ``Qualification`` 分离：人员需要职务、注册专业、社保缴纳月份与在建
    锁定状态，便于资格自查与素材元数据登记时引用。
    """

    __tablename__ = "personnel"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    title: Mapped[str] = mapped_column(String(80), default="")
    specialty: Mapped[str] = mapped_column(String(80), default="")
    cert_name: Mapped[str] = mapped_column(String(120), default="")
    cert_no: Mapped[str] = mapped_column(String(80), default="")
    issuer: Mapped[str] = mapped_column(String(120), default="")
    valid_from: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    valid_to: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    social_months: Mapped[int] = mapped_column(Integer, default=0)
    locked: Mapped[bool] = mapped_column(Boolean, default=False)
    # 企业共享：非 NULL 时该人员在企业内共享；NULL = owner 私有（向后兼容）。
    enterprise_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    note: Mapped[str] = mapped_column(String(200), default="")
    evidence: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class QuotaItem(Base):
    """Enterprise quota entry (企业定额) maintained by a super administrator.

    The application never invents prices: a BOQ row only receives a unit price
    that an administrator entered here (or that the user typed on the row).
    """

    __tablename__ = "quota_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    spec: Mapped[str] = mapped_column(String(200), default="")
    unit: Mapped[str] = mapped_column(String(20), default="")
    unit_price: Mapped[float] = mapped_column(Float, default=0.0)
    category: Mapped[str] = mapped_column(String(40), default="")
    note: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class TermItem(Base):
    """Enterprise terminology entry (企业术语库) maintained by a super admin.

    ``kind="forbidden"`` marks a 禁用词 that must not appear in the response
    body; ``kind="replace"`` records the preferred wording for ``source`` so
    the checker can flag bodies that still use the old term without the new
    one. Only enabled rows participate in checking.
    """

    __tablename__ = "term_items"
    __table_args__ = (UniqueConstraint("kind", "source", name="uq_term_kind_source"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    # replace | forbidden
    kind: Mapped[str] = mapped_column(String(12), nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    target: Mapped[str] = mapped_column(String(120), default="")
    note: Mapped[str] = mapped_column(String(200), default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class Parameter(Base):
    __tablename__ = "parameters"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    value: Mapped[str] = mapped_column(String(255), default="")
    unit: Mapped[str] = mapped_column(String(40), default="")
    requirement: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[str] = mapped_column(String(80), default="")
    mandatory: Mapped[bool] = mapped_column(Boolean, default=True)
    source_quote: Mapped[str] = mapped_column(Text, default="")
    evidence: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=dict)


class ScoringItem(Base):
    __tablename__ = "scoring_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    criteria: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[str] = mapped_column(String(80), default="")
    section_hint: Mapped[str] = mapped_column(String(255), default="")
    source_quote: Mapped[str] = mapped_column(Text, default="")
    evidence: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=dict)
    # R39 得分回填：本项目（或对标中标人）在该评分项的实际得分与备注。
    actual_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    actual_bidder: Mapped[str] = mapped_column(String(80), default="")
    score_note: Mapped[str] = mapped_column(String(200), default="")


class Requirement(Base):
    __tablename__ = "requirements"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    kind: Mapped[str] = mapped_column(String(40), default="substantive")
    text: Mapped[str] = mapped_column(Text, nullable=False)
    mandatory: Mapped[bool] = mapped_column(Boolean, default=True)
    source_quote: Mapped[str] = mapped_column(Text, default="")
    # ★/▲ 实质性标记：保留原文符号，供风险总览按最高优先级呈现。
    marker: Mapped[str] = mapped_column(String(8), default="")
    # L1 条款提取证据：原文页码与条款编号（招标文件里的物理位置，供举证定位）。
    page: Mapped[int] = mapped_column(Integer, default=0)
    clause_no: Mapped[str] = mapped_column(String(40), default="")
    # 人工确认的响应状态：pending（未确认）/ responded（已响应）/ na（不适用）。
    response_status: Mapped[str] = mapped_column(String(16), default="pending")
    response_note: Mapped[str] = mapped_column(Text, default="")
    responded_by: Mapped[str | None] = mapped_column(String(80), nullable=True)
    responded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 人工确认时快照「原始自动判定结果」：人员/时间/原因见上三列，这里存判定本身，
    # 使「谁、何时、基于什么判定、为何确认」可被完整追溯。
    response_verdict: Mapped[str] = mapped_column(String(16), default="")
    response_verdict_label: Mapped[str] = mapped_column(String(32), default="")
    response_verdict_reason: Mapped[str] = mapped_column(Text, default="")
    # 自动匹配到的正文章节（section_id 对应 Section 行，node_id 对应大纲节点，供跳转）。
    section_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    node_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    auto_covered: Mapped[bool] = mapped_column(Boolean, default=False)
    evidence: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=dict)


class Risk(Base):
    __tablename__ = "risks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    level: Mapped[str] = mapped_column(String(20), default="major")
    text: Mapped[str] = mapped_column(Text, nullable=False)
    source_quote: Mapped[str] = mapped_column(Text, default="")
    evidence: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=dict)


class OutlineNode(Base):
    __tablename__ = "outline_nodes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    parent_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    heading: Mapped[str] = mapped_column(String(255), nullable=False)
    intent: Mapped[str] = mapped_column(Text, default="")
    target_words: Mapped[int] = mapped_column(Integer, default=1200)
    needs: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Section(Base):
    __tablename__ = "sections"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    node_id: Mapped[str] = mapped_column(ForeignKey("outline_nodes.id"), index=True)
    body: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="pending")
    words: Mapped[int] = mapped_column(Integer, default=0)
    # Optimistic concurrency token, bumped on every manual chapter save.
    revision: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    # 章节复核流转：draft → review → confirmed → locked。
    # 投标团队的人工检查点，不追求可配置流程；已确认/锁定后正文不可改，导出只认已确认。
    review_status: Mapped[str] = mapped_column(String(16), default="draft")
    review_note: Mapped[str] = mapped_column(Text, default="")
    review_requested_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    review_requested_by: Mapped[str | None] = mapped_column(String(80), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    confirmed_by: Mapped[str | None] = mapped_column(String(80), nullable=True)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    locked_by: Mapped[str | None] = mapped_column(String(80), nullable=True)


class ChapterPlan(Base):
    """章节规划版本：绑定真实大纲节点，可校验、可确认、可复用。

    每次生成/更新都追加新版本，不覆盖旧版本；所有引用（评分项、事实、知识、
    章节）必须是本项目中真实存在的行，校验时不符合的引用会被剔除并记入
    ``validation_errors``，绝不把编造的 ID 带入正文生成。
    """

    __tablename__ = "chapter_plans"
    __table_args__ = (
        UniqueConstraint(
            "project_id", "node_id", "version", name="uq_chapter_plan_project_node_version"
        ),
        Index("ix_chapter_plans_project_node_status", "project_id", "node_id", "status"),
        Index("ix_chapter_plans_project_package", "project_id", "package_id"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_id, comment="规划记录 ID"
    )
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id"), index=True, comment="所属项目 ID"
    )
    node_id: Mapped[str] = mapped_column(
        ForeignKey("outline_nodes.id"), index=True, comment="绑定的大纲节点 ID"
    )
    package_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, comment="标段/包件 ID（空表示项目级通用）"
    )
    version: Mapped[int] = mapped_column(Integer, default=1, comment="同章节内的规划版本号")
    status: Mapped[str] = mapped_column(
        String(24), default="DRAFT", index=True, comment="规划状态（状态机见 generation/chapter_plan.py）"
    )
    objective: Mapped[str] = mapped_column(Text, default="", comment="本章写作目标")
    raw_response: Mapped[str] = mapped_column(
        Text, default="", comment="模型原始返回或确定性回退说明"
    )
    model_id: Mapped[str] = mapped_column(
        String(120), default="", comment="生成该规划的模型名或回退标识"
    )
    prompt_version: Mapped[str] = mapped_column(
        String(40), default="", comment="生成该规划所用的提示词版本"
    )
    user_instruction: Mapped[str] = mapped_column(
        Text, default="", comment="用户针对本章的补充写作指令"
    )
    created_by: Mapped[str] = mapped_column(
        String(80), default="", comment="规划创建人"
    )
    confirmed_by: Mapped[str | None] = mapped_column(
        String(80), nullable=True, comment="规划确认人"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, comment="创建时间（naive UTC）"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, comment="最近更新时间（naive UTC）"
    )
    confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="确认时间（naive UTC）"
    )
    used_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="最近一次用于正文生成的时间（naive UTC）"
    )
    score_points: Mapped[list] = mapped_column(
        JSON, default=list, comment="本章覆盖的评分项（含真实评分项 ID）"
    )
    requirements: Mapped[list] = mapped_column(
        JSON, default=list, comment="本章响应的招标要求（含真实需求 ID）"
    )
    conditions: Mapped[list] = mapped_column(JSON, default=list, comment="本章必须满足的前提条件")
    challenges: Mapped[list] = mapped_column(JSON, default=list, comment="本章的写作难点与风险")
    strategy: Mapped[list] = mapped_column(JSON, default=list, comment="写作策略（注入正文提示词）")
    measures: Mapped[list] = mapped_column(JSON, default=list, comment="具体落实措施")
    knowledge_refs: Mapped[list] = mapped_column(
        JSON, default=list, comment="引用的知识条目（含真实知识 ID）"
    )
    fact_refs: Mapped[list] = mapped_column(
        JSON, default=list, comment="引用的事实台账条目（含真实事实 ID）"
    )
    planned_tables: Mapped[list] = mapped_column(JSON, default=list, comment="计划使用的表格")
    planned_diagrams: Mapped[list] = mapped_column(JSON, default=list, comment="计划使用的图示")
    forbidden_assumptions: Mapped[list] = mapped_column(
        JSON, default=list, comment="本章禁止作出的假设"
    )
    quality_criteria: Mapped[list] = mapped_column(JSON, default=list, comment="本章质量验收口径")
    user_adjustments: Mapped[list] = mapped_column(
        JSON, default=list, comment="用户手工调整记录"
    )
    validation_errors: Mapped[list] = mapped_column(
        JSON, default=list, comment="校验发现并已修复的问题（中文）"
    )


class Issue(Base):
    __tablename__ = "issues"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    section_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    #: 锚定到的大纲节点（OutlineNode.id）；location 匹配不到时留空。
    node_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    code: Mapped[str] = mapped_column(String(40), default="")
    level: Mapped[str] = mapped_column(String(16), default="major")
    category: Mapped[str] = mapped_column(String(80), default="")
    location: Mapped[str] = mapped_column(String(255), default="")
    finding: Mapped[str] = mapped_column(Text, default="")
    recommendation: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="open")
    evidence: Mapped[dict] = mapped_column(JSON, default=dict)
    #: 最近一次核对时间（naive UTC 落库，序列化见 clock.iso_beijing）。
    checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    #: 人工处置时间/处置人/备注；status=open 时三者清空。
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    resolved_by: Mapped[str | None] = mapped_column(String(80), nullable=True)
    resolution_note: Mapped[str] = mapped_column(Text, default="")


class Delivery(Base):
    __tablename__ = "deliveries"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    file_format: Mapped[str] = mapped_column(String(12), default="docx")
    file_path: Mapped[str] = mapped_column(String(500), default="")
    status: Mapped[str] = mapped_column(String(24), default="queued")
    meta: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Job(Base):
    __tablename__ = "jobs"
    # 队列扫描/背压查询的热路径：单列 status 供计数与过滤，(status, priority,
    # created_at) 复合索引供 worker 按优先级顺序认领（与 position() 的排序一致）。
    __table_args__ = (
        Index("ix_jobs_status_priority_created", "status", "priority", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    progress: Mapped[int] = mapped_column(Integer, default=0)
    message: Mapped[str] = mapped_column(Text, default="")
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    #: 归一化归属人（背压检查用）。与 payload['owner_id'] 保持一致但带索引；
    #: 由下面的 before_insert/before_update 事件自动派生，老调用方无需改动。
    owner_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    #: 排队优先级：数值越小越先执行（VIP 主账号/子账号=0，普通=1）。
    priority: Mapped[int] = mapped_column(Integer, default=1)
    # DB 驱动队列：Job 行本身就是排队凭据，Worker 用条件 UPDATE 原子认领。
    # attempts 在每次认领时 +1；租约过期/进程崩溃由 reaper 重新排队，超过 max_attempts 才失败。
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    worker_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    # fencing token：每次认领刷新。worker 的关键写操作必须校验当前令牌，
    # 租约过期/被回收后旧 worker 令牌失效，写操作与心跳都会被拒（至少一次执行）。
    claim_token: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # Stage 3: DB 层的退款认领标记，跨进程/跨线程条件 UPDATE 的唯一凭据。
    # payload['refunded'] 只作向后兼容的日志标记，不再作为幂等真相。
    refund_claimed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


@event.listens_for(Job, "before_insert")
@event.listens_for(Job, "before_update")
def _job_owner_from_payload(mapper, connection, target: Job) -> None:
    """Derive the indexed owner column from payload without touching callers.

    Mirroring the owner into a real column lets ``check_backpressure`` use an
    index (PostgreSQL stores ``payload`` as JSON, not JSONB, so a JSON filter
    cannot use one).  An explicitly supplied column value always wins.  Older
    creation sites only stored ``user_id`` (or nothing but ``project_id``), so
    fall back through those before giving up — otherwise per-user backpressure
    silently sees no owner.
    """

    if target.owner_id:
        return
    payload = target.payload
    owner = ""
    if isinstance(payload, dict):
        owner = payload.get("owner_id") or payload.get("user_id") or ""
    if not owner and target.project_id:
        owner = (
            connection.execute(
                select(Project.__table__.c.owner_id).where(
                    Project.__table__.c.id == target.project_id
                )
            ).scalar()
            or ""
        )
    if owner:
        target.owner_id = str(owner)


class JobEvent(Base):
    """Append-only progress event for a background job.

    ``id`` doubles as the SSE event id. Events are persisted so a browser can
    reconnect with ``Last-Event-ID`` and replay only what it missed.
    """

    __tablename__ = "job_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class PendingCharge(Base):
    """Durable marker for a credit debit whose generation has not settled yet.

    The row is written in the **same transaction** as the debit, so a crash can
    never leave a charge without a recoverable record.  ``status`` moves
    ``pending → cleared`` (chapter written, no refund due) or
    ``pending → refunded`` (operation aborted / reconciled).  A process that
    dies in between leaves the row ``pending``; ``reconcile_pending_charges``
    refunds rows whose ``updated_at`` (charge-scoped heartbeat) is older than
    its TTL at startup or on demand.  ``sections_at_charge`` is the persisted
    section count at debit time, so the reconciler only refunds chapters
    written *after* the charge.

    No foreign keys: this is a short-lived bookkeeping row and must not break
    account deletion or the append-only credit ledger on PostgreSQL.
    """

    __tablename__ = "pending_charges"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    #: 实际付款账号（子账号的 charge 计入主账号）；子账号被删除后仍能定位退款对象。
    billing_account_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    project_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    credits: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    chapters: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    #: 扣费瞬间该项目已落库的章节数（baseline）。对账时只退 baseline 之后新增章节
    #: 对应的点数，避免把扣费前就存在的章节误算成"已完成工作"。
    sections_at_charge: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    note: Mapped[str] = mapped_column(Text, default="")
    refunded_credits: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class GenerationLease(Base):
    """DB-level mutual exclusion for paid document generation.

    One row per project.  A second generation request cannot acquire the row
    while an existing lease is live, so only one request can charge/write at a
    time.  An expired lease is reclaimable after a crash; the owner refreshes
    ``heartbeat_at``/``expires_at`` while work is in progress.  No FK: this is a
    short-lived coordination row and must not break account deletion.
    """

    __tablename__ = "generation_leases"

    project_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    token: Mapped[str] = mapped_column(String(36), nullable=False)
    job_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    owner_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    acquired_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)


class AppSetting(Base):
    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(120), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    username: Mapped[str] = mapped_column(String(80), unique=True, index=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(120), default="")
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    # super_admin | manager | viewer
    role: Mapped[str] = mapped_column(String(20), default="viewer")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    credits: Mapped[int] = mapped_column(Integer, default=0)
    is_external: Mapped[bool] = mapped_column(Boolean, default=False)
    #: VIP 到期时间（naive UTC）；None 或已过期表示非 VIP。
    vip_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    #: 子账号指向主账号 id；主账号为 None。子账号消费计入主账号。
    parent_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    #: 注销冷静期：申请后到期前可撤销，到期由 purge 任务真正删除。
    deletion_requested_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    deletion_due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    #: 同意条款的版本与时间（注册时留痕，便于合规举证）。
    terms_version: Mapped[str] = mapped_column(String(20), default="")
    terms_accepted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    wechat_openid: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    wechat_unionid: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    wechat_nickname: Mapped[str] = mapped_column(String(120), default="")
    avatar_url: Mapped[str] = mapped_column(String(500), default="")
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class AuthSession(Base):
    __tablename__ = "auth_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    user_agent: Mapped[str] = mapped_column(String(255), default="")
    ip: Mapped[str] = mapped_column(String(64), default="")
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)


class LoginRateLimit(Base):
    """Persisted failed-login counter so throttling survives process restarts.

    ``hits`` counts failures inside one fixed window starting at
    ``window_start``; a successful login deletes the row and expired rows are
    purged on every login attempt.
    """

    __tablename__ = "login_rate_limits"

    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    hits: Mapped[int] = mapped_column(Integer, default=0)
    window_start: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ModelConfig(Base):
    """Admin-managed model endpoint. API keys are encrypted at rest."""

    __tablename__ = "model_configs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    # chat | image | embedding | rerank
    kind: Mapped[str] = mapped_column(String(20), default="chat")
    # openai | ollama | custom
    provider: Mapped[str] = mapped_column(String(20), default="openai")
    base_url: Mapped[str] = mapped_column(String(500), default="")
    model: Mapped[str] = mapped_column(String(200), default="")
    api_key_enc: Mapped[str] = mapped_column(Text, default="")
    temperature: Mapped[float] = mapped_column(Float, default=0.4)
    max_tokens: Mapped[int] = mapped_column(Integer, default=4000)
    options: Mapped[dict] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    last_test_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_test_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    last_test_message: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class KnowledgeBase(Base):
    """Local document index or third-party retrieval endpoint."""

    __tablename__ = "knowledge_bases"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    # local | api
    kind: Mapped[str] = mapped_column(String(20), default="local")
    # local | generic | dify | ragflow
    provider: Mapped[str] = mapped_column(String(20), default="local")
    location: Mapped[str] = mapped_column(String(1000), default="")
    api_key_enc: Mapped[str] = mapped_column(Text, default="")
    dataset_id: Mapped[str] = mapped_column(String(255), default="")
    options: Mapped[dict] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    chunk_count: Mapped[int] = mapped_column(Integer, default=0)
    indexed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_test_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_test_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    last_test_message: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class UserDoc(Base):
    """A file uploaded by a regular user into their personal knowledge base."""

    __tablename__ = "user_docs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    kb_id: Mapped[str | None] = mapped_column(
        ForeignKey("knowledge_bases.id"), nullable=True
    )
    filename: Mapped[str] = mapped_column(String(255), default="")
    stored_path: Mapped[str] = mapped_column(String(1000), default="")
    size: Mapped[int] = mapped_column(Integer, default=0)
    mime: Mapped[str] = mapped_column(String(120), default="")
    #: ready | indexing | failed
    status: Mapped[str] = mapped_column(String(16), default="ready")
    error: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class KbChunk(Base):
    __tablename__ = "kb_chunks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    kb_id: Mapped[str] = mapped_column(ForeignKey("knowledge_bases.id"), index=True)
    source: Mapped[str] = mapped_column(String(500), default="")
    ordinal: Mapped[int] = mapped_column(Integer, default=0)
    text: Mapped[str] = mapped_column(Text, default="")
    tokens: Mapped[str] = mapped_column(Text, default="")
    # Semantic vector cache: vectors only count when ``embed_key`` matches the
    # currently resolved endpoint (``config_id:model_name``).
    embedding: Mapped[list | None] = mapped_column(JSON, nullable=True)
    embed_key: Mapped[str] = mapped_column(String(200), default="")
    embed_dim: Mapped[int] = mapped_column(Integer, default=0)
    # 文档级溯源：document_id/page_no/heading/chunk_index/hash 均可空，兼容旧块。
    document_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    page_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    heading: Mapped[str] = mapped_column(String(300), default="")
    chunk_index: Mapped[int] = mapped_column(Integer, default=0)
    hash: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Plugin(Base):
    """外部 MCP server（stdio 子进程或 HTTP 端点），由超管配置后聚合进 MCP 服务。

    ``tool_allowlist`` 为空表示允许该插件的全部工具；非空时只有列出的工具会
    出现在聚合的 ``tools/list`` 中，也不可被调用。插件不会自动安装或常驻：
    每次工具调用都会启动/握手/结束。
    """

    __tablename__ = "plugins"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(60), unique=True, nullable=False, index=True)
    # stdio | http
    transport: Mapped[str] = mapped_column(String(10), default="stdio")
    command: Mapped[str] = mapped_column(String(500), default="")
    args: Mapped[list] = mapped_column(JSON, default=list)
    env: Mapped[dict] = mapped_column(JSON, default=dict)
    url: Mapped[str] = mapped_column(String(500), default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    tool_allowlist: Mapped[list] = mapped_column(JSON, default=list)
    #: 轻量沙箱参数：stdio 子进程的地址空间上限（MB）与 CPU 时间上限（秒）。
    mem_limit_mb: Mapped[int] = mapped_column(Integer, default=512)
    cpu_seconds: Mapped[int] = mapped_column(Integer, default=10)
    #: 作用域：global=全局；owner=仅归属用户与超管可见/可调用。
    scope: Mapped[str] = mapped_column(String(10), default="global")
    owner_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    #: HTTP 插件是否允许访问本机/私网地址（超管显式开启，默认关闭）。
    allow_private_net: Mapped[bool] = mapped_column(Boolean, default=False)
    last_test_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_test_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    last_test_message: Mapped[str] = mapped_column(Text, default="")
    fail_streak: Mapped[int] = mapped_column(Integer, default=0)
    auto_disabled: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class WechatConfig(Base):
    """管理端微信开放平台配置（单行，id 固定 default）。"""

    __tablename__ = "wechat_config"

    id: Mapped[str] = mapped_column(String(20), primary_key=True, default="default")
    app_id: Mapped[str] = mapped_column(String(120), default="")
    app_secret_enc: Mapped[str] = mapped_column(Text, default="")
    redirect_uri: Mapped[str] = mapped_column(String(500), default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    mock: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class CreditTransaction(Base):
    __tablename__ = "credit_transactions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    balance_after: Mapped[int] = mapped_column(Integer, default=0)
    # signup | recharge | redeem | consume | refund | admin
    kind: Mapped[str] = mapped_column(String(20), default="recharge")
    note: Mapped[str] = mapped_column(String(500), default="")
    ref_type: Mapped[str] = mapped_column(String(40), default="")
    ref_id: Mapped[str] = mapped_column(String(80), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class RechargeOrder(Base):
    __tablename__ = "recharge_orders"
    # 非空交易号全局唯一：空串表示尚未回写支付交易号，允许多个待支付订单共存；
    # 一旦微信支付回写真实 transaction_id，数据库层禁止两个订单复用同一交易号。
    __table_args__ = (
        Index(
            "uq_recharge_orders_transaction_id_nonempty",
            "transaction_id",
            unique=True,
            sqlite_where=text("transaction_id != ''"),
            postgresql_where=text("transaction_id != ''"),
            info={"comment": "非空交易号唯一：空串代表未支付订单，不参与唯一约束"},
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    out_trade_no: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    credits: Mapped[int] = mapped_column(Integer, nullable=False)
    # pending | paid | closed | expired
    status: Mapped[str] = mapped_column(String(16), default="pending")
    # wechat | redeem | admin | mock
    provider: Mapped[str] = mapped_column(String(16), default="wechat")
    package_id: Mapped[str] = mapped_column(String(80), default="")
    code_url: Mapped[str] = mapped_column(Text, default="")
    transaction_id: Mapped[str] = mapped_column(String(80), default="")
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    meta: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class RedeemCode(Base):
    __tablename__ = "redeem_codes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    code: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    credits: Mapped[int] = mapped_column(Integer, nullable=False)
    amount_cents: Mapped[int] = mapped_column(Integer, default=0)
    # unused | used | disabled
    status: Mapped[str] = mapped_column(String(16), default="unused")
    batch: Mapped[str] = mapped_column(String(60), default="")
    created_by: Mapped[str] = mapped_column(String(36), default="")
    used_by: Mapped[str] = mapped_column(String(36), default="")
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ProjectMember(Base):
    """Per-project membership grant; the owner is ``Project.owner_id``."""

    __tablename__ = "project_members"
    __table_args__ = (UniqueConstraint("project_id", "user_id", name="uq_project_member"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    # editor | viewer
    role: Mapped[str] = mapped_column(String(20), default="viewer")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class AuditLog(Base):
    """Append-only record of successful project/administration actions."""

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    user_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    username: Mapped[str] = mapped_column(String(80), default="")
    display_name: Mapped[str] = mapped_column(String(120), default="")
    action: Mapped[str] = mapped_column(String(64), default="")
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class ImageAsset(Base):
    """Generated chapter illustration, stored inside the project directory."""

    __tablename__ = "image_assets"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    node_id: Mapped[str] = mapped_column(String(36), default="", index=True)
    label: Mapped[str] = mapped_column(String(255), default="")
    prompt: Mapped[str] = mapped_column(Text, default="")
    # ready | failed
    status: Mapped[str] = mapped_column(String(16), default="ready")
    file_path: Mapped[str] = mapped_column(String(500), default="")
    filename: Mapped[str] = mapped_column(String(255), default="")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    provider: Mapped[str] = mapped_column(String(40), default="")
    model: Mapped[str] = mapped_column(String(200), default="")
    last_error: Mapped[str] = mapped_column(Text, default="")
    options: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class InvoiceRequest(Base):
    """开票申请：用户提交抬头与金额，管理员开具后上传发票文件。"""

    __tablename__ = "invoice_requests"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    tax_no: Mapped[str] = mapped_column(String(80), default="")
    email: Mapped[str] = mapped_column(String(200), default="")
    amount_cents: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str] = mapped_column(String(500), default="")
    # requested | issued | rejected
    status: Mapped[str] = mapped_column(String(20), default="requested", index=True)
    invoice_no: Mapped[str] = mapped_column(String(80), default="")
    reject_reason: Mapped[str] = mapped_column(String(500), default="")
    file_path: Mapped[str] = mapped_column(String(500), default="")
    issued_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


# ---------------------------------------------------------------------------
# 对标易标第二批（v0.25.0）：企业共享、知识库文档级、查重、商务标
# 全部新表使用 uuid 字符串主键与 naive UTC 时间，遵循既有落库规范。
# ---------------------------------------------------------------------------


class Enterprise(Base):
    """企业/组织：资质、人员、业绩等资产可在成员间共享。"""

    __tablename__ = "enterprises"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class EnterpriseMember(Base):
    __tablename__ = "enterprise_members"
    __table_args__ = (UniqueConstraint("enterprise_id", "user_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    enterprise_id: Mapped[str] = mapped_column(ForeignKey("enterprises.id"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    role: Mapped[str] = mapped_column(String(20), default="member")  # owner | member
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class KbDocument(Base):
    """知识库文档实体：版本/哈希/页码/有效期/密级，替代 options['docs'] 的脆弱元数据。"""

    __tablename__ = "kb_documents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    kb_id: Mapped[str] = mapped_column(ForeignKey("knowledge_bases.id"), index=True)
    source: Mapped[str] = mapped_column(String(500), default="")
    sha256: Mapped[str] = mapped_column(String(64), default="")
    size: Mapped[int] = mapped_column(Integer, default=0)
    mime: Mapped[str] = mapped_column(String(120), default="")
    pages: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="ready")  # ready|indexing|failed
    version: Mapped[int] = mapped_column(Integer, default=1)
    kind: Mapped[str] = mapped_column(String(30), default="other")
    tags: Mapped[list] = mapped_column(JSON, default=list)
    valid_to: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    error: Mapped[str] = mapped_column(Text, default="")
    # v0.32 Phase 2：结构化知识资产挂在既有文档上，不另建第二套知识库。
    # review_status 为 NULL 表示历史文档，保持既有检索行为；抽取后才进入状态机。
    structured: Mapped[dict | None] = mapped_column(
        JSON, nullable=True, comment="结构化资产字段（确定性抽取，含真实来源）"
    )
    review_status: Mapped[str | None] = mapped_column(
        String(16), nullable=True, comment="资产审核状态；NULL 为历史文档，仍按原规则检索"
    )
    reviewed_by: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="最近一次审核人"
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="最近一次审核时间（naive UTC）"
    )
    published_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="发布时间（naive UTC）"
    )
    rejected_reason: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="驳回原因"
    )
    source_file_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, comment="来源文件 ID（真实文件溯源，不编造）"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class KbAssetDuplicateGroup(Base):
    """知识资产查重候选组：同库内按文件哈希或规范化题录聚合，人工裁决。"""

    __tablename__ = "kb_asset_duplicate_groups"
    __table_args__ = (
        UniqueConstraint("kb_id", "fingerprint", name="uq_kb_asset_duplicate_group"),
        Index("ix_kb_asset_duplicate_groups_kb_status", "kb_id", "status"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_id, comment="候选组 ID"
    )
    kb_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_bases.id"), index=True, comment="所属知识库 ID"
    )
    fingerprint: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="组内指纹（哈希摘要，同库唯一）"
    )
    similarity: Mapped[float] = mapped_column(
        Float, default=0.0, comment="组内相似度（精确哈希 1.0，题录规范化为固定值）"
    )
    status: Mapped[str] = mapped_column(
        String(16), default="pending", comment="裁决状态：pending|resolved|dismissed"
    )
    reason: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="成组原因或裁决说明"
    )
    created_by: Mapped[str] = mapped_column(
        String(64), default="", comment="候选组创建人（自动生成为 system）"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, comment="创建时间（naive UTC）"
    )
    reviewed_by: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="裁决人"
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="裁决时间（naive UTC）"
    )


class KbAssetDuplicateMember(Base):
    """查重候选组成员：只引用真实 KbDocument，重复计算不新增重复行。"""

    __tablename__ = "kb_asset_duplicate_members"
    __table_args__ = (
        UniqueConstraint("group_id", "document_id", name="uq_kb_asset_duplicate_member"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=new_id, comment="组成员 ID"
    )
    group_id: Mapped[str] = mapped_column(
        ForeignKey("kb_asset_duplicate_groups.id"), index=True, comment="所属候选组 ID"
    )
    document_id: Mapped[str] = mapped_column(
        ForeignKey("kb_documents.id"), index=True, comment="真实文档 ID"
    )
    score: Mapped[float] = mapped_column(
        Float, default=0.0, comment="该成员与组基准的相似度"
    )
    role: Mapped[str] = mapped_column(
        String(16), default="candidate", comment="成员角色：primary|candidate"
    )


class SimilarityReport(Base):
    """查重报告（一次查重任务的顶层结果）。"""

    __tablename__ = "similarity_reports"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    scope: Mapped[str] = mapped_column(String(30), default="project")  # project|history
    mode: Mapped[str] = mapped_column(String(30), default="text")  # text|structure|semantic|image
    threshold: Mapped[float] = mapped_column(Float, default=0.85)
    status: Mapped[str] = mapped_column(String(20), default="running")
    stats: Mapped[dict] = mapped_column(JSON, default=dict)
    skipped: Mapped[list] = mapped_column(JSON, default=list)
    created_by: Mapped[str] = mapped_column(String(80), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class SimilarityHit(Base):
    __tablename__ = "similarity_hits"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    report_id: Mapped[str] = mapped_column(ForeignKey("similarity_reports.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20), default="text")
    source_a: Mapped[str] = mapped_column(String(500), default="")
    source_b: Mapped[str] = mapped_column(String(500), default="")
    loc_a: Mapped[str] = mapped_column(String(120), default="")
    loc_b: Mapped[str] = mapped_column(String(120), default="")
    excerpt_a: Mapped[str] = mapped_column(Text, default="")
    excerpt_b: Mapped[str] = mapped_column(Text, default="")
    similarity: Mapped[float] = mapped_column(Float, default=0.0)
    evidence: Mapped[dict] = mapped_column(JSON, default=dict)
    review_status: Mapped[str] = mapped_column(String(20), default="pending")
    review_note: Mapped[str] = mapped_column(Text, default="")


class CommercialDoc(Base):
    """商务标文档：汇编已审批报价版本 + 企业材料，结构化保存。"""

    __tablename__ = "commercial_docs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    name: Mapped[str] = mapped_column(String(120), default="商务标")
    quote_version_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    package_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft|submitted|approved|rejected
    sections: Mapped[dict] = mapped_column(JSON, default=dict)
    validation: Mapped[dict] = mapped_column(JSON, default=dict)
    submit_note: Mapped[str] = mapped_column(Text, default="")
    submitted_by: Mapped[str] = mapped_column(String(80), default="")
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_by: Mapped[str] = mapped_column(String(80), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


# ---------------------------------------------------------------------------
# 对标易标第三批：AI Agent 编排 + 协作与版本管理
# ---------------------------------------------------------------------------
class WorkflowRun(Base):
    """Agent 工作流运行实例。状态独立于 Job，审批挂起不占 Job 租约。"""

    __tablename__ = "workflow_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    job_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    workflow_type: Mapped[str] = mapped_column(String(40), default="standard")
    status: Mapped[str] = mapped_column(String(20), default="queued")  # queued|running|waiting_approval|done|failed|cancelled
    goal: Mapped[str] = mapped_column(Text, default="")
    input_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    stats: Mapped[dict] = mapped_column(JSON, default=dict)
    budget: Mapped[dict] = mapped_column(JSON, default=dict)
    created_by: Mapped[str] = mapped_column(String(80), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class WorkflowTask(Base):
    """工作流中的单个 Agent 任务。"""

    __tablename__ = "workflow_tasks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    run_id: Mapped[str] = mapped_column(ForeignKey("workflow_runs.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer, default=0)
    task_key: Mapped[str] = mapped_column(String(80), default="")
    agent_type: Mapped[str] = mapped_column(String(40), default="")
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|running|done|failed|skipped
    input: Mapped[dict] = mapped_column(JSON, default=dict)
    output: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str] = mapped_column(Text, default="")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class WorkflowApproval(Base):
    """工作流人工审批闸门。"""

    __tablename__ = "workflow_approvals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    run_id: Mapped[str] = mapped_column(ForeignKey("workflow_runs.id"), index=True)
    task_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    approval_type: Mapped[str] = mapped_column(String(40), default="delivery")
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|approved|rejected
    submitted_by: Mapped[str] = mapped_column(String(80), default="")
    reviewed_by: Mapped[str] = mapped_column(String(80), default="")
    review_note: Mapped[str] = mapped_column(Text, default="")
    submitted_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class SectionRevision(Base):
    """章节正文修订快照。每次有效保存生成一条，revision 与 Section.revision 对齐。"""

    __tablename__ = "section_revisions"
    __table_args__ = (UniqueConstraint("node_id", "revision"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    node_id: Mapped[str] = mapped_column(ForeignKey("outline_nodes.id"), index=True)
    revision: Mapped[int] = mapped_column(Integer, default=0)
    body: Mapped[str] = mapped_column(Text, default="")
    body_hash: Mapped[str] = mapped_column(String(64), default="")
    changed_by: Mapped[str] = mapped_column(String(80), default="")
    change_type: Mapped[str] = mapped_column(String(20), default="edit")  # edit|restore|generate
    change_note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SectionEditLock(Base):
    """章节编辑锁（与审核锁分离）。lock_token + 有效期，原子获取。"""

    __tablename__ = "section_edit_locks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    node_id: Mapped[str] = mapped_column(ForeignKey("outline_nodes.id"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    lock_token: Mapped[str] = mapped_column(String(36), default="")
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class ChapterAssignment(Base):
    """章节责任分配。"""

    __tablename__ = "chapter_assignments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    node_id: Mapped[str] = mapped_column(ForeignKey("outline_nodes.id"), index=True)
    assignee_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    assigned_by: Mapped[str] = mapped_column(String(80), default="")
    status: Mapped[str] = mapped_column(String(20), default="assigned")  # assigned|in_progress|done
    deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class QualityReport(Base):
    """投标质量评估报告快照：不可变，每次运行生成新版本。"""

    __tablename__ = "quality_reports"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    report_version: Mapped[int] = mapped_column(Integer, default=1)
    overall_score: Mapped[float] = mapped_column(Float, default=0.0)
    grade: Mapped[str] = mapped_column(String(4), default="C")
    verdict: Mapped[str] = mapped_column(String(20), default="warn")  # pass|warn|blocked
    dimensions: Mapped[dict] = mapped_column(JSON, default=dict)
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    risk_summary: Mapped[dict] = mapped_column(JSON, default=dict)
    created_by: Mapped[str] = mapped_column(String(80), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class QualityFinding(Base):
    """质量问题项：从各维度聚合而来，可人工处置。"""

    __tablename__ = "quality_findings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    report_id: Mapped[str] = mapped_column(ForeignKey("quality_reports.id"), index=True)
    category: Mapped[str] = mapped_column(String(40), default="")
    level: Mapped[str] = mapped_column(String(20), default="major")
    node_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    scoring_item_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    requirement_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    title: Mapped[str] = mapped_column(Text, default="")
    description: Mapped[str] = mapped_column(Text, default="")
    evidence: Mapped[dict] = mapped_column(JSON, default=dict)
    recommendation: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="open")
    # --- v0.35.0 P0-03：整改闭环（全部可空；历史行保持 NULL，读取端按空值兼容）---
    #: 指派人（项目成员）；用户删除时置 NULL，不级联删 finding。
    assignee_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    #: 证据文件元数据列表 {filename, size, sha256, mime, uploaded_by, uploaded_at}
    #: （只存文件基名，不存服务器绝对路径，避免路径泄漏）。
    evidence_files: Mapped[list] = mapped_column(JSON, default=list)
    #: 整改历史（append-only）：{at, by, action, from, to, note, ...}
    history: Mapped[list] = mapped_column(JSON, default=list)
    reopened_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    reopened_by: Mapped[str | None] = mapped_column(String(80), nullable=True)


# ---------------------------------------------------------------------------
# v0.34.3 Phase 4：告警分布式状态。字段一律有界；租约用于跨进程通知去重。
# ---------------------------------------------------------------------------

#: 告警事件类型（落库为字符串，兼容 SQLite / PostgreSQL，避免 Enum DDL 方言差异）。
ALERT_EVENT_TYPES: tuple[str, ...] = (
    "FIRING",
    "REPEAT",
    "RESOLVED",
    "NOTIFICATION_FAILED",
    "ACKNOWLEDGED",
)


class AlertStateRow(Base):
    """告警生命周期状态，fingerprint 唯一；通知租约保证多 Worker 只有一个发送。"""

    __tablename__ = "alert_states"
    __table_args__ = (
        Index("ix_alert_states_lease", "notification_owner", "notification_lease_until"),
        Index("ix_alert_states_last_notified_at", "last_notified_at"),
    )

    fingerprint: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    severity: Mapped[str] = mapped_column(String(24), nullable=False, default="WARN")
    metric: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="FIRING", index=True)
    message: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    value: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    threshold: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    labels: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    first_seen: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now)
    last_seen: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utc_now, index=True
    )
    last_notified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ack_by: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    ack_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    notification_owner: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    notification_lease_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    notification_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="PENDING"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utc_now, onupdate=utc_now
    )


# ---------------------------------------------------------------------------
# v0.34.4：可靠性持久化模型。全部字段有界、时间统一 naive UTC（与 utcnow 一致）。
# ---------------------------------------------------------------------------


class ReconciliationCursor(Base):
    """扫描 keyset 游标；v0.34.4 在 0021 迁移中增加原子租约字段。"""

    __tablename__ = "reconciliation_scan_cursors"

    scope: Mapped[str] = mapped_column(String(120), primary_key=True)
    last_created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cycle: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utc_now, onupdate=utc_now
    )
    # v0.34.4 租约（0021）：抢占必须用条件 UPDATE + rowcount，禁止先 SELECT 后 UPDATE。
    lease_owner: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    lease_token: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    lease_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lease_acquired_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ReconciliationScheduleState(Base):
    """每笔订单的持久化调度退避状态；进程内 `_SCHEDULE_STATE` 仅为兼容短期缓存。"""

    __tablename__ = "reconciliation_schedule_state"
    __table_args__ = (
        Index("ix_reconciliation_schedule_next_retry", "scope", "next_retry_at"),
    )

    scope: Mapped[str] = mapped_column(String(120), primary_key=True)
    order_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_failure_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_failure_class: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_failure_reason: Mapped[str | None] = mapped_column(String(256), nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    schedule_updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utc_now, onupdate=utc_now
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now)


class AlertOutbox(Base):
    """告警通知持久化 Outbox：稳定 Event ID + 幂等投递状态机。"""

    __tablename__ = "alert_outbox"
    __table_args__ = (
        Index("ix_alert_outbox_status_next_retry", "status", "next_retry_at"),
        Index("ix_alert_outbox_claim", "claimed_by", "claim_expires_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    fingerprint: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    event_type: Mapped[str] = mapped_column(String(32), nullable=False, default="FIRING")
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="PENDING")
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    claimed_by: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    claim_token: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    claim_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error_class: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_error_summary: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utc_now, onupdate=utc_now
    )


class AlertArchive(Base):
    """告警历史归档：裁剪前必须先写入归档，checksum 用于完整性验证。"""

    __tablename__ = "alert_archive"
    __table_args__ = (
        Index("ix_alert_archive_fp_created", "fingerprint", "created_at"),
        Index("ix_alert_archive_batch", "archive_batch_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    fingerprint: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    event_type: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    severity: Mapped[str] = mapped_column(String(24), nullable=False, default="")
    message: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    metric: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    value: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    threshold: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    labels: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    notification_status: Mapped[str] = mapped_column(String(24), nullable=False, default="")
    created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    archived_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now)
    archive_batch_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    archive_checksum: Mapped[str] = mapped_column(String(64), nullable=False, default="")


class AlertEventRow(Base):
    """告警事件流水（FIRING/REPEAT/RESOLVED/NOTIFICATION_FAILED/ACKNOWLEDGED）。"""

    __tablename__ = "alert_events"
    __table_args__ = (
        Index("ix_alert_events_fp_id", "fingerprint", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    fingerprint: Mapped[str] = mapped_column(
        String(32), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    severity: Mapped[str] = mapped_column(String(24), nullable=False, default="")
    event_type: Mapped[str] = mapped_column(
        String(32), nullable=False, index=True
    )
    message: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    metric: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    value: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    threshold: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    notification_owner: Mapped[str] = mapped_column(
        String(80), nullable=False, default=""
    )
    # v0.34.4：稳定事件 ID（与 alert_outbox.event_id 一致；历史行为空）。
    event_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utc_now, index=True
    )


# ---------------------------------------------------------------------------
# v0.35.0 P0-02：最终交付文件独立质检
# 表/列在历史模型之后追加：既有 QualityReport 行的 artifact_* / source 保持
# NULL，语义仍是「项目过程质量报告」，读取端必须按 NULL 兼容历史数据。
# ---------------------------------------------------------------------------


class DeliveryArtifact(Base):
    """一次真实交付文件的登记（上传或导出产物），内容以 sha256 指纹为准。

    ``stored_path`` 只是取回字节流的当前位置；报告与门禁一律以 ``sha256``
    判断「这是哪份文件」。文件被替换后 sha256 不再匹配，历史报告自动失效。
    """

    __tablename__ = "delivery_artifacts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    filename: Mapped[str] = mapped_column(String(255), default="")
    stored_path: Mapped[str] = mapped_column(String(500), default="")
    sha256: Mapped[str] = mapped_column(String(64), default="")
    size: Mapped[int] = mapped_column(Integer, default=0)
    # docx | pdf（只接受这两种最终交付格式）
    file_format: Mapped[str] = mapped_column(String(12), default="docx")
    # 关联的历史 Delivery 行（CLI/MCP 导出会写 deliveries；HTTP 导出不写）
    source_delivery_id: Mapped[str | None] = mapped_column(
        ForeignKey("deliveries.id", ondelete="SET NULL"), nullable=True
    )
    uploaded_by: Mapped[str] = mapped_column(String(80), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class DeliveryQaCheck(Base):
    """一次最终交付文件质检：解析真实 DOCX/PDF 字节流产生规则化 finding。

    报告本体复用 :class:`QualityReport`（``source='delivery'`` 标记文件级
    质检，与项目过程报告共表但不互串）；本行是检查编排元数据（状态机、
    artifact 指纹、 waiver 关联），便于按文件列出检查历史。
    """

    __tablename__ = "delivery_qa_checks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    artifact_id: Mapped[str] = mapped_column(
        ForeignKey("delivery_artifacts.id", ondelete="CASCADE"), index=True
    )
    # 检查输入的指纹快照：重算 sha256 与之不符时，报告必须视为失效。
    artifact_sha256: Mapped[str] = mapped_column(String(64), default="")
    # unchecked|checking|passed|needs_fix|blocked|waived
    status: Mapped[str] = mapped_column(String(16), default="unchecked")
    # full|critical|scoring|commercial|format|anonymization
    report_type: Mapped[str] = mapped_column(String(20), default="full")
    report_id: Mapped[str | None] = mapped_column(
        ForeignKey("quality_reports.id", ondelete="SET NULL"), nullable=True
    )
    error: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str] = mapped_column(String(80), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow
    )


class DeliveryQaWaiver(Base):
    """交付质检豁免记录：owner/admin 明确担责后放行导出，逐条留痕。"""

    __tablename__ = "delivery_qa_waivers"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    check_id: Mapped[str] = mapped_column(
        ForeignKey("delivery_qa_checks.id", ondelete="CASCADE"), index=True
    )
    reason: Mapped[str] = mapped_column(Text, default="")
    waived_by: Mapped[str] = mapped_column(String(80), default="")
    waived_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# QualityReport 的扩展列不能写进上面的类体（该类属于 v0.27 的历史模型），
# 在此统一追加；读取端对历史 NULL 一律按「项目过程报告」兼容。
QualityReport.artifact_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
QualityReport.artifact_sha256: Mapped[str | None] = mapped_column(
    String(64), nullable=True
)
# project=项目过程质量（历史默认）；delivery=最终交付文件质检。历史 NULL 按 project 解释。
QualityReport.source: Mapped[str | None] = mapped_column(String(16), nullable=True)
# 版本链：本次报告基于的上一份报告 id（历史行 NULL）。
QualityReport.previous_report_id: Mapped[str | None] = mapped_column(
    String(36), nullable=True
)


# --------------------------------------------------------------------------- #
# v0.35.0 P1-02：企业智能模板中心
# --------------------------------------------------------------------------- #


class BidTemplate(Base):
    """招标文件模板（个人 / 企业 / 平台公共三个作用域）。

    与 ``Project.is_template`` 的平台历史模板库并存：这里是受控模板资产，
    带元数据、审核发布状态机、版本链与使用次数；``scope`` 决定谁可见：

    * ``personal`` —— 仅创建人（owner_id）可见/可用；
    * ``enterprise`` —— 企业成员可见，企业 owner 可管理；
    * ``platform`` —— 平台公共模板（受控扩展位，仅超管可写）。

    ``stored_path`` 指向当前生效版本的物理文件；``file_sha256`` 是上传时
    重新计算的摘要，重复上传相同内容按内容去重（同模板内新版本）。
    """

    __tablename__ = "bid_templates"
    __table_args__ = (
        Index("ix_bid_templates_scope_owner", "scope", "owner_id"),
        Index("ix_bid_templates_enterprise", "enterprise_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    # personal | enterprise | platform
    scope: Mapped[str] = mapped_column(String(16), default="personal")
    enterprise_id: Mapped[str | None] = mapped_column(
        ForeignKey("enterprises.id", ondelete="CASCADE"), nullable=True
    )
    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    # 行业类型（对应规则包 project_type：weakcurrent / fire / ...）
    industry: Mapped[str] = mapped_column(String(40), default="")
    # 工程类别（行业包名 / 规则包名，如 weakcurrent-cabling）
    category: Mapped[str] = mapped_column(String(80), default="")
    # 招标类型（公开招标 / 邀请招标 / 竞争性磋商 / 单一来源 ...）
    tender_type: Mapped[str] = mapped_column(String(40), default="")
    # 地区（如 北京 / 上海 / 广东 ...；空表示不限）
    region: Mapped[str] = mapped_column(String(80), default="")
    # 适用评分方法（综合评分法 / 最低评标价法 / 经评审的最低投标价法 ...）
    scoring_method: Mapped[str] = mapped_column(String(80), default="")
    # 来源（upload / project / platform）
    source: Mapped[str] = mapped_column(String(24), default="upload")
    # 当前版本号（每次上传新版本 +1）
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_by: Mapped[str] = mapped_column(String(80), default="")
    # draft | pending | approved | published | rejected | archived
    review_status: Mapped[str] = mapped_column(String(16), default="draft", index=True)
    # 适用范围说明（自由文本：适用于哪些项目/标段）
    applicable_scope: Mapped[str] = mapped_column(String(255), default="")
    use_count: Mapped[int] = mapped_column(Integer, default=0)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    file_sha256: Mapped[str] = mapped_column(String(64), default="")
    stored_path: Mapped[str] = mapped_column(String(1000), default="")
    filename: Mapped[str] = mapped_column(String(255), default="")
    size: Mapped[int] = mapped_column(Integer, default=0)
    # 版本谱系：parent_id 指向被复制/派生来源的模板（同 scope）
    parent_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    meta: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class BidTemplateVersion(Base):
    """模板版本快照：每次上传新版本追加一行，不覆盖旧版本。

    实例化时新项目 ``meta["template_source"]`` 记录 ``template_id`` 与
    ``version_id``/``version``，之后模板再出新版本不会自动改动已有项目。
    """

    __tablename__ = "bid_template_versions"
    __table_args__ = (
        UniqueConstraint("template_id", "version", name="uq_template_version"),
        Index("ix_template_versions_template_created", "template_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    template_id: Mapped[str] = mapped_column(
        ForeignKey("bid_templates.id", ondelete="CASCADE"), index=True
    )
    version: Mapped[int] = mapped_column(Integer, default=1)
    file_path: Mapped[str] = mapped_column(String(1000), default="")
    file_sha256: Mapped[str] = mapped_column(String(64), default="")
    filename: Mapped[str] = mapped_column(String(255), default="")
    size: Mapped[int] = mapped_column(Integer, default=0)
    meta: Mapped[dict] = mapped_column(JSON, default=dict)
    created_by: Mapped[str] = mapped_column(String(80), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    note: Mapped[str] = mapped_column(String(255), default="")


# ---------------------------------------------------------------------------
# v0.35.0 P0-01：文档脱敏（匿名化）。原文件只读，脱敏结果写新副本；
# 高风险身份信息必须人工逐条确认，未确认绝不显示为已通过。
# ---------------------------------------------------------------------------

#: AnonymizationJob.status 取值：
#: scanning | scanned | confirming | applied | failed | cancelled
ANONYMIZATION_JOB_STATUSES = (
    "scanning",
    "scanned",
    "confirming",
    "applied",
    "failed",
    "cancelled",
)


class AnonymizationJob(Base):
    """一次 DOCX 脱敏任务：扫描 → 人工确认 → 生成脱敏副本 → 复扫 → 报告。

    ``source_sha256`` 记录原始文件指纹且永不改变（原文件只读）；``sanitized_*``
    指向生成的脱敏副本（位于项目目录 ``anonymized/`` 下，不覆盖原件）。
    ``counts`` 保存 found/auto/manual/pending 等统计，``findings`` 保存逐条
    发现与人工裁决（verdict/note/confirmed_by/at），满足追溯要求。
    """

    __tablename__ = "anonymization_jobs"
    __table_args__ = (
        Index("ix_anonymization_jobs_project_status", "project_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    # 扫描输入：上传文件临时件 / 既有 SourceFile / 交付件 Delivery
    source_kind: Mapped[str] = mapped_column(String(20), default="upload")  # upload|source|delivery
    source_file_id: Mapped[str] = mapped_column(String(36), default="")
    source_filename: Mapped[str] = mapped_column(String(255), default="")
    source_stored_path: Mapped[str] = mapped_column(String(1000), default="")
    #: 原始文件 SHA256——只记录，绝不改写原文件。
    source_sha256: Mapped[str] = mapped_column(String(64), default="")
    source_size: Mapped[int] = mapped_column(Integer, default=0)
    # queued|scanning|scanned|confirming|applied|failed|cancelled
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    message: Mapped[str] = mapped_column(Text, default="")
    #: 扫描发现与逐条人工裁决（含 verdict/action/note/confirmed_by/confirmed_at）。
    findings: Mapped[list] = mapped_column(JSON, default=list)
    #: 统计：found/unique/high_risk/auto/manual/pending/confirmed/unchecked/residual
    counts: Mapped[dict] = mapped_column(JSON, default=dict)
    #: 未检查项（如 OCR 不可用的图片）；unchecked 永不视为已通过。
    unchecked: Mapped[list] = mapped_column(JSON, default=list)
    #: 规则版本（anonymize_rules.RULES_VERSION）与项目级自定义敏感词快照。
    rules_version: Mapped[str] = mapped_column(String(40), default="")
    custom_terms: Mapped[list] = mapped_column(JSON, default=list)
    #: 脱敏副本（新文件，不覆盖原件）
    sanitized_stored_path: Mapped[str] = mapped_column(String(1000), default="")
    sanitized_filename: Mapped[str] = mapped_column(String(255), default="")
    sanitized_sha256: Mapped[str] = mapped_column(String(64), default="")
    #: 复扫残留命中（清洗后仍存在的敏感项，空列表才算通过）。
    residual: Mapped[list] = mapped_column(JSON, default=list)
    #: documents.validator.validate_docx_package 的格式校验结果。
    validation: Mapped[dict] = mapped_column(JSON, default=dict)
    #: 最终报告 JSON 与 Markdown（GET /report 直接回读，不重算）。
    report: Mapped[dict] = mapped_column(JSON, default=dict)
    report_markdown: Mapped[str] = mapped_column(Text, default="")
    #: 是否整体通过（无残留、无未确认高风险、格式校验无 error）。
    passed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by: Mapped[str] = mapped_column(String(80), default="")
    applied_by: Mapped[str] = mapped_column(String(80), default="")
    applied_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class AnonymizationFinding(Base):
    """脱敏发现行（逐条人工确认的最小单位）。

    ``finding_id`` 是 (category, matched_text) 的稳定哈希，同一文本多处出现
    聚合为一行（``occurrences`` 记次数）。verdict：pending/confirmed/rejected/kept；
    高风险项必须 confirmed 后 apply 才会改写，否则保持原样且任务不能算通过。
    """

    __tablename__ = "anonymization_findings"
    __table_args__ = (
        UniqueConstraint("job_id", "finding_id", name="uq_anonymization_job_finding"),
        Index("ix_anonymization_findings_job_risk", "job_id", "risk"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    job_id: Mapped[str] = mapped_column(
        ForeignKey("anonymization_jobs.id", ondelete="CASCADE"), index=True
    )
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    finding_id: Mapped[str] = mapped_column(String(40), default="")
    category: Mapped[str] = mapped_column(String(40), default="")
    # high | medium
    risk: Mapped[str] = mapped_column(String(12), default="medium")
    # replace | delete | keep_flag
    action: Mapped[str] = mapped_column(String(16), default="replace")
    matched_text: Mapped[str] = mapped_column(Text, default="")
    placeholder: Mapped[str] = mapped_column(String(120), default="")
    location: Mapped[str] = mapped_column(String(255), default="")
    occurrences: Mapped[int] = mapped_column(Integer, default=1)
    rule_label: Mapped[str] = mapped_column(String(120), default="")
    context: Mapped[str] = mapped_column(Text, default="")
    # pending | confirmed | rejected | kept
    verdict: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    note: Mapped[str] = mapped_column(Text, default="")
    confirmed_by: Mapped[str | None] = mapped_column(String(80), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------------------
# v0.35.0 P1-05：投标结果（中标/未中标/流标/废标）与失标原因。
# 未录入结果的项目一律**不推断**为中标或未中标：指标只在有真实 BidOutcome
# 行时计算中标率，空分母返回 null 而不是 0%。
# ---------------------------------------------------------------------------

#: BidOutcome.result 取值：
#: won=中标；lost=未中标；failed=流标；cancelled=废标（及招标终止/取消）。
BID_OUTCOME_RESULTS: tuple[str, ...] = ("won", "lost", "failed", "cancelled")


class BidOutcome(Base):
    """项目投标结果记录（每个项目至多一条，可修改）。

    ``result`` 只接受 :data:`BID_OUTCOME_RESULTS` 的四个真实口径；
    ``reason_code`` 为结构化失标原因（如 price / qualification / technical /
    commercial / other），``reason_text`` 为自由说明。企业维度可选记录
    ``enterprise_id``（由接口根据项目归属派生或由调用方给出，用于历史口径
    留痕；指标按项目归属范围统计，不以此列单独放行）。
    """

    __tablename__ = "bid_outcomes"
    __table_args__ = (
        Index("ix_bid_outcomes_enterprise", "enterprise_id"),
        Index("ix_bid_outcomes_result", "result"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), unique=True, index=True
    )
    enterprise_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # won | lost | failed | cancelled
    result: Mapped[str] = mapped_column(String(16), nullable=False, default="lost")
    reason_code: Mapped[str] = mapped_column(String(40), default="")
    reason_text: Mapped[str] = mapped_column(Text, default="")
    contract_amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    recorded_by: Mapped[str] = mapped_column(String(80), default="")
    recorded_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    note: Mapped[str] = mapped_column(Text, default="")


# ---------------------------------------------------------------------------
# v0.35.0 P1-04：投标任务协作与里程碑流程。
# 里程碑是**流程闸门**而非进度条：advance 必须满足与真实项目状态绑定的
# 前置条件（审批/质检/脱敏/解析/大纲等），不满足直接拒绝；回滚必须留因。
# 任务支持协作人、附件（仅元数据，文件真实存放在项目目录 attachments/）、
# 整改记录与基于时钟的逾期判定；更新用 updated_at 乐观并发（409）。
# ---------------------------------------------------------------------------

#: BidMilestone.status 取值：pending | active | done | blocked | skipped
BID_MILESTONE_STATUSES: tuple[str, ...] = (
    "pending",
    "active",
    "done",
    "blocked",
    "skipped",
)

#: BidTask.status 取值：open | in_progress | blocked | done | cancelled
BID_TASK_STATUSES: tuple[str, ...] = (
    "open",
    "in_progress",
    "blocked",
    "done",
    "cancelled",
)

#: BidTask.priority 取值：low | normal | high | urgent
BID_TASK_PRIORITIES: tuple[str, ...] = ("low", "normal", "high", "urgent")


class BidMilestone(Base):
    """投标里程碑：项目内按 ``position`` 排序的流程阶段。

    ``requirements`` 存放该阶段的自定义门槛（JSON 数组，自由结构），
    ``conditions`` 由服务端维护最近一次前置条件校验快照（每项
    {code, ok, detail}），供前端展示与审计追溯。删除项目级联删除；
    任务对里程碑的引用为 SET NULL，里程碑删除后任务仍在。
    """

    __tablename__ = "bid_milestones"
    __table_args__ = (
        Index("ix_bid_milestones_project_position", "project_id", "position"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    #: 稳定键（如 registration / analysis / decision / scheme / commercial /
    #: review / blind_check / final_qa / delivery / retro）；自定义阶段可用
    #: 任意唯一键。
    key: Mapped[str] = mapped_column(String(60), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    position: Mapped[int] = mapped_column(Integer, default=0)
    # pending | active | done | blocked | skipped
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    #: 阶段自定义门槛（JSON 数组；企业/项目级可配置）。
    requirements: Mapped[list] = mapped_column(JSON, default=list)
    #: 最近一次 advance/refresh 的前置条件校验快照。
    conditions: Mapped[list] = mapped_column(JSON, default=list)
    owner_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_by: Mapped[str] = mapped_column(String(80), default="")
    note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class BidTask(Base):
    """投标协作任务：负责人 + 协作人 + 附件 + 整改记录。

    ``attachments`` 只保存元数据（safe filename / sha256 / size / mime /
    stored name），真实文件在 ``settings.project_dir(project_id)/attachments/``
    下以 ``{task_id}_{stored_name}`` 落盘；删除任务或删除附件都会清理文件。
    ``rectifications`` 为 append-only 整改记录数组；``overdue`` 按时钟实时计算，
    不落库。
    """

    __tablename__ = "bid_tasks"
    __table_args__ = (
        Index("ix_bid_tasks_project_status", "project_id", "status"),
        Index("ix_bid_tasks_milestone", "milestone_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    milestone_id: Mapped[str | None] = mapped_column(
        ForeignKey("bid_milestones.id", ondelete="SET NULL"), nullable=True
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    assignee_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    collaborators: Mapped[list] = mapped_column(JSON, default=list)
    due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # open | in_progress | blocked | done | cancelled
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)
    # low | normal | high | urgent
    priority: Mapped[str] = mapped_column(String(16), default="normal")
    #: 附件元数据列表：{filename, stored_name, sha256, size, mime, uploaded_by, uploaded_at}
    attachments: Mapped[list] = mapped_column(JSON, default=list)
    #: 整改记录列表：{note, by, at, from_status, to_status}（append-only）。
    rectifications: Mapped[list] = mapped_column(JSON, default=list)
    created_by: Mapped[str] = mapped_column(String(80), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    milestone: Mapped[BidMilestone | None] = relationship(
        foreign_keys=[milestone_id], lazy="joined"
    )


class FinalDelivery(Base):
    """最终交付候选 → 发布记录（v0.35.3 P1-02）。

    一次 ``purpose=final`` 交付对应一行：先生成不可变候选文件（只写
    ``final_delivery/<id>/candidate.*``，绝不覆盖既有正式交付件），对候选
    本身执行交付质检并绑定指纹，通过最终门禁后原子发布到
    ``deliverables/<sha12>-<filename>`` 并登记 ``DeliveryArtifact``。

    状态机：generating → candidate → validating → approved → published；
    rejected（门禁拒绝）/ failed（生成或发布 IO 失败）/
    recovery_required（发布后 DB↔文件不一致，待对账恢复）。

    并发保护：``(project_id, active_key)`` 唯一约束 —— active_key 只在非终态
    为 'active'，同一项目同时只允许一条进行中的最终交付；``(project_id,
    version)`` 唯一约束保证交付版本号不重复。
    """

    __tablename__ = "final_deliveries"
    __table_args__ = (
        UniqueConstraint("project_id", "active_key", name="uq_final_delivery_active"),
        UniqueConstraint("project_id", "version", name="uq_final_delivery_version"),
        Index("ix_final_deliveries_project_status", "project_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    # generating|candidate|validating|approved|published|rejected|failed|recovery_required
    status: Mapped[str] = mapped_column(String(20), default="generating", index=True)
    file_format: Mapped[str] = mapped_column(String(12), default="docx")
    version: Mapped[int] = mapped_column(Integer, default=1)
    #: 非终态 = 'active'（并发 claim）；终态置 NULL。
    active_key: Mapped[str | None] = mapped_column(String(12), nullable=True)
    filename: Mapped[str] = mapped_column(String(255), default="")
    #: 候选文件指纹（质检报告与发布件都以此为准）
    sha256: Mapped[str] = mapped_column(String(64), default="")
    size: Mapped[int] = mapped_column(Integer, default=0)
    candidate_path: Mapped[str] = mapped_column(String(500), default="")
    published_path: Mapped[str] = mapped_column(String(500), default="")
    published_sha256: Mapped[str] = mapped_column(String(64), default="")
    artifact_id: Mapped[str | None] = mapped_column(
        ForeignKey("delivery_artifacts.id", ondelete="SET NULL"), nullable=True
    )
    quality_report_id: Mapped[str | None] = mapped_column(
        ForeignKey("quality_reports.id", ondelete="SET NULL"), nullable=True
    )
    qa_check_id: Mapped[str | None] = mapped_column(
        ForeignKey("delivery_qa_checks.id", ondelete="SET NULL"), nullable=True
    )
    #: 适用暗标时必须等于候选 sha256（来自最近 applied+passed 暗标任务）
    anonymization_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    forced: Mapped[bool] = mapped_column(Boolean, default=False)
    force_reason: Mapped[str] = mapped_column(Text, default="")
    rejection_reason: Mapped[str] = mapped_column(Text, default="")
    actor: Mapped[str] = mapped_column(String(80), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow
    )
