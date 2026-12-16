"""脱敏规则：识别投标文件里的身份/联系信息，给出动作与占位符。

规则只做确定性模式匹配（正则 + 上下文），不联网、不调用模型；命中不了的
模糊内容一律留作人工复核（``keep_flag``），绝不猜测删除。

动作：
* ``replace``   —— 替换为占位符（如 ``[投标人名称]``）；
* ``delete``    —— 直接删除；
* ``keep_flag`` —— 保留原文，但标记为需要人工复核（不确定的内容）。

风险等级：
* ``high``   —— 直接指向投标人身份：企业名称、法定代表人、项目负责人、
                 统一社会信用代码、联系方式（手机、邮箱、地址）、Logo 图片；
* ``medium`` —— 其他可识别信息（网站、通用电话、联系人、自定义敏感词）。

高风险项必须由人工逐条明确确认后才能执行 ``delete``/``replace``。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

RULES_VERSION = "anonymize-v1"

#: 可选择的动作。
ACTION_REPLACE = "replace"
ACTION_DELETE = "delete"
ACTION_KEEP_FLAG = "keep_flag"
ACTIONS = (ACTION_REPLACE, ACTION_DELETE, ACTION_KEEP_FLAG)

RISK_HIGH = "high"
RISK_MEDIUM = "medium"

#: 默认占位符：与规则类别一一对应，保持中文、可读，方便人工回填。
PLACEHOLDERS: dict[str, str] = {
    "company": "[投标人名称]",
    "company_short": "[投标人简称]",
    "legal_rep": "[法定代表人]",
    "project_manager": "[项目负责人]",
    "contact": "[联系人]",
    "mobile": "[联系电话]",
    "phone": "[联系电话]",
    "email": "[电子邮箱]",
    "address": "[联系地址]",
    "website": "[网址]",
    "credit_code": "[统一社会信用代码]",
    "logo": "[企业标识]",
    "custom": "[敏感信息]",
}

#: 类别中文名（用于报告展示）。
CATEGORY_LABELS: dict[str, str] = {
    "company": "投标人名称",
    "company_short": "投标人简称",
    "legal_rep": "法定代表人",
    "project_manager": "项目负责人",
    "contact": "联系人",
    "mobile": "手机号",
    "phone": "联系电话",
    "email": "电子邮箱",
    "address": "联系地址",
    "website": "网址",
    "credit_code": "统一社会信用代码",
    "logo": "企业Logo",
    "custom": "自定义敏感词",
}

#: 高风险类别：这些发现必须是 high risk，且未经人工明确确认绝不能视为通过。
HIGH_RISK_CATEGORIES = frozenset(
    {
        "company",
        "company_short",
        "legal_rep",
        "project_manager",
        "mobile",
        "email",
        "address",
        "credit_code",
        "logo",
    }
)


@dataclass
class Rule:
    """一条脱敏规则。``pattern`` 为正则，``group`` 指定捕获组（默认整段命中）。"""

    category: str
    action: str
    pattern: str
    risk: str = RISK_MEDIUM
    group: int = 0
    label: str = ""
    placeholder: str = ""
    flags: int = 0
    #: 保留给招投标必需的中标/资质类文字（例如「资质证书编号」）不纳入脱敏。
    except_patterns: tuple[str, ...] = field(default_factory=tuple)

    def placeholder_for(self) -> str:
        return self.placeholder or PLACEHOLDERS.get(self.category, "[敏感信息]")


#: 上下文关键词前缀（如「投标人：」「法定代表人：」等）。
_LABEL_SEP = r"[\s:：]*"
_COMPANY_SUFFIX = (
    r"(?:有限责任公司|股份有限公司|有限公司|有限责任公司|集团|公司|设计院|研究院|"
    r"工程局有限公司|工程有限公司|建设工程有限公司|科技有限公司)"
)
_COMPANY_CORE = (
    r"[\u4e00-\u9fa5A-Za-z0-9（）()]{2,40}"
)

#: 中文姓名（2-4 个字，排除常见“职称/职务”误报）。
_CN_NAME = r"[\u4e00-\u9fa5]{2,4}"

BUILTIN_RULES: list[Rule] = [
    # 统一社会信用代码：18 位 [0-9A-HJ-NPQRTUWXY]，大写或小写都识别。
    Rule(
        category="credit_code",
        action="replace",
        pattern=r"(?<![0-9A-Za-z])([0-9A-HJ-NPQRTUWXY]{18})(?![0-9A-Za-z])",
        risk=RISK_HIGH,
        group=1,
        flags=0,
    ),
    # 电子邮箱
    Rule(
        category="email",
        action="replace",
        pattern=r"([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})",
        risk=RISK_HIGH,
        group=1,
    ),
    # 手机号：11 位大陆手机号，允许 +86 / 空格 / 短横线分隔。
    Rule(
        category="mobile",
        action="replace",
        pattern=r"(?<!\d)((?:\+?86[\s\-]?)?1[3-9]\d[\s\-]?\d{4}[\s\-]?\d{4})(?!\d)",
        risk=RISK_HIGH,
        group=1,
    ),
    # 固话/座机：区号-号码
    Rule(
        category="phone",
        action="replace",
        pattern=r"(?<!\d)(0\d{2,3}[\s\-]\d{7,8})(?!\d)",
        risk=RISK_MEDIUM,
        group=1,
    ),
    # 法定代表人 / 法人
    Rule(
        category="legal_rep",
        action="replace",
        pattern=(
            r"(?:法定代表人|法人代表|法定代表人姓名|法人姓名)" + _LABEL_SEP
            + r"(" + _CN_NAME + r")"
        ),
        risk=RISK_HIGH,
        group=1,
    ),
    # 项目负责人 / 项目经理
    Rule(
        category="project_manager",
        action="replace",
        pattern=(
            r"(?:项目负责人|项目经理|拟派项目负责人|拟任项目负责人|技术负责人)" + _LABEL_SEP
            + r"(" + _CN_NAME + r")"
        ),
        risk=RISK_HIGH,
        group=1,
    ),
    # 联系人
    Rule(
        category="contact",
        action="replace",
        pattern=r"(?:联系人|联系人姓名|联\s*系\s*人)" + _LABEL_SEP + r"(" + _CN_NAME + r")",
        risk=RISK_MEDIUM,
        group=1,
    ),
    # 投标人 / 公司名称（带标签前缀）
    Rule(
        category="company",
        action="replace",
        pattern=(
            r"(?:投标人名称|投标人|供应商名称|供应商|投标单位|公司名称|单位名称|企业名称)"
            + _LABEL_SEP + r"(" + _COMPANY_CORE + _COMPANY_SUFFIX + r")"
        ),
        risk=RISK_HIGH,
        group=1,
    ),
    # 裸公司名（无标签前缀，正文/属性里的独立出现；长词优先，避免被切碎）。
    Rule(
        category="company",
        action="replace",
        pattern=r"(" + _COMPANY_CORE + r"(?:有限责任公司|股份有限公司|有限公司|集团公司|集团|公司|设计院|研究院))",
        risk=RISK_HIGH,
        group=1,
    ),
    # 地址
    Rule(
        category="address",
        action="replace",
        pattern=(
            r"(?:联系地址|通讯地址|办公地址|注册地址|地址|住\s*所)" + _LABEL_SEP
            + r"([\u4e00-\u9fa5A-Za-z0-9（）()\-]{6,60})"
        ),
        risk=RISK_HIGH,
        group=1,
    ),
    # 网址
    Rule(
        category="website",
        action="replace",
        pattern=r"((?:https?://|www\.)[A-Za-z0-9.\-]+(?:\.[A-Za-z]{2,})+(?:/[^\s,，；;）)]*)?)",
        risk=RISK_MEDIUM,
        group=1,
    ),
]


@dataclass
class CustomTerm:
    """自定义敏感词（项目级/企业级）。``action`` 缺省按 replace 处理。"""

    text: str
    action: str = ACTION_REPLACE
    risk: str = RISK_MEDIUM
    placeholder: str = ""
    category: str = "custom"

    def normalized(self) -> CustomTerm:
        text = (self.text or "").strip()
        action = self.action if self.action in ACTIONS else ACTION_REPLACE
        risk = self.risk if self.risk in {RISK_HIGH, RISK_MEDIUM} else RISK_MEDIUM
        return replace(self, text=text, action=action, risk=risk)


def normalize_custom_terms(raw: Any) -> list[CustomTerm]:
    """把 ``project.meta['anonymize_terms']`` 的各种写法归一化为 CustomTerm 列表。

    接受字符串列表、``{text/word, action, risk, placeholder}`` 字典列表或
    单个字符串；空串/重复项被忽略，绝不抛异常影响扫描。
    """

    terms: list[CustomTerm] = []
    items: list[Any]
    if raw is None:
        return terms
    if isinstance(raw, (str, dict)):
        items = [raw]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        return terms
    seen: set[str] = set()
    for item in items:
        if isinstance(item, str):
            term = CustomTerm(text=item)
        elif isinstance(item, dict):
            term = CustomTerm(
                text=str(item.get("text") or item.get("word") or item.get("value") or ""),
                action=str(item.get("action") or ACTION_REPLACE),
                risk=str(item.get("risk") or RISK_MEDIUM),
                placeholder=str(item.get("placeholder") or ""),
                category=str(item.get("category") or "custom"),
            )
        else:
            continue
        term = term.normalized()
        if not term.text or len(term.text) < 2 or term.text in seen:
            continue
        seen.add(term.text)
        terms.append(term)
    return terms


def custom_term_rules(terms: list[CustomTerm]) -> list[Rule]:
    """把自定义词转成与内置规则同构的 Rule（字面量转义）。"""

    import re

    rules: list[Rule] = []
    for term in terms:
        rules.append(
            Rule(
                category=term.category or "custom",
                action=term.action,
                pattern=re.escape(term.text),
                risk=term.risk,
                group=0,
                label=term.text,
                placeholder=term.placeholder or PLACEHOLDERS.get("custom", "[敏感信息]"),
            )
        )
    return rules


def all_rules(custom: list[CustomTerm] | None = None) -> list[Rule]:
    """内置规则 + 自定义规则（自定义规则优先匹配长词，避免被短词切碎）。"""

    custom_rules = custom_term_rules(custom or [])
    custom_rules.sort(key=lambda rule: len(rule.pattern), reverse=True)
    return custom_rules + list(BUILTIN_RULES)


def placeholder_for(category: str, custom: str = "") -> str:
    if custom:
        return custom
    return PLACEHOLDERS.get(category, "[敏感信息]")


def category_label(category: str) -> str:
    return CATEGORY_LABELS.get(category, category or "敏感信息")


__all__ = [
    "ACTIONS",
    "ACTION_DELETE",
    "ACTION_KEEP_FLAG",
    "ACTION_REPLACE",
    "BUILTIN_RULES",
    "CATEGORY_LABELS",
    "HIGH_RISK_CATEGORIES",
    "PLACEHOLDERS",
    "RISK_HIGH",
    "RISK_MEDIUM",
    "RULES_VERSION",
    "CustomTerm",
    "Rule",
    "all_rules",
    "category_label",
    "custom_term_rules",
    "normalize_custom_terms",
    "placeholder_for",
]
