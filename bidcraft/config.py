from __future__ import annotations

import base64
import contextvars
import ipaddress
import json
import logging
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

logger = logging.getLogger("bidcraft.config")

#: 请求关联 id（由 HTTP 中间件写入，日志格式自动带上；无请求时为 "-"）。
request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "bidcraft_request_id", default=""
)

#: 后台任务日志关联字段。由 ``jobqueue.execution_context()`` 在 worker 线程里
#: 绑定，``_JobContextFilter`` 读取后写到每条 LogRecord 上；未绑定时统一为 "-"。
JOB_LOG_FIELDS = ("job_id", "kind", "project_id", "worker_id")
_job_log_vars: dict[str, contextvars.ContextVar[str]] = {
    name: contextvars.ContextVar(f"bidcraft_{name}", default="") for name in JOB_LOG_FIELDS
}


def job_log_fields() -> dict[str, str]:
    """当前任务日志字段（未绑定时为 "-"），供日志模板与格式化器共用。"""

    return {name: (_job_log_vars[name].get() or "-") for name in JOB_LOG_FIELDS}


def set_job_log_context(**fields: str) -> dict[str, object]:
    """绑定任务日志字段；返回 token 供 :func:`reset_job_log_context` 复位。"""

    return {
        name: _job_log_vars[name].set(str(fields.get(name) or ""))
        for name in JOB_LOG_FIELDS
    }


def reset_job_log_context(tokens: dict[str, object]) -> None:
    for name, token in tokens.items():
        _job_log_vars[name].reset(token)  # type: ignore[arg-type]

#: 生产环境管理员口令的最短长度与明显占位值。占位口令一律拒绝，避免
#: ``deploy/.env.example`` 里的示例值被直接带上生产。
MIN_ADMIN_PASSWORD_LENGTH = 12
WEAK_ADMIN_PASSWORDS = frozenset(
    {
        "admin",
        "admin123",
        "admin12345",
        "bidcraft",
        "changeme",
        "change-me",
        "change_me",
        "default",
        "letmein",
        "password",
        "password123",
        "placeholder",
        "secret",
        "test",
        "test-admin",
        "your-password",
    }
)

#: 崩溃窗口未结扣费标记（pending_charges）的默认对账 TTL（秒）。
DEFAULT_PENDING_CHARGE_TTL_SECONDS = 1800

#: 上传文件解压后的体积上限（默认 512MB）。``MAX_TENDER_UPLOAD_BYTES`` 只限
#: 压缩后的字节数，一个几十 MB 的 OOXML 压缩包可以声明数 GB 的解压体积，
#: parser 打开时才会 OOM；这个上限在解析前按 ZIP 目录声明值拦截。
DEFAULT_MAX_UNCOMPRESSED_UPLOAD_BYTES = 512 * 1024 * 1024

#: 单份招标文件解析产物的上限。纯计算阶段做确定性截断并留下显式标记，
#: 避免把 GB 级正文写进 SourceFile / 台账。非正数的环境变量统一钳到 1，
#: 绝不静默关闭这些保护。
DEFAULT_MAX_PARSED_CHARS = 8_000_000
DEFAULT_MAX_PARSED_TABLES = 2_000
DEFAULT_MAX_PARSED_PAGES = 5_000

#: PDF 安全边界：单文件大小、单次解析页数与解析子进程超时。
DEFAULT_MAX_PDF_UPLOAD_BYTES = 50 * 1024 * 1024
DEFAULT_PDF_MAX_PAGES = 2_000
DEFAULT_PDF_PARSE_TIMEOUT = 30.0

#: 进程内滑动窗口限流的保守默认值（可通过环境变量调整）。
DEFAULT_RATE_WINDOW_SECONDS = 300
DEFAULT_LOGIN_IP_LIMIT = 60
DEFAULT_LOGIN_GLOBAL_LIMIT = 1000
DEFAULT_SENSITIVE_IP_LIMIT = 30
DEFAULT_SENSITIVE_GLOBAL_LIMIT = 300

#: 资金/限流相关的整数配置。布尔值（bool 是 int 子类）、NaN/inf、负数一律拒绝。
_BILLING_INT_FIELDS = (
    "signup_credits",
    "chapter_cost",
    "rate_limit_window_seconds",
    "rate_limit_login_ip",
    "rate_limit_login_global",
    "rate_limit_sensitive_ip",
    "rate_limit_sensitive_global",
)


def _config_value(config, name: str):
    """同时支持 Settings 实例与纯 dict，便于纯函数测试。"""

    if isinstance(config, dict):
        return config.get(name)
    return getattr(config, name, None)


def validate_billing_config(
    config=None, *, vouchers=None, raise_on_error: bool = False
) -> list[str]:
    """纯校验资金/限流数值与套餐（voucher）ID，不修改入参、不发请求、不记日志。

    返回错误列表；``raise_on_error=True`` 时改为抛 ``ValueError``。NaN/inf、负数、
    布尔伪装成整数，以及重复的套餐/抵扣券 ID 都是配置错误：它们会让充值、扣费或
    限流出现静默的越权/放大。默认配置必须返回空列表。
    """

    if config is None:
        config = globals().get("settings")
    errors: list[str] = []
    for name in _BILLING_INT_FIELDS:
        value = _config_value(config, name)
        if value is None:
            continue
        if isinstance(value, bool):
            errors.append(f"{name} 不能使用布尔值")
            continue
        if isinstance(value, float):
            if not math.isfinite(value):
                errors.append(f"{name} 必须是有限整数")
                continue
            value = int(value)
        elif not isinstance(value, int):
            try:
                value = int(value)
            except (TypeError, ValueError):
                errors.append(f"{name} 必须是整数")
                continue
        if value < 0:
            errors.append(f"{name} 不能为负数")

    sources = []
    if vouchers is not None:
        sources.append(vouchers)
    for key in ("vouchers", "packages", "vip_packages"):
        rows = _config_value(config, key)
        if rows is not None:
            sources.append(rows)
    for rows in sources:
        if isinstance(rows, dict):
            rows = list(rows.keys())
        seen: set[str] = set()
        duplicates: set[str] = set()
        for row in rows:
            identifier = row.get("id") if isinstance(row, dict) else row
            if identifier is None or isinstance(identifier, bool):
                continue
            key = str(identifier).strip()
            if not key:
                continue
            if key in seen:
                duplicates.add(key)
            seen.add(key)
        for key in sorted(duplicates):
            errors.append(f"重复的 voucher/package ID（duplicate id）：{key}")

    if errors and raise_on_error:
        raise ValueError("配置校验失败：" + "；".join(errors))
    return errors


#: 运行环境。仅影响配置校验强度与日志提示，不改变业务行为。
#: - dev/test：缺失可选参数只记 warning，不阻断启动（测试与本地开发）
#: - prod：缺失关键参数（支付/模型/管理员密码）直接阻断启动
ENVIRONMENTS = ("dev", "test", "prod")
DEFAULT_ENV = "dev"


