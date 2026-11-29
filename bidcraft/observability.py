"""最小可观测性层：进程内计数/固定内存直方图 + Prometheus 输出 + 告警闭环。

设计约束（v0.34.2 GAP-06 / GAP-08）：

- 直方图使用固定数量的 cumulative bucket，**内存与观测次数无关**；
  百万次 observe 不会保存百万个 float。
- Metric Name/Label 合法化 + 基数上限，防止动态 label 造成 Cardinality 爆炸。
- 告警具备稳定 fingerprint、去重、恢复通知与重复通知间隔；webhook 故障隔离，
  不阻塞业务或 Worker。告警状态有界保存在内存中（无数据库表，避免无谓 Migration）。
- 告警通道默认只写结构化日志，配置 ``BIDCRAFT_ALERT_WEBHOOK`` 才发 HTTP POST。

跨进程一致的队列/用户指标继续由 ``health.global_metrics`` 提供；本模块只补充
事件型计数器与告警规则。
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from .clock import iso_utc, utc_now

logger = logging.getLogger("bidcraft.observability")

_LOCK = threading.Lock()
_ALERT_LOCK = threading.Lock()

_NAME_RE = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")
_LABEL_KEY_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")

# 固定 bucket 边界（秒）：覆盖毫秒级任务到小时级长尾；+Inf 单独输出。
_BUCKETS: tuple[float, ...] = (0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0)
_MAX_LABELS = 8
_MAX_NAME_LENGTH = 128
_MAX_LABEL_KEY_LENGTH = 64
_MAX_LABEL_VALUE_LENGTH = 128
_MAX_METRIC_SERIES = 2000
_MAX_ALERT_STATES = 1000
_DEFAULT_ALERT_REPEAT_SECONDS = 900.0
# 无限基数 label（用户/订单/UUID/密钥）一律拒绝，杜绝伪造维度。
_FORBIDDEN_LABEL_KEYS = frozenset(
    {
        "id", "user_id", "userid", "order_id", "orderid", "request_id",
        "trace_id", "uuid", "guid", "email", "phone", "token", "secret",
        "password", "api_key", "card", "ip",
    }
)

_COUNTERS: dict[str, int] = defaultdict(int)
_HISTOGRAMS: dict[str, HistogramState] = {}


@dataclass
class HistogramState:
    """固定结构的直方图状态；与样本数量无关。"""

    count: int = 0
    total: float = 0.0
    minimum: float | None = None
    maximum: float | None = None
    buckets: list[int] = field(
        default_factory=lambda: [0] * len(_BUCKETS)
    )

    def observe(self, value: float) -> None:
        value = float(value)
        self.count += 1
        self.total += value
        self.minimum = value if self.minimum is None else min(self.minimum, value)
        self.maximum = value if self.maximum is None else max(self.maximum, value)
        for index, bound in enumerate(_BUCKETS):
            if value <= bound:
                self.buckets[index] += 1

    def cumulative(self) -> dict[str, int]:
        # observe() 已对每个 <= bound 的 bucket 加一，因此 buckets 本身即累计值。
        result: dict[str, int] = {
            str(bound): count for bound, count in zip(_BUCKETS, self.buckets)
        }
        result["+Inf"] = self.count
        return result

    def as_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "sum": round(self.total, 6),
            "min": round(self.minimum, 6) if self.minimum is not None else None,
            "max": round(self.maximum, 6) if self.maximum is not None else None,
            "buckets": self.cumulative(),
        }


def _safe_series(name: str, labels: dict[str, Any] | None) -> tuple[str | None, str | None, dict[str, str] | None, str | None]:
    """校验并规范化指标名/label；返回 (key, name, labels, drop_reason)。"""

    if not isinstance(name, str) or not _NAME_RE.fullmatch(name) or len(name) > _MAX_NAME_LENGTH:
        return None, None, None, "invalid_name"
    safe: dict[str, str] = {}
    for raw_key, raw_value in sorted((labels or {}).items(), key=lambda item: str(item[0])):
        key = str(raw_key)
        value = str(raw_value)
        if len(key) > _MAX_LABEL_KEY_LENGTH or not _LABEL_KEY_RE.fullmatch(key):
            return None, None, None, "invalid_label_key"
        if key.lower() in _FORBIDDEN_LABEL_KEYS or key.startswith("bidcraft_"):
            return None, None, None, "high_cardinality_label"
        if len(value) > _MAX_LABEL_VALUE_LENGTH or "\n" in value or "\x00" in value:
            return None, None, None, "invalid_label_value"
        safe[key] = value
    if len(safe) > _MAX_LABELS:
        return None, None, None, "too_many_labels"
    parts = ",".join(f"{key}={value}" for key, value in safe.items())
    return f"{name}|{parts}", name, safe, None


def _drop(reason: str) -> None:
    """有界地记录被拒绝的指标，避免静默无限创建序列。"""

    _COUNTERS[f"bidcraft_metric_dropped_total|reason={reason}"] += 1


def reset_for_tests() -> None:
    """仅供测试隔离进程内指标状态（含告警状态）。"""

    with _LOCK:
        _COUNTERS.clear()
        _HISTOGRAMS.clear()
    with _ALERT_LOCK:
        _ALERT_STATES.clear()


def increment(name: str, *, labels: dict[str, Any] | None = None, value: int = 1) -> None:
    """递增计数器；调用方无需 try/except（纯内存操作，不会抛业务异常）。"""

    key, _, _, reason = _safe_series(name, labels)
    with _LOCK:
        if reason is not None or key is None:
            _drop(reason or "invalid_name")
            return
        if key not in _COUNTERS and len(_COUNTERS) + len(_HISTOGRAMS) >= _MAX_METRIC_SERIES:
            _drop("series_limit")
            return
        _COUNTERS[key] += max(0, int(value))


def observe(name: str, value: float, *, labels: dict[str, Any] | None = None) -> None:
    """记录一个观测值到固定结构直方图（内存不随样本数增长）。"""

    key, _, _, reason = _safe_series(name, labels)
    with _LOCK:
        if reason is not None or key is None:
            _drop(reason or "invalid_name")
            return
        if key not in _HISTOGRAMS and len(_COUNTERS) + len(_HISTOGRAMS) >= _MAX_METRIC_SERIES:
            _drop("series_limit")
            return
        state = _HISTOGRAMS.get(key)
        if state is None:
            state = HistogramState()
            _HISTOGRAMS[key] = state
        state.observe(value)


def snapshot() -> dict[str, Any]:
    """返回可序列化的指标快照，便于健康检查与测试（不修改内部状态）。"""

    with _LOCK:
        counters = dict(_COUNTERS)
        histograms = {
            key: state.as_dict()
            for key, state in _HISTOGRAMS.items()
            if state.count
        }
    return {"counters": counters, "histograms": histograms}


def _split(key: str) -> tuple[str, dict[str, str]]:
    name, _, raw = key.partition("|")
    labels: dict[str, str] = {}
    for part in raw.split(","):
        if "=" in part:
            label_key, value = part.split("=", 1)
            labels[label_key] = value
    return name, labels


def _label_text(labels: dict[str, str]) -> str:
    if not labels:
        return ""
    escaped = []
    for key, value in labels.items():
        safe = str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')
        escaped.append(f'{key}="{safe}"')
    return "{" + ",".join(escaped) + "}"


def render_prometheus() -> str:
    """输出 Prometheus text exposition（0.0.4，含 cumulative bucket）。"""

    with _LOCK:
        counters = dict(_COUNTERS)
        histograms = {key: state.as_dict() for key, state in _HISTOGRAMS.items() if state.count}
    lines: list[str] = ["# BidCraft metrics (generated by bidcraft.observability)"]
    for key, value in sorted(counters.items()):
        name, labels = _split(key)
        lines.append(f"# TYPE {name} counter")
        lines.append(f"{name}{_label_text(labels)} {value}")
    for key, state in sorted(histograms.items()):
        name, labels = _split(key)
        lines.append(f"# TYPE {name} histogram")
        for bound, count in state["buckets"].items():
            bucket_labels = dict(labels)
            bucket_labels["le"] = str(bound)
            lines.append(f"{name}_bucket{_label_text(bucket_labels)} {count}")
        lines.append(f"{name}_count{_label_text(labels)} {state['count']}")
        lines.append(f"{name}_sum{_label_text(labels)} {state['sum']}")
        lines.append(f"{name}_min{_label_text(labels)} {state['min']}")
        lines.append(f"{name}_max{_label_text(labels)} {state['max']}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# 告警：规则来自 DB 聚合指标；notification 去重/恢复；webhook 失败隔离。
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AlertRule:
    name: str
    metric: str
    op: str
    threshold: float
    severity: str
    message: str


DEFAULT_ALERT_RULES: tuple[AlertRule, ...] = (
    AlertRule("stale_running_jobs", "stale_running_jobs", ">=", 1, "ERROR",
              "存在租约过期仍未回收的运行中任务"),
    AlertRule("queue_backlog", "queued_jobs", ">=", 50, "WARN", "排队任务积压达到阈值"),
    AlertRule("oldest_queued_age", "oldest_queued_age_seconds", ">=", 1800, "WARN",
              "最老排队任务等待超过 30 分钟"),
)


@dataclass
class AlertState:
    """有界的告警生命周期状态，fingerprint 稳定可去重。"""

    fingerprint: str
    name: str
    status: str  # FIRING / NORMAL / RESOLVED
    first_seen: str
    last_seen: float
    last_notified: float
    severity: str = "WARN"
    metric: str = ""
    value: float = 0.0
    threshold: float = 0.0


_ALERT_STATES: dict[str, AlertState] = {}


def alert_fingerprint(alert: dict[str, Any]) -> str:
    """稳定 fingerprint = rule identity + bounded labels（绝不含时间/随机数）。"""

    identity = "|".join(
        str(alert.get(field_name) or "")
        for field_name in ("name", "metric", "severity", "rule_id")
    )
    labels = alert.get("labels") or {}
    stable_labels = ",".join(
        f"{key}={labels[key]}" for key in sorted(labels)[:8]
    )
    return hashlib.sha256(f"{identity}|{stable_labels}".encode()).hexdigest()[:16]


def _alert_repeat_seconds() -> float:
    try:
        return max(0.0, float(os.getenv("BIDCRAFT_ALERT_REPEAT_SECONDS", "").strip() or _DEFAULT_ALERT_REPEAT_SECONDS))
    except (TypeError, ValueError):
        return _DEFAULT_ALERT_REPEAT_SECONDS


def evaluate_alerts(
    metrics: dict[str, Any] | None = None,
    *,
    db: Any = None,
    rules: tuple[AlertRule, ...] = DEFAULT_ALERT_RULES,
) -> list[dict[str, Any]]:
    """评估规则，返回触发中的告警列表（不发送通知）。"""

    if metrics is None:
        from .health import global_metrics

        metrics = global_metrics(db)
    active: list[dict[str, Any]] = []
    for rule in rules:
        try:
            value = float(metrics.get(rule.metric) or 0)
        except (TypeError, ValueError):
            continue
        triggered = (
            value >= rule.threshold
            if rule.op == ">="
            else value > rule.threshold
            if rule.op == ">"
            else value == rule.threshold
            if rule.op == "=="
            else False
        )
        if triggered:
            alert = {
                "name": rule.name,
                "severity": rule.severity,
                "message": rule.message,
                "metric": rule.metric,
                "value": value,
                "threshold": rule.threshold,
                "labels": {"rule": rule.name, "severity": rule.severity},
                "status": "FIRING",
                "event": "alert.firing",
            }
            alert["fingerprint"] = alert_fingerprint(alert)
            active.append(alert)
    return active


def emit_alert(alert: dict[str, Any]) -> bool:
    """写结构化日志；配置 webhook 时额外 POST；失败仅记日志，不影响业务。"""

    logger.warning(
        "ALERT %s [%s] %s: %s=%s (threshold=%s) event=%s fingerprint=%s",
        alert.get("name"), alert.get("severity"), alert.get("message"),
        alert.get("metric"), alert.get("value"), alert.get("threshold"),
        alert.get("event", "alert.firing"), alert.get("fingerprint", ""),
    )
    webhook = os.getenv("BIDCRAFT_ALERT_WEBHOOK", "").strip()
    if not webhook:
        increment("bidcraft_alerts_sent_total", labels={"result": "not_configured"})
        return False
    try:
        import httpx

        response = httpx.post(
            webhook,
            json={
                "service": "bidcraft",
                "at": iso_utc(utc_now()),
                "event": alert.get("event", "alert.firing"),
                "alert": alert,
            },
            timeout=2.0,
        )
        response.raise_for_status()
        increment("bidcraft_alerts_sent_total", labels={"result": "success"})
        return True
    except Exception:
        logger.exception("告警 webhook 发送失败（已忽略，不影响业务）")
        increment("bidcraft_alerts_sent_total", labels={"result": "failure"})
        return False


def check_alerts(
    db: Any = None,
    *,
    repeat_interval_seconds: float | None = None,
) -> list[dict[str, Any]]:
    """评估、去重并通知；恢复时发恢复通知。返回当前触发中的告警。"""

    active = evaluate_alerts(db=db)
    now = time.monotonic()
    repeat = (
        _alert_repeat_seconds()
        if repeat_interval_seconds is None
        else max(0.0, float(repeat_interval_seconds))
    )
    to_emit: list[dict[str, Any]] = []
    active_fingerprints: set[str] = set()

    with _ALERT_LOCK:
        for alert in active:
            fingerprint = alert["fingerprint"]
            active_fingerprints.add(fingerprint)
            state = _ALERT_STATES.get(fingerprint)
            if state is None:
                _ALERT_STATES[fingerprint] = AlertState(
                    fingerprint=fingerprint, name=str(alert["name"]),
                    status="FIRING", first_seen=iso_utc(utc_now()),
                    last_seen=now, last_notified=now,
                    severity=str(alert["severity"]), metric=str(alert["metric"]),
                    value=float(alert["value"]), threshold=float(alert["threshold"]),
                )
                to_emit.append({**alert, "event": alert.get("event", "alert.firing")})
                continue
            state.last_seen = now
            state.value = float(alert["value"])
            if state.status != "FIRING":
                # 恢复后重新触发 = 新生命周期，必须再次通知。
                state.status = "FIRING"
                state.first_seen = iso_utc(utc_now())
                state.last_notified = now
                to_emit.append({**alert, "event": alert.get("event", "alert.firing")})
            elif now - state.last_notified >= repeat:
                state.last_notified = now
                to_emit.append({**alert, "event": "alert.repeat"})

        for fingerprint, state in list(_ALERT_STATES.items()):
            if fingerprint in active_fingerprints or state.status != "FIRING":
                continue
            state.status = "RESOLVED"  # 恢复闭环
            state.last_notified = now
            to_emit.append(
                {
                    "name": state.name,
                    "severity": "INFO",
                    "message": f"告警已恢复: {state.name}",
                    "metric": state.metric,
                    "value": state.value,
                    "threshold": state.threshold,
                    "labels": {"rule": state.name},
                    "status": "RESOLVED",
                    "event": "alert.resolved",
                    "fingerprint": fingerprint,
                }
            )
        while len(_ALERT_STATES) > _MAX_ALERT_STATES:
            oldest = min(_ALERT_STATES.values(), key=lambda item: item.last_seen)
            _ALERT_STATES.pop(oldest.fingerprint, None)

    # webhook 在网络上等待，绝不在锁内发送。
    for alert in to_emit:
        emit_alert(alert)
    return active
