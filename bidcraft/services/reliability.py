"""v0.34.4 可靠性核心：持久化调度退避、错误分类、SQLite 原子扫描租约。

设计原则：

* 数据库是调度状态的唯一权威来源；进程内缓存只用于兼容旧测试，永不回写覆盖数据库。
* 失败退避使用可注入的 :class:`BackoffPolicy`，时间来自 ``now_fn``（默认 UTC），
  测试可以注入假时钟而不真实等待。
* 租约抢占必须是单条条件 UPDATE + ``rowcount`` 验证；禁止 SELECT 判断后 UPDATE。
* 所有游标推进 / 释放 / 刷新都必须同时验证 owner + token + generation + 过期时间，
  防止崩溃恢复后的旧 Worker 覆盖新 Worker 状态（fencing）。
"""

from __future__ import annotations

import random
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import case, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError

from .. import observability, wechatpay
from ..billing import BillingError
from ..clock import utc_now
from ..models import ReconciliationCursor, ReconciliationScheduleState

#: 可枚举的失败类别（只基于异常类型 / 结构化结果证据，不猜测异常字符串）。
SCHEDULE_FAILURE_CLASSES = (
    "TRANSIENT_NETWORK",
    "DATABASE_TRANSIENT",
    "UPSTREAM_RATE_LIMIT",
    "UPSTREAM_TIMEOUT",
    "PERMANENT_CONFIGURATION",
    "INVALID_ORDER_STATE",
    "UNKNOWN",
)
_PERMANENT_CLASSES = frozenset({"PERMANENT_CONFIGURATION", "INVALID_ORDER_STATE"})


@dataclass(frozen=True)
class BackoffPolicy:
    """有上限指数退避策略；所有字段可注入，Jitter 只增加延迟不提前重试。"""

    base_seconds: float = 30.0
    max_seconds: float = 300.0
    max_failures: int = 16
    exponent_cap: int = 4
    jitter_ratio: float = 0.2
    class_multipliers: dict[str, float] | None = None
    now_fn: Callable[[], datetime] = utc_now
    random_fn: Callable[[], float] = random.random

    def multiplier_for(self, failure_class: str) -> float:
        values = self.class_multipliers or {}
        if failure_class in _PERMANENT_CLASSES:
            return 2.0  # 永久错误采用保守上限，不快速循环
        if failure_class == "UNKNOWN":
            return 2.0
        return float(values.get(failure_class, 1.0))


_POLICY_LOCK = threading.Lock()
_POLICY = BackoffPolicy()


def get_backoff_policy() -> BackoffPolicy:
    with _POLICY_LOCK:
        return _POLICY


def configure_backoff_policy(**overrides: Any) -> BackoffPolicy:
    """测试/部署注入策略；返回当前生效策略。未知字段直接拒绝。"""

    global _POLICY
    allowed = set(BackoffPolicy.__dataclass_fields__)
    unknown = set(overrides) - allowed
    if unknown:
        raise ValueError(f"unknown backoff policy fields: {sorted(unknown)}")
    with _POLICY_LOCK:
        _POLICY = replace(_POLICY, **overrides)
        return _POLICY


def reset_backoff_policy() -> None:
    configure_backoff_policy(
        base_seconds=30.0, max_seconds=300.0, max_failures=16,
        exponent_cap=4, jitter_ratio=0.2, class_multipliers=None,
        now_fn=utc_now, random_fn=random.random,
    )


def classify_schedule_failure(exc: BaseException, result: Any = None,
                              *, reason_code: str = "") -> str:
    """依据异常类型与结构化结果分类；禁止仅凭字符串猜测。

    ``result`` 是 ``classify_reconciliation_exception`` 的返回值，其
    ``error_class`` / ``reason_code`` / ``retryable`` 均为既有证据。HTTP 状态码等
    证据通过异常属性提供（如 ``status_code``），不解析异常消息文本。
    """

    error_class = type(exc).__name__
    result_class = str(getattr(result, "error_class", "") or "")
    code = str(getattr(result, "reason_code", "") or reason_code or "")
    retryable = bool(getattr(result, "retryable", True))
    status = getattr(exc, "status_code", None)
    code_int: int | None = None
    if isinstance(status, int):
        code_int = status
    elif isinstance(status, str) and status.isdigit():
        code_int = int(status)

    if code == "TRANSACTION_ID_CONFLICT":
        return "INVALID_ORDER_STATE"
    if code == "VALIDATION_ERROR" or isinstance(exc, (ValueError, TypeError, KeyError)):
        # 无 retryable 证据时才是永久配置错误；否则保留自动恢复能力。
        return "INVALID_ORDER_STATE" if not retryable else "UNKNOWN"
    if code_int == 429:
        return "UPSTREAM_RATE_LIMIT"
    if code_int is not None and 500 <= code_int < 600:
        return "TRANSIENT_NETWORK"
    if isinstance(exc, TimeoutError) or "Timeout" in error_class or "Timeout" in result_class:
        return "UPSTREAM_TIMEOUT"
    if isinstance(exc, BillingError):
        return "INVALID_ORDER_STATE"
    if isinstance(exc, SQLAlchemyError):
        return "DATABASE_TRANSIENT"
    if isinstance(exc, wechatpay.PaymentError):
        return "TRANSIENT_NETWORK"
    if code in {"PROVIDER_ERROR", "UPSTREAM_TIMEOUT"}:
        return "UPSTREAM_TIMEOUT"
    if code == "DATABASE_ERROR":
        return "DATABASE_TRANSIENT" if retryable else "PERMANENT_CONFIGURATION"
    return "UNKNOWN" if retryable else "PERMANENT_CONFIGURATION"


