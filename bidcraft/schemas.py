from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class SourceRef(BaseModel):
    file: str = ""
    page: int = 0
    quote: str = ""


class FactItem(BaseModel):
    key: str
    label: str = ""
    value: str = ""
    unit: str = ""
    status: Literal["extracted", "confirmed", "manual", "missing", "conflict"] = "extracted"
    confidence: float = 0.0
    required: bool = False
    source: SourceRef = Field(default_factory=SourceRef)
    evidence: dict[str, Any] = Field(default_factory=dict)


class MaterialItem(BaseModel):
    name: str
    spec: str = ""
    unit: str = ""
    qty: float | None = None
    note: str = ""
    source_quote: str = ""
    evidence: dict[str, Any] = Field(default_factory=dict)


class ParameterItem(BaseModel):
    name: str
    value: str = ""
    unit: str = ""
    requirement: str = ""
    category: str = ""
    mandatory: bool = True
    source_quote: str = ""
    evidence: dict[str, Any] = Field(default_factory=dict)


class ScoringItemModel(BaseModel):
    name: str
    score: float | None = None
    criteria: str = ""
    category: str = ""
    section_hint: str = ""
    source_quote: str = ""
    #: 评分项结构补充信息（可选，旧记录默认空）
    score_type: str = ""
    parent: str = ""
    range_min: float | None = None
    range_max: float | None = None
    bonus: float | None = None
    deduction: float | None = None
    evidence: dict[str, Any] = Field(default_factory=dict)


class RequirementItem(BaseModel):
    kind: str = "substantive"
    text: str
    mandatory: bool = True
    source_quote: str = ""
    # 招标文件中的 ★/▲ 标记（实质性条款的一等公民，不再折叠进 mandatory）
    marker: str = ""
    # L1 提取证据：页码与条款编号（有则用，无则为 0 / 空串）
    page: int = 0
    clause_no: str = ""
    evidence: dict[str, Any] = Field(default_factory=dict)


class RiskItem(BaseModel):
    level: str = "major"
    text: str
    source_quote: str = ""
    evidence: dict[str, Any] = Field(default_factory=dict)


class FactLedger(BaseModel):
    """The C1 fact ledger: the only source of truth used by generation."""

    schema_version: str = "1.0"
    package: str = "weakcurrent-cabling"
    project: dict[str, Any] = Field(default_factory=dict)
    facts: list[FactItem] = Field(default_factory=list)
    materials: list[MaterialItem] = Field(default_factory=list)
    parameters: list[ParameterItem] = Field(default_factory=list)
    scoring: list[ScoringItemModel] = Field(default_factory=list)
    requirements: list[RequirementItem] = Field(default_factory=list)
    risks: list[RiskItem] = Field(default_factory=list)
    template_sections: list[str] = Field(default_factory=list)
    stats: dict[str, Any] = Field(default_factory=dict)

    def fact_map(self) -> dict[str, FactItem]:
        return {item.key: item for item in self.facts}

    def value(self, key: str, default: str = "") -> str:
        item = self.fact_map().get(key)
        if item is None or item.status == "missing":
            return default
        return item.value or default

    def confirmed(self) -> list[FactItem]:
        return [f for f in self.facts if f.value and f.status in {"extracted", "confirmed", "manual"}]

    def missing_required(self) -> list[FactItem]:
        return [f for f in self.facts if f.required and not f.value]


class OutlineItem(BaseModel):
    heading: str
    intent: str = ""
    target_words: int = 1200
    needs: list[str] = Field(default_factory=list)
    children: list[OutlineItem] = Field(default_factory=list)


class OutlineSpec(BaseModel):
    title: str = ""
    # v0.35.0 P1-01：多模式编制新增 quick / scoring-driven / custom / history；
    # 既有 package / scoring / tender-format / generic 语义不变。
    mode: Literal[
        "package",
        "scoring",
        "tender-format",
        "generic",
        "quick",
        "scoring-driven",
        "custom",
        "history",
    ] = "package"
    items: list[OutlineItem] = Field(default_factory=list)
    #: 模式附带的说明信息（可追溯的来源引用、提示等）；旧调用方忽略即可。
    notes: list[str] = Field(default_factory=list)
    #: 历史模式推荐的可复用资产（来源/范围/可信度/有效期/引用位置），不注入正文事实。
    references: list[dict[str, Any]] = Field(default_factory=list)


class CheckResult(BaseModel):
    code: str
    level: Literal["blocking", "critical", "major", "minor", "info"] = "major"
    category: str = ""
    message: str = ""
    location: str = ""
    finding: str = ""
    recommendation: str = ""
    evidence: dict[str, Any] = Field(default_factory=dict)
    passed: bool = False
    #: 大纲锚定信息（check_project 填充；匹配不到时保持默认，旧调用方不受影响）。
    node_id: str | None = None
    section_id: str | None = None
    heading: str = ""
    position: int | None = None