def _env_name() -> str:
    raw = os.getenv("BIDCRAFT_ENV", DEFAULT_ENV).strip().lower()
    return raw if raw in ENVIRONMENTS else DEFAULT_ENV


def _csv_values(value: str) -> set[str]:
    return {item.strip().lower() for item in str(value or "").split(",") if item.strip()}


_LOCAL_PROVIDER_LABELS = frozenset({"ollama", "local", "self_hosted", "self-hosted", "localhost"})


def canonical_parse_llm_endpoint(value: str) -> tuple[str | None, str]:
    """规范化模型 endpoint，拒绝 userinfo/query/fragment/通配符/路径穿越。"""

    raw = str(value or "").strip()
    if not raw:
        return None, "模型 endpoint 为空"
    if any(ch.isspace() for ch in raw) or any(ch in raw for ch in ("*", "\\", "\x00", "\r", "\n")):
        return None, "模型 endpoint 含非法字符或通配符"
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None, "模型 endpoint 无法解析"
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        return None, "模型 endpoint 仅允许 http/https"
    if parsed.username is not None or parsed.password is not None:
        return None, "模型 endpoint 不允许包含用户信息/密码"
    if parsed.query or parsed.fragment:
        return None, "模型 endpoint 不允许 query/fragment"
    try:
        host = (parsed.hostname or "").lower().rstrip(".")
    except ValueError:
        return None, "模型 endpoint host 非法"
    if not host:
        return None, "模型 endpoint 缺少 hostname"
    if any(ch in host for ch in ("/", "\\", "@", " ")):
        return None, "模型 endpoint hostname 非法"
    try:
        port = parsed.port
    except ValueError:
        return None, "模型 endpoint 端口非法"
    default_port = 443 if scheme == "https" else 80
    host_part = f"[{host}]" if ":" in host else host
    netloc = host_part if port in (None, default_port) else f"{host_part}:{port}"
    path = parsed.path or ""
    lowered_path = path.lower()
    if "\\\\" in path or any(part == ".." for part in path.split("/")) or "%2e" in lowered_path or "%2f" in lowered_path:
        return None, "模型 endpoint path 非法"
    path = re.sub(r"/+", "/", path)
    path = "" if path in {"", "/"} else path.rstrip("/")
    return f"{scheme}://{netloc}{path}", ""


def _canonical_endpoint_values(value: str) -> set[str]:
    result: set[str] = set()
    for item in str(value or "").split(","):
        canonical, _error = canonical_parse_llm_endpoint(item)
        if canonical is not None:
            result.add(canonical)
    return result


def _is_loopback_host(host: str) -> bool:
    """仅真实 loopback 地址视为本地；.local/私网/provider 标签不能单独放行。"""

    lowered = (host or "").lower().rstrip(".")
    if lowered == "localhost":
        return True
    try:
        return ipaddress.ip_address(lowered).is_loopback
    except ValueError:
        return False


def _is_loopback_endpoint(base_url: str) -> bool:
    canonical, error = canonical_parse_llm_endpoint(base_url)
    if canonical is None:
        return False
    host = (urlsplit(canonical).hostname or "").lower()
    return _is_loopback_host(host) and not error


def _bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def is_weak_password(value: str) -> bool:
    """明显的占位/弱口令判定（不打印口令本身）。"""

    normalized = (value or "").strip().lower()
    if not normalized:
        return False
    if normalized in WEAK_ADMIN_PASSWORDS:
        return True
    if ("change" in normalized and "me" in normalized) or "placeholder" in normalized:
        return True
    return bool(normalized.isdigit() or len(set(normalized)) <= 2)


def redact_secret(value: str | None, keep: int = 4) -> str:
    """把密钥/口令脱敏成 ``ab****cd`` 形式，用于日志与健康检查展示。

    空值返回空串；短于 ``keep * 2`` 的值全量打码，不泄露长度以外的信息。
    """

    text = value or ""
    if not text:
        return ""
    if len(text) <= keep * 2:
        return "*" * len(text)
    return f"{text[:keep]}{'*' * 4}{text[-keep:]}"


def db_backend(url: str) -> str:
    """从连接串读出方言名，未知/畸形串一律按 sqlite 处理（保守）。"""

    raw = (url or "").strip().lower()
    for prefix in ("postgresql+psycopg", "postgresql+psycopg2", "postgres+psycopg"):
        if raw.startswith(prefix):
            return "postgresql"
    if raw.startswith(("postgresql://", "postgres://", "jdbc:postgresql")):
        return "postgresql"
    return "sqlite"


def normalize_db_url(url: str) -> str:
    """统一 PostgreSQL 连接串的驱动名，便于只安装一个驱动。

    SQLAlchemy 的 ``postgresql://`` 默认走 psycopg2，``postgres://`` 不是合法
    方言名；这里都归一到 ``postgresql+psycopg://``（psycopg 3，``postgres`` extra）。
    SQLite 与其它串原样返回。
    """

    raw = (url or "").strip()
    lowered = raw.lower()
    if lowered.startswith(("postgresql://", "postgres://")):
        return "postgresql+psycopg://" + raw.split("://", 1)[1]
    return raw


def redact_db_url(url: str) -> str:
    """把连接串里的口令打码，用于 /admin/health 与日志，绝不返回明文。"""

    raw = (url or "").strip()
    if not raw:
        return ""
    scheme, sep, rest = raw.partition("://")
    if not sep or "@" not in rest:
        return raw
    userinfo, at, host = rest.rpartition("@")
    if ":" not in userinfo:
        return raw
    user, _colon, _password = userinfo.partition(":")
    return f"{scheme}://{user}:****@{host}" if at else raw