def compute_backoff(policy: BackoffPolicy, failure_count: int, failure_class: str,
                    *, now: datetime | None = None) -> tuple[float, datetime]:
    """返回 (delay_seconds, next_retry_at)；Jitter 永远 >= 基础退避时间。"""

    failures = max(1, min(int(failure_count), policy.max_failures))
    exponent = min(failures - 1, policy.exponent_cap)
    base = policy.base_seconds * (2**exponent) * policy.multiplier_for(failure_class)
    capped = min(float(base), float(policy.max_seconds))
    jitter = max(0.0, min(1.0, float(policy.jitter_ratio)))
    # 单向抖动：只在 [capped, capped * (1 + jitter)] 内取值，绝不早于最小允许时间。
    delay = capped * (1.0 + jitter * float(policy.random_fn()))
    reference = now or policy.now_fn()
    return delay, reference + timedelta(seconds=delay)


def safe_failure_reason(value: object, *, limit: int = 256) -> str:
    """脱敏并截断失败原因；不落完整堆栈/敏感信息。"""

    lines = str(value or "").splitlines()
    return (lines[0] if lines else "")[:limit]


def load_schedule_states(db, scope: str, order_ids: list[str]) -> dict[str, ReconciliationScheduleState]:
    """批量读取持久化调度状态（单条查询，避免 N+1）。"""

    if not order_ids:
        return {}
    stmt = select(ReconciliationScheduleState).where(
        ReconciliationScheduleState.scope == scope,
        ReconciliationScheduleState.order_id.in_(order_ids[:900]),
    )
    return {str(row.order_id): row for row in db.scalars(stmt)}


def _upsert_stmt(db, values: dict[str, Any]):
    table = ReconciliationScheduleState.__table__
    bind = db.get_bind()
    if bind.dialect.name == "postgresql":
        return pg_insert(table).values(values).on_conflict_do_update(
            index_elements=["scope", "order_id"],
            set_={key: values[key] for key in values if key not in ("scope", "order_id")},
        )
    return sqlite_insert(table).values(values).on_conflict_do_update(
        index_elements=["scope", "order_id"],
        set_={key: values[key] for key in values if key not in ("scope", "order_id")},
    )


