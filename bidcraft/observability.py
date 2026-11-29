"""最小可观测性层：进程内计数/固定内存直方图 + Prometheus 输出 + 告警闭环。

设计约束（v0.34.2 GAP-06 / GAP-08）：

- 直方图使用固定数量的 cumulative bucket，**内存与观测次数无关**；
  百万次 observe 不会保存百万个 float。
- Metric Name/Label 合法化 + 基数上限，防止动态 label 造成 Cardinality 爆炸。
- 告警具备稳定 fingerprint、去重、恢复通知与重复通知间隔；webhook 故障隔离，
  不阻塞业务或 Worker。未传 db 时状态有界保存在进程内（v0.34.1/v0.34.2 行为不变）；
  传入 db 时走 v0.34.3 持久化路径：fingerprint 唯一状态 + 条件 UPDATE 租约，
  多个 Worker 只有一个发送通知，崩溃/租约过期后可由其他 Worker 接管。
- 告警通道默认只写结构化日志，配置 ``BIDCRAFT_ALERT_WEBHOOK`` 才发 HTTP POST。
  HTTP 调用永远发生在 DB 事务之外；日志不含 webhook/DB URL 或密钥。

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
import uuid
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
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
# v0.34.3 持久化路径：租约与事件都有硬上限，时间/空间不随通知次数增长。
_DEFAULT_ALERT_LEASE_SECONDS = 30.0
_MAX_ALERT_EVENTS_PER_FINGERPRINT = 50
_MAX_ALERT_EVENTS_TOTAL = 2000
_MAX_ALERT_LABEL_KEYS = 8
# DB 内部用大写 event_type；webhook 载荷沿用 v0.34.2 的事件名，消费端无需改。
_WEBHOOK_EVENT_BY_TYPE = {
    "FIRING": "alert.firing",
    "REPEAT": "alert.repeat",
    "RESOLVED": "alert.resolved",
}
_PROCESS_ID = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"


def _worker_id() -> str:
    """租约持有者身份：进程唯一 + 线程唯一（同进程多线程也算不同 Worker）。"""

    return f"{_PROCESS_ID}-{threading.get_ident()}"[:80]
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


# ---------------------------------------------------------------------------
# v0.34.3 Phase 4：DB 持久化路径。SQL 只在短事务内执行，webhook 只在事务外调用。
# ---------------------------------------------------------------------------


def _alert_lease_seconds() -> float:
    try:
        raw = os.getenv("BIDCRAFT_ALERT_LEASE_SECONDS", "").strip()
        return max(0.0, float(raw or _DEFAULT_ALERT_LEASE_SECONDS))
    except (TypeError, ValueError):
        return _DEFAULT_ALERT_LEASE_SECONDS


@contextmanager
def _alert_tx(db: Any):
    """调用方已有事务时用 SAVEPOINT，否则开独立短事务（自动提交/回滚）。"""

    if db.in_transaction():
        with db.begin_nested():
            yield db
    else:
        with db.begin():
            yield db


def _bounded_text(value: Any, limit: int) -> str:
    return str(value if value is not None else "")[:limit]


def _safe_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _alert_labels(value: Any) -> dict[str, str]:
    raw = value if isinstance(value, dict) else {}
    return {
        _bounded_text(key, 64): _bounded_text(raw[key], 128)
        for key in sorted(raw, key=str)[:_MAX_ALERT_LABEL_KEYS]
    }


def _lease_is_free(table: Any, worker: str, now_dt: Any) -> Any:
    from sqlalchemy import or_

    return or_(
        table.c.notification_owner == "",
        table.c.notification_owner == worker,
        table.c.notification_lease_until.is_(None),
        table.c.notification_lease_until <= now_dt,
    )


def _insert_state_if_missing(db: Any, table: Any, values: dict[str, Any]) -> None:
    """INSERT ... ON CONFLICT DO NOTHING：并发新建同一个 fingerprint 不报错。"""

    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    insert_fn = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    db.execute(
        insert_fn(table)
        .values(**values)
        .on_conflict_do_nothing(index_elements=["fingerprint"])
    )


def _delete_in_chunks(db: Any, table: Any, column: Any, values: list[Any]) -> None:
    from sqlalchemy import delete as sa_delete

    for start in range(0, len(values), 500):
        db.execute(sa_delete(table).where(column.in_(values[start : start + 500])))


def _prune_alerts(db: Any, state: Any, events: Any) -> None:
    """事件按 fingerprint + 全局上限裁剪；状态按最久未见裁剪（含其事件）。"""

    from sqlalchemy import select as sa_select

    fingerprints = db.execute(sa_select(events.c.fingerprint).distinct()).scalars().all()
    for fingerprint in fingerprints:
        stale = db.execute(
            sa_select(events.c.id)
            .where(events.c.fingerprint == fingerprint)
            .order_by(events.c.id.desc())
            .offset(_MAX_ALERT_EVENTS_PER_FINGERPRINT)
        ).scalars().all()
        _delete_in_chunks(db, events, events.c.id, list(stale))
    stale_all = db.execute(
        sa_select(events.c.id).order_by(events.c.id.desc()).offset(_MAX_ALERT_EVENTS_TOTAL)
    ).scalars().all()
    _delete_in_chunks(db, events, events.c.id, list(stale_all))
    stale_states = db.execute(
        sa_select(state.c.fingerprint)
        .order_by(state.c.last_seen.asc())
        .offset(_MAX_ALERT_STATES)
    ).scalars().all()
    if stale_states:
        _delete_in_chunks(db, state, state.c.fingerprint, list(stale_states))
        _delete_in_chunks(db, events, events.c.fingerprint, list(stale_states))


def _resolved_alert(row: Any, fingerprint: str) -> dict[str, Any]:
    """与内存路径保持相同的恢复通知字段（不暴露库 URL / 密钥）。"""

    return {
        "name": row["name"],
        "severity": "INFO",
        "message": f"告警已恢复: {row['name']}",
        "metric": row["metric"],
        "value": row["value"],
        "threshold": row["threshold"],
        "labels": {"rule": row["name"]},
        "status": "RESOLVED",
        "event": "alert.resolved",
        "fingerprint": fingerprint,
    }


def _check_alerts_db(
    db: Any, active: list[dict[str, Any]], repeat: float, *, durable: bool = False
) -> list[dict[str, Any]]:
    """真实 DB 事务 + 条件 UPDATE 租约；通知只在事务外执行。

    durable=True 时，AlertState 变更、AlertEvent 与 Outbox 在同一事务写入，
    通知改由 Outbox Worker 抢占投递；默认 False 保持 v0.34.3 兼容行为。
    """

    from sqlalchemy import select as sa_select
    from sqlalchemy import update as sa_update

    from .models import AlertEventRow, AlertStateRow

    if durable:
        from .services.alert_delivery import create_durable_event, drain_outbox_once

    state = AlertStateRow.__table__
    events = AlertEventRow.__table__
    now_dt = utc_now()
    worker = _worker_id()
    lease_until = now_dt + timedelta(seconds=_alert_lease_seconds())
    active_fingerprints = {
        str(alert.get("fingerprint") or alert_fingerprint(alert)) for alert in active
    }
    claims: list[dict[str, Any]] = []

    # 事务 1：确保行存在 -> 争抢租约 -> 判定 FIRING/REPEAT/无需发送 -> 写恢复。
    with _alert_tx(db):
        for alert in active:
            fingerprint = str(alert.get("fingerprint") or alert_fingerprint(alert))
            labels = _alert_labels(alert.get("labels"))
            severity = _bounded_text(alert.get("severity"), 24) or "WARN"
            _insert_state_if_missing(
                db,
                state,
                {
                    "fingerprint": fingerprint,
                    "name": _bounded_text(alert.get("name"), 128),
                    "severity": severity,
                    "metric": _bounded_text(alert.get("metric"), 128),
                    "status": "FIRING",
                    "message": _bounded_text(alert.get("message"), 512),
                    "value": _safe_float(alert.get("value")),
                    "threshold": _safe_float(alert.get("threshold")),
                    "labels": labels,
                    "first_seen": now_dt,
                    "last_seen": now_dt,
                    "last_notified_at": None,
                    "ack_by": "",
                    "ack_at": None,
                    "notification_owner": worker,
                    "notification_lease_until": lease_until,
                    "notification_status": "PENDING",
                    "created_at": now_dt,
                    "updated_at": now_dt,
                },
            )
            claimed = db.execute(
                sa_update(state)
                .where(state.c.fingerprint == fingerprint)
                .where(_lease_is_free(state, worker, now_dt))
                .values(
                    notification_owner=worker,
                    notification_lease_until=lease_until,
                    updated_at=now_dt,
                )
            ).rowcount == 1
            if not claimed:
                continue
            row = db.execute(
                sa_select(state).where(state.c.fingerprint == fingerprint)
            ).mappings().one()
            last_notified = row["last_notified_at"]
            if row["status"] != "FIRING":
                # 恢复后再次触发 = 新生命周期；first_seen 重置。
                event, first_seen = "FIRING", now_dt
            elif last_notified is None:
                event, first_seen = "FIRING", row["first_seen"]
            elif (now_dt - last_notified).total_seconds() >= repeat:
                event, first_seen = "REPEAT", row["first_seen"]
            else:
                event, first_seen = None, row["first_seen"]
            common = {
                "last_seen": now_dt,
                "value": _safe_float(alert.get("value")),
                "threshold": _safe_float(alert.get("threshold")),
                "severity": severity,
                "metric": _bounded_text(alert.get("metric"), 128),
                "message": _bounded_text(alert.get("message"), 512),
                "labels": labels,
                "updated_at": now_dt,
            }
            if event is None:
                # 拿到租约但没有到期：立即释放，避免无谓地长期占用。
                db.execute(
                    sa_update(state)
                    .where(state.c.fingerprint == fingerprint)
                    .values(
                        **common,
                        notification_owner="",
                        notification_lease_until=None,
                    )
                )
                continue
            db.execute(
                sa_update(state)
                .where(state.c.fingerprint == fingerprint)
                .values(
                    **common,
                    status="FIRING",
                    first_seen=first_seen,
                    notification_status="PENDING",
                )
            )
            claim = {
                "fingerprint": fingerprint,
                "event": event,
                "at": now_dt,
                "alert": {
                    **alert,
                    "fingerprint": fingerprint,
                    "status": "FIRING",
                    "event": _WEBHOOK_EVENT_BY_TYPE[event],
                },
            }
            if durable:
                claim["event_id"] = create_durable_event(
                    db,
                    fingerprint=fingerprint,
                    name=claim["alert"].get("name") or "",
                    severity=severity,
                    event_type=event,
                    message=claim["alert"].get("message") or "",
                    metric=claim["alert"].get("metric") or "",
                    value=_safe_float(alert.get("value")),
                    threshold=_safe_float(alert.get("threshold")),
                    worker_id=worker,
                    labels=labels,
                )
            claims.append(claim)

        existing = db.execute(
            sa_select(state).where(state.c.status == "FIRING")
        ).mappings().all()
        for row in existing:
            fingerprint = row["fingerprint"]
            if fingerprint in active_fingerprints:
                continue
            won = db.execute(
                sa_update(state)
                .where(state.c.fingerprint == fingerprint)
                .where(state.c.status == "FIRING")
                .where(_lease_is_free(state, worker, now_dt))
                .values(
                    status="RESOLVED",
                    last_notified_at=now_dt,
                    notification_owner=worker,
                    notification_lease_until=lease_until,
                    notification_status="PENDING",
                    updated_at=now_dt,
                )
            ).rowcount == 1
            if won:
                claim = {
                    "fingerprint": fingerprint,
                    "event": "RESOLVED",
                    "at": now_dt,
                    "alert": _resolved_alert(row, fingerprint),
                }
                if durable:
                    resolved = claim["alert"]
                    claim["event_id"] = create_durable_event(
                        db,
                        fingerprint=fingerprint,
                        name=resolved.get("name") or "",
                        severity=resolved.get("severity") or "WARN",
                        event_type="RESOLVED",
                        message=resolved.get("message") or "",
                        metric=resolved.get("metric") or "",
                        value=_safe_float(resolved.get("value")),
                        threshold=_safe_float(resolved.get("threshold")),
                        worker_id=worker,
                        labels=_alert_labels(resolved.get("labels")),
                    )
                claims.append(claim)

    # 通知（可能等待 webhook 2 秒）绝不在任何事务内。
    outcomes: list[tuple[dict[str, Any], bool]] = []
    configured = bool(os.getenv("BIDCRAFT_ALERT_WEBHOOK", "").strip())
    if durable:
        # Outbox 已在事务 1 落库；这里只做短事务抢占 + 事务外投递。
        # 按 event_id 核对投递结果，避免其他事件的投递数被误算到本次 claim。
        drain_outbox_once(worker_id=f"durable-{worker}", limit=max(4, len(claims) * 2))
        delivered_ids: set[str] = set()
        if claims:
            from .services.alert_delivery import AlertOutbox

            with _alert_tx(db):
                rows = db.execute(
                    sa_select(AlertOutbox.event_id).where(
                        AlertOutbox.status == "DELIVERED"
                    )
                ).scalars()
                delivered_ids = {str(value) for value in rows}
        outcomes = [
            (claim, bool(claim.get("event_id")) and claim["event_id"] in delivered_ids)
            for claim in claims
        ]
    else:
        for claim in claims:
            delivered = bool(emit_alert(claim["alert"]))
            # 未配置 webhook 时，结构化日志就是通知通道，不算失败。
            outcomes.append((claim, delivered or not configured))

    # 事务 2：写回通知结果 / 事件流水，再裁剪。
    if outcomes:
        with _alert_tx(db):
            finished_at = utc_now()
            for claim, ok in outcomes:
                fingerprint = claim["fingerprint"]
                if ok:
                    event_type = claim["event"]
                    result = {
                        "notification_status": "SUCCESS",
                        "last_notified_at": claim["at"],
                    }
                else:
                    event_type = "NOTIFICATION_FAILED"
                    # 失败不推进 last_notified_at，下一次检查可立即重试。
                    result = {"notification_status": "NOTIFICATION_FAILED"}
                # 只有租约持有者能释放租约：过期接管后旧 Worker 不能误删新租约。
                db.execute(
                    sa_update(state)
                    .where(state.c.fingerprint == fingerprint)
                    .where(state.c.notification_owner == worker)
                    .values(
                        **result,
                        notification_owner="",
                        notification_lease_until=None,
                        updated_at=finished_at,
                    )
                )
                if durable:
                    # 事件与 Outbox 已在事务 1 同事务写入，避免重复事件流水。
                    continue
                db.execute(
                    events.insert().values(
                        fingerprint=fingerprint,
                        name=_bounded_text(claim["alert"].get("name"), 128),
                        severity=_bounded_text(claim["alert"].get("severity"), 24),
                        event_type=event_type,
                        message=_bounded_text(claim["alert"].get("message"), 512),
                        metric=_bounded_text(claim["alert"].get("metric"), 128),
                        value=_safe_float(claim["alert"].get("value")),
                        threshold=_safe_float(claim["alert"].get("threshold")),
                        notification_owner=worker,
                        created_at=finished_at,
                    )
                )
            _prune_alerts(db, state, events)
    return active


def check_alerts(
    db: Any = None,
    *,
    repeat_interval_seconds: float | None = None,
    durable: bool = False,
) -> list[dict[str, Any]]:
    """评估、去重并通知；恢复时发恢复通知。返回当前触发中的告警。"""

    active = evaluate_alerts(db=db)
    now = time.monotonic()
    repeat = (
        _alert_repeat_seconds()
        if repeat_interval_seconds is None
        else max(0.0, float(repeat_interval_seconds))
    )
    # db=None 保持 v0.34.1/v0.34.2 的纯内存行为；传 db 才走持久化租约路径。
    if db is not None:
        return _check_alerts_db(db, active, repeat, durable=durable)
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