@dataclass(slots=True)
class Settings:
    """Runtime settings.

    Security posture: the process makes no outbound connection unless a model
    endpoint is explicitly configured. There is no telemetry, no analytics and
    no remote error reporting anywhere in this codebase.
    """

    env: str = field(default_factory=_env_name)
    home: Path = field(default_factory=lambda: Path(os.getenv("BIDCRAFT_HOME", ".bidcraft")))
    # 数据库连接串。默认 SQLite；设置 BIDCRAFT_DB_URL 可切到 PostgreSQL。
    db_url: str = field(default_factory=lambda: os.getenv("BIDCRAFT_DB_URL", "").strip())
    model_base_url: str = field(default_factory=lambda: os.getenv("BIDCRAFT_MODEL_BASE_URL", ""))
    model_api_key: str = field(default_factory=lambda: os.getenv("BIDCRAFT_MODEL_API_KEY", ""))
    model_name: str = field(default_factory=lambda: os.getenv("BIDCRAFT_MODEL_NAME", ""))
    model_temperature: float = field(
        default_factory=lambda: float(os.getenv("BIDCRAFT_MODEL_TEMPERATURE", "0.4"))
    )
    model_timeout: float = field(
        default_factory=lambda: float(os.getenv("BIDCRAFT_MODEL_TIMEOUT", "180"))
    )
    plugin_timeout: float = field(
        default_factory=lambda: float(os.getenv("BIDCRAFT_PLUGIN_TIMEOUT", "20"))
    )
    offline: bool = field(default_factory=lambda: _bool("BIDCRAFT_OFFLINE"))
    #: 实质性条款判定是否启用 LLM 语义匹配；默认关闭，完全走本地规则。
    #: 关闭/模型不可用时自动回退 RuleSemanticMatcher，数字与等级仍由约束层裁决。
    verdict_llm: bool = field(default_factory=lambda: _bool("BIDCRAFT_VERDICT_LLM"))
    #: 招标文件解析是否启用大模型抽取；默认开启。未配置模型或调用失败时回退规则
    #: 抽取并在解析提示中明确告知，绝不让解析失败。离线模式下不发外呼。
    parse_llm: bool = field(default_factory=lambda: _bool("BIDCRAFT_PARSE_LLM", True))
    parse_llm_chunk_chars: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_PARSE_LLM_CHUNK_CHARS", "12000"))
    )
    parse_llm_max_chunks: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_PARSE_LLM_MAX_CHUNKS", "12"))
    )
    parse_llm_max_tokens: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_PARSE_LLM_MAX_TOKENS", "4000"))
    )
    #: 数据外发授权（默认拒绝）：第三方云端模型不得在未获明确授权时接收招标文本。
    parse_llm_allow_external: bool = field(
        default_factory=lambda: _bool("BIDCRAFT_PARSE_LLM_ALLOW_EXTERNAL", False)
    )
    parse_llm_allowed_providers: str = field(
        default_factory=lambda: os.getenv("BIDCRAFT_PARSE_LLM_ALLOWED_PROVIDERS", "")
    )
    parse_llm_allowed_models: str = field(
        default_factory=lambda: os.getenv("BIDCRAFT_PARSE_LLM_ALLOWED_MODELS", "")
    )
    parse_llm_allowed_endpoints: str = field(
        default_factory=lambda: os.getenv("BIDCRAFT_PARSE_LLM_ALLOWED_ENDPOINTS", "")
    )
    #: 模型目录发现授权：与正常解析的模型白名单分开。启用外部发现需显式声明
    #: 允许发现的 provider/endpoint 以及 model-discovery 布尔开关。
    model_discovery_allow_external: bool = field(
        default_factory=lambda: _bool("BIDCRAFT_MODEL_DISCOVERY_ALLOW_EXTERNAL", False)
    )
    model_discovery_allowed_providers: str = field(
        default_factory=lambda: os.getenv("BIDCRAFT_MODEL_DISCOVERY_ALLOWED_PROVIDERS", "")
    )
    model_discovery_allowed_endpoints: str = field(
        default_factory=lambda: os.getenv("BIDCRAFT_MODEL_DISCOVERY_ALLOWED_ENDPOINTS", "")
    )
    #: 明确登记的可信自建模型服务 endpoint（可含私网/HTTP 地址）。未登记的私网地址
    #: 一律拒绝，私网不自动等同于可信。
    model_discovery_trusted_private_endpoints: str = field(
        default_factory=lambda: os.getenv("BIDCRAFT_MODEL_DISCOVERY_TRUSTED_PRIVATE_ENDPOINTS", "")
    )
    model_discovery_budget_seconds: float = field(
        default_factory=lambda: float(os.getenv("BIDCRAFT_MODEL_DISCOVERY_BUDGET_SECONDS", "20"))
    )
    model_discovery_request_timeout_seconds: float = field(
        default_factory=lambda: float(os.getenv("BIDCRAFT_MODEL_DISCOVERY_REQUEST_TIMEOUT_SECONDS", "4"))
    )
    model_discovery_max_models: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_MODEL_DISCOVERY_MAX_MODELS", "20"))
    )
    model_discovery_max_concurrency: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_MODEL_DISCOVERY_MAX_CONCURRENCY", "3"))
    )
    model_discovery_max_response_bytes: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_MODEL_DISCOVERY_MAX_RESPONSE_BYTES", "2097152"))
    )
    model_discovery_max_metadata_bytes: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_MODEL_DISCOVERY_MAX_METADATA_BYTES", "262144"))
    )
    #: DNS/CNAME discovery budget. These are stage budgets bounded by the overall
    #: discovery deadline, not independent per-stage allowances.
    model_discovery_dns_timeout_seconds: float = field(
        default_factory=lambda: float(os.getenv("BIDCRAFT_MODEL_DISCOVERY_DNS_TIMEOUT_SECONDS", "2"))
    )
    model_discovery_dns_budget_seconds: float = field(
        default_factory=lambda: float(os.getenv("BIDCRAFT_MODEL_DISCOVERY_DNS_BUDGET_SECONDS", "3"))
    )
    model_discovery_dns_max_depth: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_MODEL_DISCOVERY_DNS_MAX_DEPTH", "8"))
    )
    model_discovery_dns_max_addresses: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_MODEL_DISCOVERY_DNS_MAX_ADDRESSES", "32"))
    )

    def parse_llm_authorization(self, endpoint: object | None) -> tuple[bool, str]:
        """统一模型外发授权判定（fail-closed）。

        第一层：全局开关与 parse_llm 开关；
        本地模型：仅真实 loopback（localhost/127.0.0.0/8/::1）默认允许；
        外部模型：必须 allow_external=true，且 provider/model/endpoint 三项白名单
        全部非空并逐项严格匹配；provider 标签不能把公网 URL 冒充为本地模型。
        """

        if self.offline or not getattr(self, "parse_llm", True):
            return False, "离线模式或大模型解析已关闭"
        if endpoint is None or not getattr(endpoint, "model_configured", False):
            return False, "模型端点未配置"
        raw_url = str(getattr(endpoint, "model_base_url", "") or "").strip()
        canonical, error = canonical_parse_llm_endpoint(raw_url)
        if canonical is None:
            return False, error
        provider = str(getattr(endpoint, "provider", "openai") or "openai").strip().lower()
        model_name = str(getattr(endpoint, "model_name", "") or "").strip()
        host = (urlsplit(canonical).hostname or "").lower()
        if _is_loopback_host(host):
            return True, ""
        if provider in _LOCAL_PROVIDER_LABELS:
            return False, "非 loopback endpoint 不得声明 local/ollama/self_hosted provider"
        if not bool(getattr(self, "parse_llm_allow_external", False)):
            return False, "未授权向外部模型发送招标文本（BIDCRAFT_PARSE_LLM_ALLOW_EXTERNAL=false）"
        allowed_providers = _csv_values(self.parse_llm_allowed_providers)
        allowed_models = _csv_values(self.parse_llm_allowed_models)
        allowed_endpoint_raw = [
            item.strip() for item in str(self.parse_llm_allowed_endpoints or "").split(",") if item.strip()
        ]
        if not allowed_providers:
            return False, "外部模型 provider 白名单为空"
        if provider not in allowed_providers:
            return False, f"provider 不在白名单: {provider}"
        if not allowed_models:
            return False, "外部模型 model 白名单为空"
        if model_name.lower() not in allowed_models:
            return False, f"model 不在白名单: {model_name}"
        if not allowed_endpoint_raw:
            return False, "外部模型 endpoint 白名单为空"
        allowed_endpoints: set[str] = set()
        for item in allowed_endpoint_raw:
            canonical_item, _item_error = canonical_parse_llm_endpoint(item)
            if canonical_item is not None:
                allowed_endpoints.add(canonical_item)
        if not allowed_endpoints:
            return False, "外部模型 endpoint 白名单无合法条目"
        if canonical not in allowed_endpoints:
            return False, f"endpoint 不在白名单: {canonical}"
        return True, ""

    def parse_llm_external_authorized(self, endpoint: object | None) -> bool:
        """兼容旧调用：返回严格授权判定的布尔结果。"""

        allowed, _reason = self.parse_llm_authorization(endpoint)
        return allowed

    def model_discovery_authorization(
        self, provider: str, base_url: str
    ) -> tuple[bool, str]:
        """模型目录发现授权（与解析模型使用授权分开，fail-closed）。

        本地 loopback 默认允许；私网仅允许显式登记的可信 endpoint；公网/外部 endpoint
        必须满足 discovery 总开关、非空 provider/endpoint 白名单且精确匹配。另需
        BIDCRAFT_MODEL_DISCOVERY_ALLOW_EXTERNAL=true 作为显式 discovery 授权声明，
        目录发现授权不会自动扩大为生产解析授权。
        """

        if self.offline:
            return False, "离线模式禁止模型发现外呼"
        canonical, error = canonical_parse_llm_endpoint(base_url)
        if canonical is None:
            return False, error
        key = str(provider or "").strip().lower()
        host = (urlsplit(canonical).hostname or "").lower()
        if _is_loopback_host(host):
            return True, ""
        trusted_private = _canonical_endpoint_values(self.model_discovery_trusted_private_endpoints)
        if canonical in trusted_private:
            return True, ""
        if key in _LOCAL_PROVIDER_LABELS:
            return False, "非本地 endpoint 不得声明 local/ollama/self_hosted provider"
        if not bool(getattr(self, "model_discovery_allow_external", False)):
            return False, "未授权模型目录外部发现（BIDCRAFT_MODEL_DISCOVERY_ALLOW_EXTERNAL=false）"
        allowed_providers = _csv_values(self.model_discovery_allowed_providers)
        if not allowed_providers:
            return False, "模型发现 provider 白名单为空"
        if key not in allowed_providers:
            return False, f"模型发现 provider 不在白名单: {key}"
        allowed_endpoints = _canonical_endpoint_values(self.model_discovery_allowed_endpoints)
        if not allowed_endpoints:
            return False, "模型发现 endpoint 白名单为空"
        if canonical not in allowed_endpoints:
            return False, f"模型发现 endpoint 不在白名单: {canonical}"
        return True, ""

    def model_discovery_external_allowed(self, provider: str, base_url: str) -> bool:
        allowed, _reason = self.model_discovery_authorization(provider, base_url)
        return allowed

    admin_username: str = field(default_factory=lambda: os.getenv("BIDCRAFT_ADMIN_USER", "admin"))
    admin_password: str = field(default_factory=lambda: os.getenv("BIDCRAFT_ADMIN_PASSWORD", ""))
    session_days: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_SESSION_DAYS", "7"))
    )
    secure_cookie: bool = field(default_factory=lambda: _bool("BIDCRAFT_SECURE_COOKIE"))
    docs_enabled: bool = field(default_factory=lambda: _bool("BIDCRAFT_DOCS_ENABLED"))
    #: ``minimal`` / ``public`` → 公开探活只返回最小字段；其它值（如 private/full）
    #: 认为仅供内网使用，/health 才附带版本、绝对路径与库内计数。无论取值如何，
    #: /health 本身始终可达，供容器/负载均衡探活。
    health_public: bool = field(
        default_factory=lambda: os.getenv("BIDCRAFT_HEALTH_PUBLIC", "minimal")
        .strip().lower()
        in {"minimal", "public"}
    )
    #: 反向代理后面才开启：信任 X-Forwarded-For 作为客户端 IP（限流与审计用）。
    #: 直连部署保持关闭，避免伪造 IP 绕过限流。
    trust_proxy: bool = field(default_factory=lambda: _bool("BIDCRAFT_TRUST_PROXY"))
    #: CSRF 校验额外接受的公开 Origin（逗号分隔，如 https://a.example,https://b.example）。
    #: 同源判定仍优先；这里只用于反代/多域名场景，且仅在请求带 Cookie 的状态变更时生效。
    public_origin: str = field(default_factory=lambda: os.getenv("BIDCRAFT_PUBLIC_ORIGIN", ""))
    #: 内置备份额外打包的数据目录（相对 BIDCRAFT_HOME，逗号分隔）；设为空串可关闭。
    backup_data_dirs: str = field(
        default_factory=lambda: os.getenv("BIDCRAFT_BACKUP_DIRS", "projects,packages,output,docs")
    )
    #: 多实例（PostgreSQL）部署须在所有进程使用同一个 Fernet 主密钥。默认仍从
    #: BIDCRAFT_HOME/secret.key 读取；设置本变量则优先使用环境变量（不落盘）。
    secret_key: str = field(default_factory=lambda: os.getenv("BIDCRAFT_SECRET_KEY", "").strip())
    #: 基础日志：text 为带时间与请求 id 的普通格式，json 为单行结构化输出。
    log_level: str = field(
        default_factory=lambda: os.getenv("BIDCRAFT_LOG_LEVEL", "INFO").strip().upper()
    )
    log_format: str = field(
        default_factory=lambda: os.getenv("BIDCRAFT_LOG_FORMAT", "text").strip().lower()
    )
    #: 认证敏感端点的进程内滑动窗口限流。只在单进程内生效，多 worker 请配合
    #: 反向代理层限流；默认值特意留足余量，不影响压测与既有客户端。
    rate_limit_enabled: bool = field(default_factory=lambda: _bool("BIDCRAFT_RATE_LIMIT", True))
    rate_limit_window_seconds: int = field(
        default_factory=lambda: int(
            os.getenv("BIDCRAFT_RATE_WINDOW_SECONDS", str(DEFAULT_RATE_WINDOW_SECONDS))
        )
    )
    rate_limit_login_ip: int = field(
        default_factory=lambda: int(
            os.getenv("BIDCRAFT_RATE_LOGIN_IP", str(DEFAULT_LOGIN_IP_LIMIT))
        )
    )
    rate_limit_login_global: int = field(
        default_factory=lambda: int(
            os.getenv("BIDCRAFT_RATE_LOGIN_GLOBAL", str(DEFAULT_LOGIN_GLOBAL_LIMIT))
        )
    )
    rate_limit_sensitive_ip: int = field(
        default_factory=lambda: int(
            os.getenv("BIDCRAFT_RATE_SENSITIVE_IP", str(DEFAULT_SENSITIVE_IP_LIMIT))
        )
    )
    rate_limit_sensitive_global: int = field(
        default_factory=lambda: int(
            os.getenv("BIDCRAFT_RATE_SENSITIVE_GLOBAL", str(DEFAULT_SENSITIVE_GLOBAL_LIMIT))
        )
    )
    wechat_app_id: str = field(default_factory=lambda: os.getenv("BIDCRAFT_WECHAT_APP_ID", ""))
    wechat_app_secret: str = field(
        default_factory=lambda: os.getenv("BIDCRAFT_WECHAT_APP_SECRET", "")
    )
    wechat_redirect_uri: str = field(
        default_factory=lambda: os.getenv("BIDCRAFT_WECHAT_REDIRECT_URI", "")
    )
    wechat_mock: bool = field(default_factory=lambda: _bool("BIDCRAFT_WECHAT_MOCK"))
    wechat_pay_mch_id: str = field(
        default_factory=lambda: os.getenv("BIDCRAFT_WECHAT_PAY_MCH_ID", "")
    )
    wechat_pay_serial_no: str = field(
        default_factory=lambda: os.getenv("BIDCRAFT_WECHAT_PAY_SERIAL_NO", "")
    )
    wechat_pay_private_key: str = field(
        default_factory=lambda: os.getenv("BIDCRAFT_WECHAT_PAY_PRIVATE_KEY", "")
    )
    wechat_pay_platform_cert: str = field(
        default_factory=lambda: os.getenv("BIDCRAFT_WECHAT_PAY_PLATFORM_CERT", "")
    )
    # 微信支付平台证书序列号；回调头 wechatpay-serial 必须与此一致。
    wechat_pay_platform_serial_no: str = field(
        default_factory=lambda: os.getenv("BIDCRAFT_WECHAT_PAY_PLATFORM_SERIAL_NO", "")
    )
    wechat_pay_apiv3_key: str = field(
        default_factory=lambda: os.getenv("BIDCRAFT_WECHAT_PAY_APIV3_KEY", "")
    )
    wechat_pay_notify_url: str = field(
        default_factory=lambda: os.getenv("BIDCRAFT_WECHAT_PAY_NOTIFY_URL", "")
    )
    wechat_pay_mock: bool = field(default_factory=lambda: _bool("BIDCRAFT_WECHAT_PAY_MOCK"))
    signup_credits: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_SIGNUP_CREDITS", "20"))
    )
    chapter_cost: int = field(default_factory=lambda: int(os.getenv("BIDCRAFT_CHAPTER_COST", "1")))
    max_concurrent_jobs: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_MAX_JOBS", "2"))
    )
    # DB 驱动任务队列：全局排队上限与单用户排队配额（背压），0 表示不限制。
    max_queued_jobs: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_MAX_QUEUED_JOBS", "100"))
    )
    max_user_queued_jobs: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_MAX_USER_QUEUED_JOBS", "10"))
    )
    # 任务租约：认领后 lease_expires_at=now+lease；心跳每 heartbeat 秒续期。
    job_lease_seconds: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_JOB_LEASE_SECONDS", "180"))
    )
    job_heartbeat_seconds: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_JOB_HEARTBEAT_SECONDS", "60"))
    )
    # 失败/中断后的最大认领次数（含首次），超过则失败。
    job_max_attempts: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_JOB_MAX_ATTEMPTS", "3"))
    )
    # 崩溃窗口未结扣费的对账 TTL：按 marker.updated_at（同步生成由 heartbeat 续期）
    # 判定，只有停止心跳且超过此时长的 pending 才退还；不再按项目级在途任务误判。
    # 启动恢复、worker reaper 周期扫描与 `bidcraft reconcile-charges` 都使用此值。
    pending_charge_ttl_seconds: int = field(
        default_factory=lambda: int(
            os.getenv("BIDCRAFT_PENDING_CHARGE_TTL", str(DEFAULT_PENDING_CHARGE_TTL_SECONDS))
        )
    )
    # 生成租约寿命与心跳间隔。心跳必须显著快于 TTL，否则 Reclaim 可能在两次
    # 心跳之间误判活跃任务；间隔由 __post_init__ 限制在 TTL//3 以内。
    generation_lease_ttl_seconds: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_GENERATION_LEASE_TTL", "1800"))
    )
    generation_heartbeat_interval_seconds: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_GENERATION_HEARTBEAT_INTERVAL", "60"))
    )
    # 是否在提交任务时于本进程拉起 worker。单进程（bidcraft serve）保持 True；
    # API/Worker 分离部署时设 BIDCRAFT_EMBEDDED_WORKERS=0，API 进程只入队不执行，
    # 由独立的 `bidcraft worker` 进程认领任务。
    embedded_workers: bool = field(
        default_factory=lambda: _bool("BIDCRAFT_EMBEDDED_WORKERS", True)
    )
    # 优雅退出：SIGTERM 后等待在途任务在检查点收尾的最长时间（秒）。
    shutdown_grace_seconds: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_SHUTDOWN_GRACE_SECONDS", "30"))
    )
    ocr_enabled: bool = field(default_factory=lambda: _bool("BIDCRAFT_OCR", True))
    mineru_url: str = field(default_factory=lambda: os.getenv("BIDCRAFT_MINERU_URL", "").strip())
    mineru_enabled: bool = field(default_factory=lambda: _bool("BIDCRAFT_MINERU", True))
    mineru_timeout: float = field(
        default_factory=lambda: float(os.getenv("BIDCRAFT_MINERU_TIMEOUT", "180"))
    )
    ocr_languages: str = field(
        default_factory=lambda: os.getenv("BIDCRAFT_OCR_LANGS", "chi_sim+eng")
    )
    ocr_dpi: int = field(default_factory=lambda: int(os.getenv("BIDCRAFT_OCR_DPI", "300")))
    ocr_timeout: float = field(
        default_factory=lambda: float(os.getenv("BIDCRAFT_OCR_TIMEOUT", "120"))
    )
    ocr_max_pages: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_OCR_MAX_PAGES", "100"))
    )
    ocr_tesseract_cmd: str = field(
        default_factory=lambda: os.getenv("BIDCRAFT_TESSERACT", "tesseract")
    )
    ocr_pdftoppm_cmd: str = field(
        default_factory=lambda: os.getenv("BIDCRAFT_PDFTOPPM", "pdftoppm")
    )
    image_words_per_image: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_IMAGE_WORDS_PER_IMAGE", "3000"))
    )
    image_max_per_chapter: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_IMAGE_MAX_PER_CHAPTER", "4"))
    )
    kb_vector_enabled: bool = field(
        default_factory=lambda: _bool("BIDCRAFT_KB_VECTOR", True)
    )
    kb_vector_weight: float = field(
        default_factory=lambda: float(os.getenv("BIDCRAFT_KB_VECTOR_WEIGHT", "0.6"))
    )
    kb_vector_min_score: float = field(
        default_factory=lambda: float(os.getenv("BIDCRAFT_KB_VECTOR_MIN_SCORE", "0.1"))
    )
    kb_vector_max_chunks: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_KB_VECTOR_MAX_CHUNKS", "4000"))
    )
    kb_vector_batch: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_KB_VECTOR_BATCH", "16"))
    )
    #: 模型级重排（第二级）：对算法粗排的候选用 cross-encoder 精排。
    #: 未配置重排模型时整个阶段静默跳过，行为与旧版一致。
    kb_rerank_enabled: bool = field(
        default_factory=lambda: _bool("BIDCRAFT_KB_RERANK", True)
    )
    #: 送入重排模型的候选数上限（漏斗第一层的 top-N），控制延迟与成本。
    kb_rerank_candidates: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_KB_RERANK_CANDIDATES", "20"))
    )
    #: 重排后最多保留的片段数；0 表示沿用调用方的 limit。
    kb_rerank_top_n: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_KB_RERANK_TOP_N", "0"))
    )
    #: Reranker 输入预算：单候选最大字符数、单请求总字符数、单批最多候选数。
    kb_rerank_max_chars_per_doc: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_KB_RERANK_MAX_CHARS_PER_DOC", "1200"))
    )
    kb_rerank_max_total_chars: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_KB_RERANK_MAX_TOTAL_CHARS", "6000"))
    )
    kb_rerank_max_batch_candidates: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_KB_RERANK_MAX_BATCH_CANDIDATES", "8"))
    )
    #: 进程级并发上限，避免多个请求同时压垮模型服务。
    kb_rerank_max_concurrency: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_KB_RERANK_MAX_CONCURRENCY", "2"))
    )
    #: 连接与读取超时分别限制，整体读取上限仍受模型自身 timeout 约束。
    kb_rerank_connect_timeout: float = field(
        default_factory=lambda: float(os.getenv("BIDCRAFT_KB_RERANK_CONNECT_TIMEOUT", "3"))
    )
    kb_rerank_read_timeout: float = field(
        default_factory=lambda: float(os.getenv("BIDCRAFT_KB_RERANK_READ_TIMEOUT", "10"))
    )
    #: 单次请求的 JSON 体积上限（按 UTF-8 字节计）。
    kb_rerank_max_request_bytes: int = field(
        default_factory=lambda: int(os.getenv("BIDCRAFT_KB_RERANK_MAX_REQUEST_BYTES", "1048576"))
    )
    #: 上传包解压后允许的最大体积（按 ZIP 目录里的 file_size 求和）。
    max_uncompressed_upload_bytes: int = field(
        default_factory=lambda: int(
            os.getenv(
                "BIDCRAFT_MAX_UNCOMPRESSED_UPLOAD_BYTES",
                str(DEFAULT_MAX_UNCOMPRESSED_UPLOAD_BYTES),
            )
        )
    )
    #: 解析产物的字符/表格/页上限；超出时确定性截断并记录警告。
    max_parsed_chars: int = field(
        default_factory=lambda: int(
            os.getenv("BIDCRAFT_MAX_PARSED_CHARS", str(DEFAULT_MAX_PARSED_CHARS))
        )
    )
    max_parsed_tables: int = field(
        default_factory=lambda: int(
            os.getenv("BIDCRAFT_MAX_PARSED_TABLES", str(DEFAULT_MAX_PARSED_TABLES))
        )
    )
    max_parsed_pages: int = field(
        default_factory=lambda: int(
            os.getenv("BIDCRAFT_MAX_PARSED_PAGES", str(DEFAULT_MAX_PARSED_PAGES))
        )
    )
    #: 单个 PDF 文件的大小上限与内置解析器页数/超时限制（防止恶意 PDF 耗尽资源）。
    max_pdf_upload_bytes: int = field(
        default_factory=lambda: int(
            os.getenv("BIDCRAFT_MAX_PDF_UPLOAD_BYTES", str(DEFAULT_MAX_PDF_UPLOAD_BYTES))
        )
    )
    pdf_max_pages: int = field(
        default_factory=lambda: int(
            os.getenv("BIDCRAFT_PDF_MAX_PAGES", str(DEFAULT_PDF_MAX_PAGES))
        )
    )
    pdf_parse_timeout: float = field(
        default_factory=lambda: float(
            os.getenv("BIDCRAFT_PDF_PARSE_TIMEOUT", str(DEFAULT_PDF_PARSE_TIMEOUT))
        )
    )

    def __post_init__(self) -> None:
        # 先校验原始输入：负数/NaN/inf/bool 不能被后面的 clamp 静默洗白。
        validate_billing_config(self, raise_on_error=True)
        self.home = Path(self.home).expanduser().resolve()
        self.ocr_dpi = max(72, min(600, self.ocr_dpi))
        self.ocr_max_pages = max(0, self.ocr_max_pages)
        self.image_words_per_image = max(500, min(20000, self.image_words_per_image))
        self.image_max_per_chapter = max(1, min(12, self.image_max_per_chapter))
        self.kb_vector_weight = max(0.0, min(1.0, self.kb_vector_weight))
        self.kb_vector_min_score = max(0.0, min(1.0, self.kb_vector_min_score))
        self.kb_vector_max_chunks = max(0, self.kb_vector_max_chunks)
        self.kb_vector_batch = max(1, min(64, self.kb_vector_batch))
        self.kb_rerank_candidates = max(1, min(200, self.kb_rerank_candidates))
        self.kb_rerank_top_n = max(0, min(100, self.kb_rerank_top_n))
        self.kb_rerank_max_chars_per_doc = max(1, min(20000, self.kb_rerank_max_chars_per_doc))
        self.kb_rerank_max_total_chars = max(
            self.kb_rerank_max_chars_per_doc,
            min(200000, self.kb_rerank_max_total_chars),
        )
        self.kb_rerank_max_batch_candidates = max(1, min(200, self.kb_rerank_max_batch_candidates))
        self.kb_rerank_max_concurrency = max(1, min(16, self.kb_rerank_max_concurrency))
        self.kb_rerank_connect_timeout = max(0.1, min(60.0, self.kb_rerank_connect_timeout))
        self.kb_rerank_read_timeout = max(0.1, min(120.0, self.kb_rerank_read_timeout))
        self.kb_rerank_max_request_bytes = max(1024, min(16 * 1024 * 1024, self.kb_rerank_max_request_bytes))
        # 解析/解压保护一律至少为 1：非法或 0 值不能变成「无限制」。
        self.parse_llm_chunk_chars = max(2000, min(60000, int(self.parse_llm_chunk_chars)))
        self.parse_llm_max_chunks = max(1, min(64, int(self.parse_llm_max_chunks)))
        self.parse_llm_max_tokens = max(256, min(16000, int(self.parse_llm_max_tokens)))
        self.model_discovery_budget_seconds = max(1.0, min(60.0, float(self.model_discovery_budget_seconds)))
        self.model_discovery_request_timeout_seconds = max(
            0.5, min(10.0, float(self.model_discovery_request_timeout_seconds))
        )
        self.model_discovery_max_models = max(1, min(50, int(self.model_discovery_max_models)))
        self.model_discovery_max_concurrency = max(
            1, min(5, int(self.model_discovery_max_concurrency))
        )
        self.model_discovery_max_response_bytes = max(
            1024, min(5 * 1024 * 1024, int(self.model_discovery_max_response_bytes))
        )
        self.model_discovery_max_metadata_bytes = max(
            1024, min(512 * 1024, int(self.model_discovery_max_metadata_bytes))
        )
        self.model_discovery_dns_timeout_seconds = max(
            0.5, min(3.0, float(self.model_discovery_dns_timeout_seconds))
        )
        self.model_discovery_dns_budget_seconds = max(
            1.0, min(5.0, float(self.model_discovery_dns_budget_seconds))
        )
        self.model_discovery_dns_max_depth = max(1, min(16, int(self.model_discovery_dns_max_depth)))
        self.model_discovery_dns_max_addresses = max(
            1, min(64, int(self.model_discovery_dns_max_addresses))
        )
        self.max_uncompressed_upload_bytes = max(1, int(self.max_uncompressed_upload_bytes))
        self.max_parsed_chars = max(1, int(self.max_parsed_chars))
        self.max_parsed_tables = max(1, int(self.max_parsed_tables))
        self.max_parsed_pages = max(1, int(self.max_parsed_pages))
        self.max_pdf_upload_bytes = max(1, int(self.max_pdf_upload_bytes))
        self.pdf_max_pages = max(1, min(10000, int(self.pdf_max_pages)))
        self.pdf_parse_timeout = max(0.1, min(300.0, float(self.pdf_parse_timeout)))
        self.plugin_timeout = max(5.0, min(120.0, self.plugin_timeout))
        self.pending_charge_ttl_seconds = max(0, self.pending_charge_ttl_seconds)
        self.generation_lease_ttl_seconds = max(60, self.generation_lease_ttl_seconds)
        self.generation_heartbeat_interval_seconds = max(
            1,
            min(
                self.generation_heartbeat_interval_seconds,
                self.generation_lease_ttl_seconds // 3,
            ),
        )
        self.rate_limit_window_seconds = max(1, min(3600, self.rate_limit_window_seconds))
        for name in (
            "rate_limit_login_ip",
            "rate_limit_login_global",
            "rate_limit_sensitive_ip",
            "rate_limit_sensitive_global",
        ):
            setattr(self, name, max(1, int(getattr(self, name))))
        self.log_level = self.log_level if self.log_level in {
            "CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "NOTSET"
        } else "INFO"
        self.log_format = self.log_format if self.log_format in {"text", "json"} else "text"
        if not self.db_url:
            self.db_url = f"sqlite+pysqlite:///{self.home / 'bidcraft.db'}"
        self.db_url = normalize_db_url(self.db_url)

    @property
    def db_backend(self) -> str:
        """``sqlite`` / ``postgresql``；用于方言分支与运维展示。"""

        return db_backend(self.db_url)

    @property
    def is_postgres(self) -> bool:
        return self.db_backend == "postgresql"

    @property
    def db_url_display(self) -> str:
        """脱敏后的连接串（隐藏口令），供健康检查与日志展示。"""

        return redact_db_url(self.db_url)

    @property
    def public_origins(self) -> tuple[str, ...]:
        """规范化后的公开 Origin 列表（去空格/尾斜杠/统一小写）。"""

        return tuple(
            item.strip().rstrip("/").lower()
            for item in self.public_origin.split(",")
            if item.strip()
        )

    @property
    def backup_data_dirs_list(self) -> list[str]:
        """需要随备份打包的数据目录名（相对 BIDCRAFT_HOME）。"""

        return [
            item.strip().strip("/\\")
            for item in self.backup_data_dirs.split(",")
            if item.strip()
        ]

    @property
    def backup_dirs(self) -> list[str]:
        """``backup_data_dirs_list`` 的短别名。"""

        return self.backup_data_dirs_list

    @property
    def model_configured(self) -> bool:
        return bool(self.model_base_url and self.model_name and not self.offline)

    def project_dir(self, project_id: str) -> Path:
        path = self.home / "projects" / project_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    # ---------------------------------------------------------- 启动校验
    def _pay_configured(self) -> bool:
        """微信支付是否声称已接入（未走 mock 且至少有一个支付参数）。"""

        return not self.wechat_pay_mock and bool(
            self.wechat_pay_mch_id
            or self.wechat_pay_serial_no
            or self.wechat_pay_private_key
            or self.wechat_pay_apiv3_key
        )

    def _pay_missing(self) -> list[str]:
        fields = {
            "BIDCRAFT_WECHAT_PAY_MCH_ID": self.wechat_pay_mch_id,
            "BIDCRAFT_WECHAT_PAY_SERIAL_NO": self.wechat_pay_serial_no,
            "BIDCRAFT_WECHAT_PAY_PRIVATE_KEY": self.wechat_pay_private_key,
            "BIDCRAFT_WECHAT_PAY_PLATFORM_CERT": self.wechat_pay_platform_cert,
            "BIDCRAFT_WECHAT_PAY_APIV3_KEY": self.wechat_pay_apiv3_key,
            "BIDCRAFT_WECHAT_PAY_NOTIFY_URL": self.wechat_pay_notify_url,
        }
        return [name for name, value in fields.items() if not value]

    def validate(self) -> tuple[list[str], list[str]]:
        """返回 ``(errors, warnings)``，不抛异常、不打印，便于测试与复用。

        覆盖三类启动期就能发现的问题：模型参数、支付参数、管理员口令。
        校验刻意保持"保守"——只校验齐全性，不校验可达性（不发起任何网络请求）。
        """

        errors: list[str] = []
        warnings: list[str] = []
        errors.extend(validate_billing_config(self, raise_on_error=False))
        if self.env not in ENVIRONMENTS:
            warnings.append(f"BIDCRAFT_ENV={self.env!r} 无效，已按 {DEFAULT_ENV} 处理")
        if self.env == "prod":
            if self.wechat_mock:
                errors.append("生产环境禁止开启 BIDCRAFT_WECHAT_MOCK")
            if self.wechat_pay_mock:
                errors.append("生产环境禁止开启 BIDCRAFT_WECHAT_PAY_MOCK")
            if not self.offline and not (self.model_base_url and self.model_name):
                errors.append("生产环境未配置模型（BIDCRAFT_MODEL_BASE_URL / BIDCRAFT_MODEL_NAME）")
            if not self.admin_password:
                errors.append("生产环境必须设置管理员口令 BIDCRAFT_ADMIN_PASSWORD")
            elif len(self.admin_password) < MIN_ADMIN_PASSWORD_LENGTH:
                errors.append(
                    f"生产环境管理员口令 BIDCRAFT_ADMIN_PASSWORD 至少 {MIN_ADMIN_PASSWORD_LENGTH} 位"
                )
            elif is_weak_password(self.admin_password):
                errors.append("生产环境管理员口令 BIDCRAFT_ADMIN_PASSWORD 不能使用占位/弱口令")
            if self.secret_key:
                try:
                    raw_key = base64.urlsafe_b64decode(self.secret_key.encode("ascii"))
                except (ValueError, UnicodeEncodeError):
                    raw_key = b""
                if len(raw_key) != 32:
                    errors.append("BIDCRAFT_SECRET_KEY 必须是 32 字节 Fernet 密钥的 base64 编码")
            if not self.is_postgres:
                warnings.append(
                    "SQLite 为单写者：多 worker/多实例部署必须使用 PostgreSQL（BIDCRAFT_DB_URL）"
                )
            elif not self.secret_key:
                warnings.append(
                    "PostgreSQL 多实例须共享同一 secret.key，或统一设置 BIDCRAFT_SECRET_KEY"
                )
            if self._pay_configured():
                missing = self._pay_missing()
                if missing:
                    errors.append("生产环境微信支付参数不全：" + "、".join(missing))
            if not self.secure_cookie:
                warnings.append("生产环境建议开启 BIDCRAFT_SECURE_COOKIE（需 HTTPS）")
        else:
            if not self.offline and not self.model_configured:
                warnings.append("模型未配置，章节生成将走降级路径")
            if self._pay_configured() and self._pay_missing():
                warnings.append("微信支付参数不全，支付功能不可用")
            if not self.admin_password:
                warnings.append("未设置 BIDCRAFT_ADMIN_PASSWORD，将使用初始化口令")
            elif is_weak_password(self.admin_password):
                warnings.append("BIDCRAFT_ADMIN_PASSWORD 看起来是占位口令，请换成强口令")
        return errors, warnings

    def safe_dict(self) -> dict[str, object]:
        """配置脱敏视图，供 /admin/health 展示；绝不返回明文密钥。"""

        return {
            "env": self.env,
            "home": str(self.home),
            "db_backend": self.db_backend,
            "db_url": self.db_url_display,
            "offline": self.offline,
            "model_base_url": self.model_base_url,
            "model_name": self.model_name,
            "model_api_key": redact_secret(self.model_api_key),
            "wechat_pay": self._pay_configured(),
            "wechat_pay_mch_id": self.wechat_pay_mch_id,
            "wechat_pay_apiv3_key": redact_secret(self.wechat_pay_apiv3_key),
            "wechat_pay_private_key": redact_secret(self.wechat_pay_private_key),
            "wechat_app_secret": redact_secret(self.wechat_app_secret),
        }