def record_schedule_failure(db, *, scope: str, order_id: str, exc: BaseException,
                            result: Any = None, policy: BackoffPolicy | None = None,
                            now: datetime | None = None, reason_code: str = "") -> bool:
    """在一个事务内原子递增失败计数并写入退避时间；数据库失败返回 False。

    调用方必须在外层事务中；本函数只执行 SQL，不提交，也不吞掉账务结果。
    """

    policy = policy or get_backoff_policy()
    now = now or policy.now_fn()
    failure_class = classify_schedule_failure(exc, result, reason_code=reason_code)
    capped = max(1, int(policy.max_failures))
    table = ReconciliationScheduleState.__table__
    # 原子递增：CASE 表达式在两个方言中完全一致，不依赖数据库特定函数。
    increment = case(
        (table.c.failure_count >= capped, capped),
        else_=table.c.failure_count + 1,
    )
    values = {
        "scope": scope,
        "order_id": str(order_id),
        "failure_count": 1,
        "last_failure_at": now,
        "last_failure_class": failure_class,
        "last_failure_reason": safe_failure_reason(
            getattr(result, "detail", {}).get("reason")
            if result is not None and isinstance(getattr(result, "detail", None), dict)
            else exc
        ),
        "next_retry_at": None,
        "schedule_updated_at": now,
        "created_at": now,
    }
    bind = db.get_bind()
    insert_fn = pg_insert if bind.dialect.name == "postgresql" else sqlite_insert
    stmt = insert_fn(table).values(values).on_conflict_do_update(
        index_elements=["scope", "order_id"],
        set_={
            # 原子递增：首次插入仍为 1；上限由 CASE 保证。
            "failure_count": increment,
            "last_failure_at": now,
            "last_failure_class": failure_class,
            "last_failure_reason": values["last_failure_reason"],
            "schedule_updated_at": now,
            "next_retry_at": None,
        },
    )
    try:
        db.execute(stmt)
        row = db.scalar(
            select(ReconciliationScheduleState).where(
                ReconciliationScheduleState.scope == scope,
                ReconciliationScheduleState.order_id == str(order_id),
            )
        )
        if row is None:
            return False
        delay, retry_at = compute_backoff(
            policy, int(row.failure_count), failure_class, now=now
        )
        row.next_retry_at = retry_at
        row.schedule_updated_at = now
        observability.increment("bidcraft_reconciliation_schedule_failure_total")
        observability.observe("bidcraft_reconciliation_schedule_backoff_seconds", delay)
        return True
    except SQLAlchemyError:
        # 不抛出：账务结果已经由 SAVEPOINT 隔离，调度失败不能回滚已正确完成的入账。
        # 但调用方必须把该订单标记为「调度写回失败」，绝不报告为调度成功。
        observability.increment("bidcraft_reconciliation_schedule_write_failure_total")
        return False


def record_schedule_success(db, *, scope: str, order_id: str,
                            policy: BackoffPolicy | None = None,
                            now: datetime | None = None) -> bool:
    """成功后清空退避状态；返回是否成功写回。"""

    policy = policy or get_backoff_policy()
    now = now or policy.now_fn()
    values = {
        "scope": scope,
        "order_id": str(order_id),
        "failure_count": 0,
        "next_retry_at": None,
        "last_failure_at": None,
        "last_failure_class": None,
        "last_failure_reason": None,
        "last_success_at": now,
        "schedule_updated_at": now,
        "created_at": now,
    }
    try:
        db.execute(_upsert_stmt(db, values))
        observability.increment("bidcraft_reconciliation_schedule_success_total")
        return True
    except SQLAlchemyError:
        observability.increment("bidcraft_reconciliation_schedule_write_failure_total")
        return False


def prune_schedule_state(db, *, max_rows: int = 20_000,
                         policy: BackoffPolicy | None = None) -> int:
    """有界清理：删除长期成功且久未更新的状态，避免状态无限增长。"""

    policy = policy or get_backoff_policy()
    cutoff = policy.now_fn() - timedelta(days=30)
    total = int(db.scalar(select(func.count()).select_from(ReconciliationScheduleState)) or 0)
    if total <= max_rows:
        return 0
    excess = total - max_rows
    ids = db.execute(
        select(ReconciliationScheduleState.scope, ReconciliationScheduleState.order_id)
        .where(
            ReconciliationScheduleState.failure_count == 0,
            ReconciliationScheduleState.schedule_updated_at < cutoff,
        )
        .order_by(ReconciliationScheduleState.schedule_updated_at)
        .limit(excess)
    ).all()
    for scope, order_id in ids:
        db.execute(
            ReconciliationScheduleState.__table__.delete().where(
                ReconciliationScheduleState.scope == scope,
                ReconciliationScheduleState.order_id == order_id,
            )
        )
    return len(ids)


# ---------------------------------------------------------------------------
# 原子扫描租约（SQLite 条件 UPDATE；PostgreSQL 保留 SKIP LOCKED 并复用 fencing）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScanLease:
    scope: str
    owner: str
    token: str
    generation: int
    expires_at: datetime

    def matches(self, row: ReconciliationCursor | None, *, now: datetime) -> bool:
        """fencing 校验：owner + token + generation + 未过期必须全部一致。"""

        return bool(
            row is not None
            and row.lease_owner == self.owner
            and row.lease_token == self.token
            and int(row.lease_generation or 0) == self.generation
            and row.lease_expires_at is not None
            and row.lease_expires_at > now
        )


def _ensure_cursor_row(db, scope: str, now: datetime) -> None:
    values = {"scope": scope, "updated_at": now, "cycle": 0}
    bind = db.get_bind()
    if bind.dialect.name == "postgresql":
        stmt = pg_insert(ReconciliationCursor.__table__).values(values)
        stmt = stmt.on_conflict_do_nothing(index_elements=["scope"])
    else:
        stmt = sqlite_insert(ReconciliationCursor.__table__).values(values)
        stmt = stmt.on_conflict_do_nothing(index_elements=["scope"])
    db.execute(stmt)


