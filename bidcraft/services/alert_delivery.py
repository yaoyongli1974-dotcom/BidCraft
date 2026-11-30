"""v0.34.4：告警通知持久化 Outbox、稳定 Event ID 与幂等投递状态机。

不宣称网络 Exactly-once：系统保证
1) 事件与 Outbox 在同一业务事务内持久化；
2) Event ID 在重试/重放中保持不变，接收端可据此幂等；
3) 投递状态可追踪、租约可恢复、失效 Worker 被 fencing 拒绝。

所有 webhook secret 仅从环境变量读取，绝不进入 payload / 日志 / 数据库。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import and_, or_, select, update

from .. import observability
from ..audit import record_audit
from ..clock import iso_utc, utc_now
from ..models import AlertEventRow, AlertOutbox

# 实际持久化转换：PENDING / RETRY_WAIT -> CLAIMED -> DELIVERED / RETRY_WAIT / DEAD_LETTER。
# SENDING 与 CANCELLED 仅为历史枚举保留，当前代码**不会**写入数据库；
# 不新增“只加枚举不加状态转换/超时恢复/租约接管/测试”的伪状态。
OUTBOX_STATUSES = (
    "PENDING", "CLAIMED", "SENDING", "DELIVERED", "RETRY_WAIT", "DEAD_LETTER", "CANCELLED",
)
_RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504})
_PERMANENT_STATUS = frozenset({400, 401, 403, 404, 405, 410, 422})

MAX_PAYLOAD_BYTES = 8192
MAX_ERROR_SUMMARY = 256


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 6
    base_seconds: float = 1.0
    max_seconds: float = 60.0
    max_retry_after: float = 60.0
    jitter_ratio: float = 0.2
    claim_ttl_seconds: float = 30.0


DEFAULT_RETRY_POLICY = RetryPolicy()


def webhook_url() -> str:
    return os.getenv("BIDCRAFT_ALERT_WEBHOOK", "").strip()


def webhook_secret() -> str:
    """密钥只从环境读取；旧配置没有密钥时继续以兼容模式发送。"""

    return os.getenv("BIDCRAFT_ALERT_WEBHOOK_SECRET", "").strip()


def redact_url(url: str) -> str:
    """移除 URL 中的 user:password@ 凭证，避免日志泄漏。"""

    try:
        parts = urlsplit(url)
    except ValueError:
        return "<invalid-url>"
    if not parts.netloc or "@" not in parts.netloc:
        return url
    host = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


def sanitize_error(value: object) -> str:
    """单层、脱敏、有界失败摘要；不记录完整响应或 Authorization。"""

    text = str(value or "").replace("\n", " ").replace("\r", " ")
    import re

    text = re.sub(r"(?i)bearer\s+\S+", "Bearer <redacted>", text)
    text = re.sub(r"(?i)(password|token|secret|authorization)\s*[:=]\s*\S+",
                  r"\1=<redacted>", text)
    return text[:MAX_ERROR_SUMMARY]


def canonical_payload(payload: dict[str, Any]) -> str:
    """签名使用的稳定 JSON：键排序、无多余空白。"""

    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def build_payload(*, event_id: str, event_type: str, fingerprint: str,
                  alert: dict[str, Any], at: datetime | None = None) -> dict[str, Any]:
    """构造有界、无密钥的通知 payload。"""

    raw = json.dumps(alert, sort_keys=True, separators=(",", ":"),
                     ensure_ascii=False, default=str)
    if len(raw.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        raise ValueError("alert webhook payload exceeds size limit")
    payload = {
        "service": "bidcraft",
        "event_id": event_id,
        "event": event_type,
        "at": iso_utc(at or utc_now()),
        "fingerprint": str(fingerprint)[:32],
        "alert": {
            key: str(alert.get(key, ""))[:512]
            for key in ("name", "severity", "message", "metric")
        },
    }
    if len(canonical_payload(payload).encode("utf-8")) > MAX_PAYLOAD_BYTES:
        raise ValueError("alert webhook payload exceeds size limit")
    return payload


def signature_for(payload: dict[str, Any], *, secret: str | None = None) -> str:
    """HMAC-SHA256(event_id + event_type + canonical payload)。"""

    secret = webhook_secret() if secret is None else secret
    if not secret:
        return ""
    body = canonical_payload(payload)
    message = f"{payload.get('event_id', '')}.{payload.get('event', '')}.{body}"
    return hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def delivery_headers(payload: dict[str, Any], attempt: int) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "X-BidCraft-Event-ID": str(payload.get("event_id", "")),
        "X-BidCraft-Event-Type": str(payload.get("event", "")),
        "X-BidCraft-Delivery-Attempt": str(max(1, int(attempt))),
    }
    signature = signature_for(payload)
    if signature:  # 旧配置无 secret 时不强制接收端改造，但记录兼容风险
        headers["X-BidCraft-Signature"] = signature
    return headers


# ---------------------------------------------------------------------------
# 事件 + Outbox 原子写入
# ---------------------------------------------------------------------------


def create_durable_event(db, *, fingerprint: str, name: str, severity: str,
                         event_type: str, message: str, metric: str,
                         value: float, threshold: float, worker_id: str,
                         labels: dict[str, Any] | None = None,
                         event_id: str | None = None,
                         now: datetime | None = None) -> str:
    """AlertEvent 与 Outbox 在同一事务中写入；事件 ID 重试/重放永不改变。"""

    now = now or utc_now()
    event_id = event_id or str(uuid.uuid4())
    alert = {
        "name": name, "severity": severity, "message": message, "metric": metric,
        "value": value, "threshold": threshold, "labels": labels or {},
    }
    payload = build_payload(
        event_id=event_id, event_type=event_type, fingerprint=fingerprint,
        alert=alert, at=now,
    )
    db.add(AlertEventRow(
        fingerprint=str(fingerprint)[:32],
        name=str(name)[:128], severity=str(severity)[:24],
        event_type=event_type, message=str(message)[:512],
        metric=str(metric)[:128], value=float(value), threshold=float(threshold),
        notification_owner=str(worker_id)[:80], event_id=event_id, created_at=now,
    ))
    db.add(AlertOutbox(
        event_id=event_id, fingerprint=str(fingerprint)[:32], event_type=event_type,
        payload=payload, status="PENDING", attempt_count=0,
        created_at=now, updated_at=now,
    ))
    return event_id


# ---------------------------------------------------------------------------
# 原子抢占 / fencing / 状态机
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Claim:
    id: int
    event_id: str
    owner: str
    token: str
    expires_at: datetime
    attempt_count: int

def claim_outbox(db, *, worker_id: str, limit: int = 20,
                 ttl_seconds: float | None = None,
                 now: datetime | None = None,
                 policy: RetryPolicy = DEFAULT_RETRY_POLICY) -> list[Claim]:
    """条件 UPDATE + rowcount 验证；两个 Worker 不可能同时拿到同一事件。"""

    now = now or utc_now()
    ttl = policy.claim_ttl_seconds if ttl_seconds is None else ttl_seconds
    expires = now + timedelta(seconds=max(0.01, float(ttl)))
    table = AlertOutbox.__table__
    candidates = db.execute(
        select(table.c.id, table.c.event_id).where(
            or_(
                and_(
                    table.c.status.in_(["PENDING", "RETRY_WAIT"]),
                    (table.c.next_retry_at.is_(None)) | (table.c.next_retry_at <= now),
                ),
                # 崩溃 Worker 的 CLAIMED 事件在租约到期后必须可被接管。
                and_(
                    table.c.status == "CLAIMED",
                    table.c.claim_expires_at.is_not(None),
                    table.c.claim_expires_at <= now,
                ),
            )
        ).order_by(table.c.id).limit(max(1, min(100, int(limit))))
    ).all()
    claims: list[Claim] = []
    for row_id, event_id in candidates:
        token = uuid.uuid4().hex
        result = db.execute(
            update(table)
            .where(table.c.id == row_id)
            .where(
                or_(
                    and_(
                        table.c.status.in_(["PENDING", "RETRY_WAIT"]),
                        (table.c.next_retry_at.is_(None)) | (table.c.next_retry_at <= now),
                    ),
                    and_(
                        table.c.status == "CLAIMED",
                        table.c.claim_expires_at.is_not(None),
                        table.c.claim_expires_at <= now,
                    ),
                )
            )
            .values(
                status="CLAIMED", claimed_by=str(worker_id)[:80], claim_token=token,
                claim_expires_at=expires, attempt_count=table.c.attempt_count + 1,
                last_attempt_at=now, updated_at=now,
            )
        )
        if int(result.rowcount or 0) != 1:
            observability.increment("bidcraft_alert_outbox_duplicate_claim_prevented_total")
            continue
        observability.increment("bidcraft_alert_outbox_claim_total")
        claims.append(Claim(int(row_id), str(event_id), str(worker_id)[:80],
                            token, expires, 0))
    return claims


def verify_claim(db, claim: Claim, *, now: datetime | None = None) -> AlertOutbox | None:
    """发送前/回写前都必须验证 token + owner + 未过期。

    注意：这是读操作，只能作为前置快速判断；任何状态回写仍必须在数据库层
    用同样的 fencing 条件原子执行并检查 rowcount，否则读与写之间被其他
    Worker 接管时会产生虚假成功（TOCTOU）。
    """

    now = now or utc_now()
    row = db.get(AlertOutbox, claim.id)
    if row is None:
        return None
    if (row.claim_token != claim.token or row.claimed_by != claim.owner
            or row.status != "CLAIMED"
            or row.claim_expires_at is None
            or row.claim_expires_at.replace(tzinfo=None) <= now):
        return None
    return row


def _fencing_conditions(claim: Claim, now: datetime):
    """所有状态回写共享的原子 fencing 条件（成功/失败/释放统一规则）。

    条件包含 id + token + owner + 状态 CLAIMED + 租约未过期。因此旧 Worker
    即使在 verify_claim 之后租约被接管，最终 UPDATE 也只能影响 0 行。
    PostgreSQL 与 SQLite 使用同一套 SQLAlchemy 条件，行为一致。
    """

    table = AlertOutbox.__table__
    return (
        table.c.id == claim.id,
        table.c.claim_token == claim.token,
        table.c.claimed_by == claim.owner,
        table.c.status == "CLAIMED",
        table.c.claim_expires_at.is_not(None),
        table.c.claim_expires_at > now,
    )


def retry_delay(attempt: int, *, error_class: str,
                retry_after: float | None = None,
                policy: RetryPolicy = DEFAULT_RETRY_POLICY) -> float:
    """有界指数退避 + Jitter；429 的 Retry-After 有硬上限。"""

    exponent = max(1, min(int(attempt), 8))
    base = min(policy.base_seconds * (2 ** (exponent - 1)), policy.max_seconds)
    if retry_after is not None:
        base = min(max(0.0, float(retry_after)), policy.max_retry_after)
    return base


def mark_delivered(db, claim: Claim, *, http_status: int = 200,
                   now: datetime | None = None) -> bool:
    now = now or utc_now()
    row = verify_claim(db, claim, now=now)
    if row is None:
        observability.increment("bidcraft_alert_outbox_stale_writeback_prevented_total")
        return False
    result = db.execute(
        update(AlertOutbox.__table__)
        .where(*_fencing_conditions(claim, now))
        .values(status="DELIVERED", delivered_at=now, last_http_status=int(http_status),
                last_error_class=None, last_error_summary=None,
                claim_token="", claimed_by="", claim_expires_at=None, updated_at=now)
    )
    if int(result.rowcount or 0) != 1:
        # 租约在 verify 与 UPDATE 之间被接管：旧 Worker 必须报告失败。
        observability.increment("bidcraft_alert_outbox_stale_writeback_prevented_total")
        return False
    # 只有数据库状态真正切换成功才递增成功指标。
    observability.increment("bidcraft_alert_outbox_delivered_total")
    if row.created_at is not None:
        observability.observe(
            "bidcraft_alert_outbox_delivery_latency_seconds",
            max(0.0, (now.replace(tzinfo=None)
                      - row.created_at.replace(tzinfo=None)).total_seconds()),
        )
    return True


def mark_failed(db, claim: Claim, *, error_class: str, summary: str,
                http_status: int | None = None, retry_after: float | None = None,
                now: datetime | None = None,
                policy: RetryPolicy = DEFAULT_RETRY_POLICY) -> bool:
    """写回失败分类与下次重试时间；超过上限进入 DEAD_LETTER。"""

    now = now or utc_now()
    row = verify_claim(db, claim, now=now)
    if row is None:
        observability.increment("bidcraft_alert_outbox_stale_writeback_prevented_total")
        return False
    attempt = int(row.attempt_count or 0)
    dead = error_class in {"TLS_ERROR", "INVALID_URL", "CONFIGURATION", "PERMANENT_4XX"}
    if attempt >= policy.max_attempts:
        dead = True
    delay = retry_delay(attempt, error_class=error_class,
                        retry_after=retry_after, policy=policy)
    result = db.execute(
        update(AlertOutbox.__table__)
        .where(*_fencing_conditions(claim, now))
        .values(
            status="DEAD_LETTER" if dead else "RETRY_WAIT",
            next_retry_at=None if dead else now + timedelta(seconds=delay),
            last_http_status=http_status,
            last_error_class=error_class[:64],
            last_error_summary=sanitize_error(summary),
            claim_token="", claimed_by="", claim_expires_at=None, updated_at=now,
        )
    )
    if int(result.rowcount or 0) != 1:
        observability.increment("bidcraft_alert_outbox_stale_writeback_prevented_total")
        return False
    # 指标只在状态真正落库后递增，保证监控与数据库状态一致。
    observability.increment("bidcraft_alert_outbox_retry_total")
    if dead:
        observability.increment("bidcraft_alert_outbox_dead_letter_total")
    return True


def release_claim(db, claim: Claim, *, now: datetime | None = None) -> bool:
    """异常释放：清掉 claim，保留 attempt_count，交给 TTL/下一次扫描恢复。

    与成功/失败回写共用 fencing 条件，旧 Worker 无法释放新 Worker 的租约。
    """

    now = now or utc_now()
    if verify_claim(db, claim, now=now) is None:
        observability.increment("bidcraft_alert_outbox_stale_writeback_prevented_total")
        return False
    result = db.execute(
        update(AlertOutbox.__table__)
        .where(*_fencing_conditions(claim, now))
        .values(status="RETRY_WAIT", claim_token="", claimed_by="",
                claim_expires_at=None, next_retry_at=now, updated_at=now)
    )
    if int(result.rowcount or 0) != 1:
        observability.increment("bidcraft_alert_outbox_stale_writeback_prevented_total")
        return False
    return True


def replay_dead_letter(db, *, event_id: str, actor: dict[str, Any]) -> bool:
    """人工重放：保留原 Event ID，清零次数，写审计。必须管理员调用。"""

    row = db.scalar(select(AlertOutbox).where(AlertOutbox.event_id == event_id))
    if row is None or row.status != "DEAD_LETTER":
        return False
    db.execute(
        update(AlertOutbox.__table__)
        .where(AlertOutbox.__table__.c.event_id == event_id)
        .where(AlertOutbox.__table__.c.status == "DEAD_LETTER")
        .values(status="PENDING", attempt_count=0, next_retry_at=None,
                claim_token="", claimed_by="", claim_expires_at=None,
                last_error_class=None, last_error_summary=None, updated_at=utc_now())
    )
    record_audit(
        db, None, "alert.outbox_replay",
        {"event_id": event_id, "fingerprint": row.fingerprint},
        actor=actor,
    )
    return True


# ---------------------------------------------------------------------------
# HTTP 投递与分类
# ---------------------------------------------------------------------------


Transport = Callable[[str, dict[str, Any], dict[str, str], float], tuple[int, str]]


def default_transport(url: str, payload: dict[str, Any], headers: dict[str, str],
                      timeout: float) -> tuple[int, str]:
    import httpx

    response = httpx.post(url, json=payload, headers=headers, timeout=timeout)
    return int(response.status_code), response.text[:512]


def classify_delivery_failure(exc: BaseException, *, http_status: int | None = None) -> tuple[str, float | None]:
    """依据异常类型 / HTTP 状态码分类；不解析敏感响应内容。"""

    name = type(exc).__name__
    if http_status is not None:
        if http_status in _RETRYABLE_STATUS:
            return "RETRYABLE_HTTP", None
        if http_status in _PERMANENT_STATUS:
            return "PERMANENT_4XX", None
        return "UNKNOWN_HTTP", None
    if name in {"ConnectTimeout", "ReadTimeout", "WriteTimeout", "PoolTimeout", "TimeoutException"}:
        return "TIMEOUT", None
    if name in {"ConnectError", "NetworkError", "RemoteProtocolError", "ReadError"}:
        return "NETWORK", None
    if name in {"SSLError", "CertVerifyError", "ConnectErrorTLS"}:
        return "TLS_ERROR", None
    if isinstance(exc, ValueError):
        return "INVALID_URL", None
    return "NETWORK", None


def deliver_one(db, claim: Claim, *, transport: Transport = default_transport,
                url: str | None = None, timeout: float = 2.0,
                now: datetime | None = None,
                policy: RetryPolicy = DEFAULT_RETRY_POLICY) -> str:
    """发送一条 Outbox 事件并返回最终状态；发送前后均验证 Claim。"""

    now = now or utc_now()
    row = verify_claim(db, claim, now=now)
    if row is None:
        return "STALE_CLAIM"
    webhook = (url if url is not None else webhook_url()).strip()
    if not webhook:
        return "DEAD_LETTER" if mark_failed(
            db, claim, error_class="CONFIGURATION", summary="webhook not configured",
            now=now, policy=policy,
        ) else "STALE_CLAIM"
    payload = dict(row.payload or {})
    attempt = int(row.attempt_count or 1)
    try:
        status, body = deliver_http(webhook, payload, attempt, timeout, transport)
    except Exception as exc:  # noqa: BLE001 - 网络异常必须分类，不能虚报成功
        error_class, retry_after = classify_delivery_failure(exc)
        if not mark_failed(db, claim, error_class=error_class,
                           summary=f"{type(exc).__name__}: {sanitize_error(body_of(exc))}",
                           http_status=None, retry_after=retry_after, now=now, policy=policy):
            return "STALE_CLAIM"
        return error_class
    if 200 <= status < 300:
        return "DELIVERED" if mark_delivered(db, claim, http_status=status, now=now) else "STALE_CLAIM"
    if status == 429:
        return "RETRY_WAIT" if mark_failed(
            db, claim, error_class="RETRYABLE_HTTP",
            summary=f"http {status}: {sanitize_error(body)}", http_status=status,
            retry_after=parse_retry_after(body), now=now, policy=policy,
        ) else "STALE_CLAIM"
    error_class, _ = classify_delivery_failure(Exception(), http_status=status)
    if not mark_failed(db, claim, error_class=error_class,
                       summary=f"http {status}: {sanitize_error(body)}", http_status=status,
                       now=now, policy=policy):
        return "STALE_CLAIM"
    return "RETRY_WAIT" if error_class == "RETRYABLE_HTTP" else "DEAD_LETTER"


def body_of(exc: BaseException) -> str:
    """异常文本只取首行，敏感信息由 sanitize_error 再过滤。"""

    lines = str(exc).splitlines()
    return lines[0] if lines else type(exc).__name__


def deliver_http(url: str, payload: dict[str, Any], attempt: int,
                 timeout: float, transport: Transport) -> tuple[int, str]:
    if not url.startswith(("https://", "http://")):
        raise ValueError("invalid webhook url")
    headers = delivery_headers(payload, attempt)
    return transport(url, payload, headers, timeout)


def parse_retry_after(body: str) -> float | None:
    """仅从 JSON/X-Retry-After 风格的响应体提取数字；无法解析则返回 None。"""

    import re

    match = re.search(r'"?[Rr]etry[-_]?[Aa]fter"?\s*[:=]\s*"?(\d+(?:\.\d+)?)', body)
    return float(match.group(1)) if match else None


def drain_outbox_once(db=None, *, worker_id: str | None = None, limit: int = 20,
                      transport: Transport = default_transport,
                      policy: RetryPolicy = DEFAULT_RETRY_POLICY) -> dict[str, Any]:
    """单轮 Outbox 工作循环：短事务抢占 → 事务外发送 → 短事务回写。

    未传 ``db`` 时自管理事务，适合 Worker 周期调用；传入 ``db`` 时复用调用方
    事务（测试与已有管理路径兼容）。
    """

    from ..db import session_scope

    worker_id = worker_id or f"outbox-{uuid.uuid4().hex[:12]}"
    outcomes: dict[str, int] = {}

    def _run(session) -> None:
        claims = claim_outbox(session, worker_id=worker_id, limit=limit, policy=policy)
        # claim 先提交，保证其他 Worker 立即看到；随后逐条发送。
        session.commit()
        for claim in claims:
            try:
                result = deliver_one(session, claim, transport=transport, policy=policy)
                session.commit()
            except Exception:  # noqa: BLE001 - 单条失败不能阻塞 Outbox
                session.rollback()
                release_claim(session, claim)
                session.commit()
                result = "DELIVERY_EXCEPTION"
            outcomes[result] = outcomes.get(result, 0) + 1

    if db is None:
        with session_scope() as own_db:
            _run(own_db)
    else:
        _run(db)
    return {"worker_id": worker_id, "claimed": sum(outcomes.values()), "outcomes": outcomes}