def validate_startup(config: Settings | None = None) -> None:
    """启动期校验：dev/test 记 warning；prod 关键项缺失直接阻断。

    只依赖 ``config.validate()`` 的纯结果，便于单独测试。被 ``create_app()`` 调用。
    """

    config = config or settings
    errors, warnings = config.validate()
    for message in warnings:
        logger.warning("配置检查：%s", message)
    if errors:
        raise RuntimeError("启动配置校验失败：" + "；".join(errors))


settings = Settings()


def authorize_parse_llm_request(
    endpoint: object | None, *, settings_obj: Settings | None = None
) -> tuple[bool, str]:
    """统一模型调用授权入口：调用方不得自行判断 provider 标签或白名单。"""

    active = settings_obj or settings
    return active.parse_llm_authorization(endpoint)


def authorize_model_discovery_request(
    provider: str, base_url: str, *, settings_obj: Settings | None = None
) -> tuple[bool, str]:
    """模型发现出站统一授权入口（fail-closed，独立于生产解析授权）。

    本地 loopback 默认允许；私网仅允许显式登记的可信 endpoint；公网 endpoint
    必须同时满足 discovery 总开关及非空 provider/endpoint 精确白名单。
    """

    active = settings_obj or settings
    if active.offline:
        return False, "离线模式禁止模型发现外呼"
    canonical, error = canonical_parse_llm_endpoint(base_url)
    if canonical is None:
        return False, error
    host = (urlsplit(canonical).hostname or "").lower()
    if _is_loopback_host(host):
        return True, ""
    trusted_private = _canonical_endpoint_values(active.model_discovery_trusted_private_endpoints)
    if canonical in trusted_private:
        return True, ""
    # Discovery has its own explicit external switch and provider/endpoint
    # whitelists. A parsing whitelist must never implicitly authorize discovery:
    # reading the model catalog is a separate consent boundary.
    return active.model_discovery_authorization(provider, base_url)