def acquire_scan_lease(db, *, scope: str, owner: str, ttl_seconds: float = 30.0,
                       now: datetime | None = None,
                       busy_retries: int = 3) -> ScanLease | None:
    """原子抢占 Scope 租约；仅当条件 UPDATE 影响一行时返回成功。

    同一 owner 可以续租（幂等抢占）；过期租约可被任意 worker 抢占。
    对 SQLite locked/busy 做有限重试，不无限等待。
    """

    from sqlalchemy.exc import OperationalError

    now = now or utc_now()
    expires = now + timedelta(seconds=max(0.01, float(ttl_seconds)))
    token = uuid.uuid4().hex
    table = ReconciliationCursor.__table__
    for attempt in range(max(1, int(busy_retries))):
        try:
            _ensure_cursor_row(db, scope, now)
            stmt = (
                update(table)
                .where(table.c.scope == scope)
                .where(
                    (table.c.lease_expires_at.is_(None))
                    | (table.c.lease_expires_at < now)
                    | (table.c.lease_owner == owner)
                )
                .values(
                    lease_owner=owner,
                    lease_token=token,
                    lease_expires_at=expires,
                    lease_generation=table.c.lease_generation + 1,
                    lease_acquired_at=now,
                    updated_at=now,
                )
            )
            result = db.execute(stmt)
            if int(result.rowcount or 0) != 1:
                observability.increment("bidcraft_reconciliation_lease_acquire_busy_total")
                return None
            row = db.scalar(select(ReconciliationCursor).where(table.c.scope == scope))
            lease = ScanLease(scope, owner, token, int(row.lease_generation), expires)
            observability.increment("bidcraft_reconciliation_lease_acquire_total")
            return lease
        except OperationalError:
            # 事务已失效，回滚后由上层有限重试；绝不无限等待。
            try:
                db.rollback()
            except SQLAlchemyError:
                pass
            if attempt + 1 >= max(1, int(busy_retries)):
                observability.increment("bidcraft_reconciliation_lease_db_busy_total")
                return None
    return None


def verify_scan_lease(db, lease: ScanLease, *, now: datetime | None = None) -> bool:
    now = now or utc_now()
    row = db.scalar(
        select(ReconciliationCursor).where(ReconciliationCursor.scope == lease.scope)
    )
    valid = lease.matches(row, now=now)
    if not valid:
        observability.increment("bidcraft_reconciliation_stale_worker_rejected_total")
    return valid


def refresh_scan_lease(db, lease: ScanLease, *, ttl_seconds: float = 30.0,
                       now: datetime | None = None) -> ScanLease | None:
    """心跳续租；必须校验 token + generation，失败返回 None 且调用方必须停止扫描。"""

    if not verify_scan_lease(db, lease, now=now):
        return None
    now = now or utc_now()
    expires = now + timedelta(seconds=max(0.01, float(ttl_seconds)))
    table = ReconciliationCursor.__table__
    stmt = (
        update(table)
        .where(table.c.scope == lease.scope)
        .where(table.c.lease_owner == lease.owner)
        .where(table.c.lease_token == lease.token)
        .where(table.c.lease_generation == lease.generation)
        .values(lease_expires_at=expires, updated_at=now)
    )
    result = db.execute(stmt)
    if int(result.rowcount or 0) != 1:
        observability.increment("bidcraft_reconciliation_stale_worker_rejected_total")
        return None
    observability.increment("bidcraft_reconciliation_lease_refresh_total")
    return replace(lease, expires_at=expires)


def release_scan_lease(db, lease: ScanLease) -> bool:
    """正常释放；旧 worker 绝不能释放新 lease（同时校验 token/generation）。"""

    table = ReconciliationCursor.__table__
    stmt = (
        update(table)
        .where(table.c.scope == lease.scope)
        .where(table.c.lease_owner == lease.owner)
        .where(table.c.lease_token == lease.token)
        .where(table.c.lease_generation == lease.generation)
        .values(
            lease_owner="",
            lease_token="",
            lease_expires_at=None,
            lease_acquired_at=None,
            updated_at=utc_now(),
        )
    )
    result = db.execute(stmt)
    released = int(result.rowcount or 0) == 1
    if released:
        observability.increment("bidcraft_reconciliation_lease_release_total")
    else:
        observability.increment("bidcraft_reconciliation_stale_worker_rejected_total")
    return released