class DiscoveryEndpoint:
    """Tiny endpoint adapter used only for authorization decisions."""

    __slots__ = ("model_base_url", "model_name", "provider")

    def __init__(self, *, model_base_url: str, model_name: str, provider: str):
        self.model_base_url = model_base_url
        self.model_name = model_name
        self.provider = provider

    @property
    def model_configured(self) -> bool:
        return bool(self.model_base_url and self.model_name)


class _RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "request_id"):
            record.request_id = request_id_var.get() or "-"
        return True


class _JobContextFilter(logging.Filter):
    """把 ``execution_context()`` 绑定的任务字段写到每条 LogRecord 上。"""

    def filter(self, record: logging.LogRecord) -> bool:
        for name, value in job_log_fields().items():
            if not hasattr(record, name):
                setattr(record, name, value)
        return True


class _JsonFormatter(logging.Formatter):
    """最小结构化格式：单行 JSON，不依赖第三方日志库。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "request_id": getattr(record, "request_id", "-"),
            "message": record.getMessage(),
        }
        # 任务字段由 _JobContextFilter 注入；调用方显式传入的 extra 优先。
        for name in JOB_LOG_FIELDS:
            payload[name] = getattr(record, name, "-") or "-"
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


_logging_configured = False


def configure_logging() -> None:
    """配置根日志一次；后续 create_app() 只更新级别/格式，不重复挂 handler。"""

    global _logging_configured
    root = logging.getLogger()
    level = getattr(logging, settings.log_level, logging.INFO)
    if settings.log_format == "json":
        formatter: logging.Formatter = _JsonFormatter()
    else:
        formatter = logging.Formatter(
            "%(asctime)s %(levelname)-7s %(name)s [req=%(request_id)s] %(message)s"
        )
    if not _logging_configured:
        handler = logging.StreamHandler()
        handler.setFormatter(formatter)
        handler.addFilter(_RequestIdFilter())
        handler.addFilter(_JobContextFilter())
        handler._bidcraft = True  # type: ignore[attr-defined] - 标记自有 handler
        root.addHandler(handler)
        _logging_configured = True
    else:
        for existing in root.handlers:
            if getattr(existing, "_bidcraft", False):
                existing.setFormatter(formatter)
    root.setLevel(level)


def set_request_id(value: str) -> object:
    return request_id_var.set(value)


def reset_request_id(token: object) -> None:
    request_id_var.reset(token)  # type: ignore[arg-type]


def reload_settings() -> Settings:
    global settings
    settings = Settings()
    return settings
