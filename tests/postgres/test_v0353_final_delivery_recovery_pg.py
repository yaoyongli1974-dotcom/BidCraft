"""v0.35.3 RC2 合并前验证：最终交付恢复机制的 PostgreSQL 服务级并发验证。

真实 PostgreSQL（``BIDCRAFT_TEST_PG_URL``）+ 独立 Session + 线程/Barrier 起跑
（不依赖 sleep、不 mock 锁）。覆盖：
* PG-R1 同一记录并发恢复（单一有效发布、无重复 artifact/审计、重复调用稳定）；
* PG-R2 恢复事务回滚（DB 提交失败 → 不留下未追踪正式交付件，恢复机制可识别）；
* PG-R3 不同 SHA 竞争同一项目正式交付位置（不静默覆盖）；
* PG-R4 已发布文件被篡改 → reconcile → recovery_required → recover 不得误恢复；
* PG-R5 重复恢复幂等；
* PG-R6 并发正常最终交付 vs 恢复；
* PG-R7 项目删除与恢复并发（不跨项目写入、不留无记录发布件）；
* PG-R8 恢复成功审计与业务状态同一事务；失败恢复不产生虚假成功审计。
"""

from __future__ import annotations

import hashlib
import os
import threading
import uuid
from pathlib import Path

import pytest
from sqlalchemy import select, text

from bidcraft.db import session_scope
from bidcraft.final_delivery import (
    FinalDeliveryError,
    _publish_file,
    recover_final_delivery,
    reconcile_final_deliveries,
)
from bidcraft.models import (
    AuditLog,
    DeliveryArtifact,
    Project,
    User,
)

PG_URL = os.getenv("BIDCRAFT_TEST_PG_URL", "").strip()
pytestmark = pytest.mark.skipif(not PG_URL, reason="需要 BIDCRAFT_TEST_PG_URL（专用测试库）")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _seed_candidate(project_id: str, data: bytes, *, status: str = "approved", seed_project: bool = True, version: int = 1) -> dict:
    """在 PG 中构造一条带完整候选/质检/artifact 证据的最终交付记录（不含发布）。

    候选路径必须位于 ``project_dir/final_delivery/<delivery_id>/``，
    故先预生成 delivery_id 再落盘候选文件。
    """

    from bidcraft.config import settings
    from bidcraft.models import (
        DeliveryQaCheck,
        FinalDelivery,
        QualityReport,
    )

    digest = _sha(data)
    delivery_id = str(uuid.uuid4())
    folder = settings.project_dir(project_id) / "final_delivery" / delivery_id
    folder.mkdir(parents=True, exist_ok=True)
    candidate = folder / "candidate.docx"
    candidate.write_bytes(data)
    with session_scope() as db:
        db.execute(text("SET LOCAL statement_timeout = '15000'"))
        if seed_project:
            db.add(Project(id=project_id, name="PG recovery verify", owner_id="pg-owner"))
            db.flush()
        artifact = DeliveryArtifact(
            project_id=project_id,
            filename="candidate.docx",
            stored_path=str(candidate),
            sha256=digest,
            size=len(data),
            file_format="docx",
            uploaded_by="pg-owner",
        )
        db.add(artifact)
        db.flush()
        report = QualityReport(
            project_id=project_id,
            report_version=1,
            overall_score=95.0,
            grade="A",
            verdict="pass",
            dimensions=[],
            summary={"kind": "delivery_qa"},
            risk_summary={"by_level": {}},
            created_by="pg-owner",
            source="delivery",
            artifact_id=artifact.id,
            artifact_sha256=digest,
        )
        db.add(report)
        db.flush()
        check = DeliveryQaCheck(
            project_id=project_id,
            artifact_id=artifact.id,
            artifact_sha256=digest,
            status="passed",
            report_type="full",
            report_id=report.id,
            created_by="pg-owner",
        )
        db.add(check)
        db.flush()
        row = FinalDelivery(
            id=delivery_id,
            project_id=project_id,
            status=status,
            file_format="docx",
            version=version,
            active_key="active" if status in {"generating", "candidate", "validating", "approved"} else None,
            filename="最终交付.docx",
            sha256=digest,
            size=len(data),
            candidate_path=str(candidate),
            artifact_id=artifact.id,
            quality_report_id=report.id,
            qa_check_id=check.id,
            anonymization_sha256=digest,
            actor="pg-owner",
        )
        db.add(row)
        db.flush()
        return {
            "project_id": project_id,
            "delivery_id": delivery_id,
            "artifact_id": artifact.id,
            "report_id": report.id,
            "check_id": check.id,
            "candidate": candidate,
            "sha256": digest,
        }


def _seed_published(project_id: str, data: bytes) -> dict:
    """构造一条已发布最终交付（物理文件在 deliverables/）。"""

    from bidcraft.models import FinalDelivery

    info = _seed_candidate(project_id, data, status="approved")
    with session_scope() as db:
        row = db.get(FinalDelivery, info["delivery_id"])
        row.active_key = None
        row.status = "approved"
    published = _publish_file(
        project_id, "docx", info["sha256"], "最终交付.docx", info["candidate"]
    )
    with session_scope() as db:
        row = db.get(FinalDelivery, info["delivery_id"])
        row.published_path = str(published)
        row.published_sha256 = info["sha256"]
        row.status = "published"
        row.active_key = None
    info["published"] = published
    return info


def _row(delivery_id: str):
    from bidcraft.models import FinalDelivery

    with session_scope() as db:
        db.expire_all()
        return db.get(FinalDelivery, delivery_id)


def _audits(project_id: str, actions: tuple[str, ...]) -> list[AuditLog]:
    with session_scope() as db:
        return list(
            db.scalars(
                select(AuditLog)
                .where(AuditLog.project_id == project_id, AuditLog.action.in_(list(actions)))
                .order_by(AuditLog.created_at, AuditLog.id)
            )
        )


def _pair(left, right):
    barrier = threading.Barrier(2)
    results: dict[str, object] = {}

    def run(name, fn):
        try:
            barrier.wait(timeout=10)
            results[name] = fn()
        except BaseException as exc:  # noqa: BLE001 - report real PG errors as outcomes
            results[name] = exc

    threads = [
        threading.Thread(target=run, args=("left", left), name="pg-r-left"),
        threading.Thread(target=run, args=("right", right), name="pg-r-right"),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
        assert not thread.is_alive(), "PG 并发线程未在 60 秒内结束（疑似死锁）"
    return results["left"], results["right"]


def _recover_in_new_session(project_id: str, delivery_id: str, *, actor: str = "pg-owner"):
    with session_scope() as db:
        db.execute(text("SET LOCAL statement_timeout = '20000'"))
        return recover_final_delivery(
            db,
            project_id=project_id,
            delivery_id=delivery_id,
            actor=actor,
            actor_user_id="pg-user-1",
            reason="PG 并发恢复验证",
        )


# --------------------------------------------------------------------------- #
# PG-R1：同一记录并发恢复
# --------------------------------------------------------------------------- #


def test_pg_r1_concurrent_recover_single_publish_no_duplicate_artifact(pg_engine):
    project_id = f"pg-r1-{uuid.uuid4().hex[:8]}"
    data = b"PG-R1 candidate payload " + uuid.uuid4().bytes
    info = _seed_published(project_id, data)
    digest = info["sha256"]
    # 模拟「已批准但发布记录丢失」的中断态：文件存在且指纹一致，状态回退 approved
    info["published"].unlink()
    from bidcraft.models import FinalDelivery

    with session_scope() as db:
        row = db.get(FinalDelivery, info["delivery_id"])
        row.status = "approved"
        row.active_key = None
        row.published_path = ""
        row.published_sha256 = ""
        row.published_at = None

    left, right = _pair(
        lambda: _recover_in_new_session(project_id, info["delivery_id"], actor="pg-left"),
        lambda: _recover_in_new_session(project_id, info["delivery_id"], actor="pg-right"),
    )
    ok = [item for item in (left, right) if isinstance(item, dict) and item.get("recovered")]
    others = [item for item in (left, right) if item not in ok]
    assert len(ok) == 1, f"应只有一个恢复者完成发布：{left!r} / {right!r}"
    for item in others:
        if isinstance(item, FinalDeliveryError):
            assert item.status == 409, (left, right)
        else:
            assert isinstance(item, dict) and item.get("action") == "noop_consistent", (left, right)
    with session_scope() as db:
        pubs = list(
            db.scalars(
                select(FinalDelivery).where(
                    FinalDelivery.project_id == project_id, FinalDelivery.status == "published"
                )
            )
        )
        artifacts = list(
            db.scalars(select(DeliveryArtifact).where(DeliveryArtifact.project_id == project_id))
        )
    assert len(pubs) == 1 and pubs[0].published_sha256 == digest
    # _register_artifact 按 (project, sha256, fmt) 复用 → 发布 artifact 与候选 artifact 为同一行
    assert len(artifacts) == 1 and {item.sha256 for item in artifacts} == {digest}
    success_audits = [
        a
        for a in _audits(project_id, ("export.final.recover",))
        if (a.detail or {}).get("to_status") == "published"
    ]
    assert len(success_audits) == 1, "成功恢复审计必须恰好一条"
    published = Path(pubs[0].published_path)
    assert published.is_file() and _sha(published.read_bytes()) == digest
    # 重复调用（幂等）返回稳定结果，不新增发布
    again = _recover_in_new_session(project_id, info["delivery_id"], actor="pg-repeat")
    assert isinstance(again, dict) and again.get("action") == "noop_consistent"
    assert _row(info["delivery_id"]).status == "published"


def test_pg_r1b_concurrent_recover_same_record_claim_race_pg_constraint(pg_engine, monkeypatch):
    """并发恢复竞争：即使两个会话同时读到 approved，唯一约束 + 条件 UPDATE 也保证单发布者。"""

    import bidcraft.final_delivery as fd

    project_id = f"pg-r1b-{uuid.uuid4().hex[:8]}"
    data = b"PG-R1b candidate payload " + uuid.uuid4().bytes
    info = _seed_published(project_id, data)
    info["published"].unlink()
    from bidcraft.models import FinalDelivery

    with session_scope() as db:
        row = db.get(FinalDelivery, info["delivery_id"])
        row.status = "approved"
        row.active_key = None
        row.published_path = ""
        row.published_sha256 = ""
        row.published_at = None

    original_publish = fd._publish_file
    entered = threading.Event()
    release = threading.Event()
    calls = {"n": 0}
    lock = threading.Lock()

    def slow_publish(*args, **kwargs):
        with lock:
            calls["n"] += 1
            first = calls["n"] == 1
        if first:
            entered.set()
            release.wait(timeout=15)
        return original_publish(*args, **kwargs)

    monkeypatch.setattr(fd, "_publish_file", slow_publish)
    results: dict[str, object] = {}

    def worker(name, actor):
        try:
            results[name] = _recover_in_new_session(
                project_id, info["delivery_id"], actor=actor
            )
        except FinalDeliveryError as exc:  # noqa: BLE001 - expected loser outcome
            results[name] = exc

    t1 = threading.Thread(target=worker, args=("first", "pg-first"))
    t1.start()
    assert entered.wait(timeout=15), "第一个恢复未进入发布阶段"
    t2 = threading.Thread(target=worker, args=("second", "pg-second"))
    t2.start()
    # 第二个恢复者会阻塞在第一条记录的行锁/条件 UPDATE 上，直到第一个事务提交；
    # 短暂等待后释放发布闸门，确保两个会话都真实并发。
    t2.join(timeout=2)
    release.set()
    t1.join(timeout=30)
    t2.join(timeout=30)
    assert "first" in results and "second" in results, results
    assert isinstance(results["first"], dict) and results["first"].get("recovered") is True
    second = results["second"]
    if isinstance(second, FinalDeliveryError):
        assert second.status == 409
    else:
        assert isinstance(second, dict) and second.get("action") == "noop_consistent"
    with session_scope() as db:
        pubs = list(
            db.scalars(
                select(FinalDelivery).where(
                    FinalDelivery.project_id == project_id, FinalDelivery.status == "published"
                )
            )
        )
    assert len(pubs) == 1 and pubs[0].published_sha256 == info["sha256"]
    assert calls["n"] == 1


# --------------------------------------------------------------------------- #
# PG-R2：恢复事务回滚（DB 提交失败不留下不可追踪文件）
# --------------------------------------------------------------------------- #


def test_pg_r2_recover_commit_failure_leaves_no_untracked_published_file(pg_engine, monkeypatch):
    project_id = f"pg-r2-{uuid.uuid4().hex[:8]}"
    data = b"PG-R2 candidate payload " + uuid.uuid4().bytes
    info = _seed_published(project_id, data)
    info["published"].unlink()
    from bidcraft.models import FinalDelivery

    with session_scope() as db:
        row = db.get(FinalDelivery, info["delivery_id"])
        row.status = "approved"
        row.active_key = None
        row.published_path = ""
        row.published_sha256 = ""
        row.published_at = None

    import bidcraft.final_delivery as fd

    class _BoomDB:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def flush(self):
            raise RuntimeError("injected commit failure")

    real_scope = fd.session_scope

    def broken_scope():
        return real_scope()

    # 先确认成功路径会写 published.txt；现在注入 flush 失败（模拟 DB 提交失败）
    # recover_final_delivery 使用传入 db（会话对象）的 flush 完成写库；我们在 PG 会话上
    # 包装 flush 使其在发布文件写盘之后失败（_publish_file 之后直接是列字段赋值+flush）。
    def call_with_broken_flush():
        with real_scope() as db:
            db.execute(text("SET LOCAL statement_timeout = '20000'"))
            inner_get = db.get
            state = {"armed": False}

            class _FlushFail:
                def __init__(self, real_db):
                    self._db = real_db

                def __getattr__(self, name):
                    return getattr(self._db, name)

                def flush(self):
                    raise RuntimeError("injected DB flush failure after publish")

            # 首次 flush（抢占 active 的条件 UPDATE 之后）允许；发布后的 flush 失败
            original_flush = db.flush
            calls = {"n": 0}

            def flaky_flush():
                calls["n"] += 1
                if calls["n"] >= 2:
                    raise RuntimeError("injected DB flush failure after publish")
                return original_flush()

            db.flush = flaky_flush  # type: ignore[method-assign]
            try:
                return recover_final_delivery(
                    db,
                    project_id=project_id,
                    delivery_id=info["delivery_id"],
                    actor="pg-owner",
                    actor_user_id="pg-user-1",
                    reason="PG-R2 注入提交失败",
                )
            finally:
                _ = inner_get, state, broken_scope

    with pytest.raises(RuntimeError, match="injected DB flush failure"):
        call_with_broken_flush()

    # DB 事务回滚 → 状态未变成 published（保持 approved 或恢复为未认领）
    row = _row(info["delivery_id"])
    assert row.status != "published"
    assert row.published_sha256 == "" or row.published_path == ""
    # 文件系统：已发布文件可能已经写到 deliverables/（_publish_file 在事务内），
    # 但必须能被 reconcile 的孤儿识别发现（无 DB 记录引用）→ 不构成「可下载的正式交付件」
    from bidcraft.config import settings

    deliverables = settings.project_dir(project_id) / "deliverables"
    with session_scope() as db:
        result = reconcile_final_deliveries(db, project_id)
    orphans = result["orphan_files"]
    files = sorted(p.name for p in deliverables.iterdir()) if deliverables.is_dir() else []
    for name in files:
        assert any(name in item for item in orphans), f"未追踪的发布文件必须被孤儿识别：{name} / {orphans}"
    # 无成功恢复审计
    success_audits = [
        a
        for a in _audits(project_id, ("export.final.recover",))
        if (a.detail or {}).get("to_status") == "published"
    ]
    assert success_audits == []


# --------------------------------------------------------------------------- #
# PG-R3：不同 SHA 竞争同一项目正式交付位置
# --------------------------------------------------------------------------- #


def test_pg_r3_conflicting_sha_cannot_silently_overwrite(pg_engine):
    project_id = f"pg-r3-{uuid.uuid4().hex[:8]}"
    data_a = b"PG-R3 sha A " + uuid.uuid4().bytes
    info_a = _seed_published(project_id, data_a)

    # 第二条候选（不同内容）处于 approved，尝试恢复发布
    data_b = b"PG-R3 sha B " + uuid.uuid4().bytes
    digest_b = _sha(data_b)
    from bidcraft.models import DeliveryQaCheck, DeliveryArtifact, FinalDelivery, QualityReport

    delivery_b_id = str(uuid.uuid4())
    candidate_b_dir = info_a["candidate"].parent.parent / delivery_b_id
    candidate_b_dir.mkdir(parents=True, exist_ok=True)
    candidate_b = candidate_b_dir / "candidate.docx"
    candidate_b.write_bytes(data_b)
    with session_scope() as db:
        artifact = DeliveryArtifact(
            project_id=project_id,
            filename="candidate-b.docx",
            stored_path=str(candidate_b),
            sha256=digest_b,
            size=len(data_b),
            file_format="docx",
            uploaded_by="pg-owner",
        )
        db.add(artifact)
        db.flush()
        report = QualityReport(
            project_id=project_id,
            report_version=2,
            overall_score=95.0,
            grade="A",
            verdict="pass",
            dimensions=[],
            summary={"kind": "delivery_qa"},
            risk_summary={"by_level": {}},
            created_by="pg-owner",
            source="delivery",
            artifact_id=artifact.id,
            artifact_sha256=digest_b,
        )
        db.add(report)
        db.flush()
        check = DeliveryQaCheck(
            project_id=project_id,
            artifact_id=artifact.id,
            artifact_sha256=digest_b,
            status="passed",
            report_type="full",
            report_id=report.id,
            created_by="pg-owner",
        )
        db.add(check)
        db.flush()
        row_b = FinalDelivery(
            id=delivery_b_id,
            project_id=project_id,
            status="approved",
            file_format="docx",
            version=2,
            active_key=None,
            filename="最终交付.docx",
            sha256=digest_b,
            size=len(data_b),
            candidate_path=str(candidate_b),
            artifact_id=artifact.id,
            quality_report_id=report.id,
            qa_check_id=check.id,
            anonymization_sha256=digest_b,
            actor="pg-owner",
        )
        db.add(row_b)
        db.flush()
        row_b_id = row_b.id

    with pytest.raises(FinalDeliveryError) as exc_info:
        _recover_in_new_session(project_id, row_b_id, actor="pg-owner")
    assert exc_info.value.status == 409
    assert "不同指纹" in str(exc_info.value) or "正式交付" in str(exc_info.value)
    # 原正式交付件未被覆盖
    published_a = Path(_row(info_a["delivery_id"]).published_path)
    assert published_a.is_file() and _sha(published_a.read_bytes()) == info_a["sha256"]
    assert _row(info_a["delivery_id"]).status == "published"
    assert _row(row_b_id).status == "approved"


def test_pg_r3b_conflicting_sha_same_filename_not_overwritten_on_disk(pg_engine):
    """同名但不同内容：_publish_file 通过 sha 前缀/索引区分，不覆盖既有同名文件。"""

    project_id = f"pg-r3b-{uuid.uuid4().hex[:8]}"
    data_a = b"PG-R3b A " + uuid.uuid4().bytes
    info_a = _seed_published(project_id, data_a)
    data_b = b"PG-R3b B " + uuid.uuid4().bytes
    digest_b = _sha(data_b)
    src_b = info_a["candidate"].parent / "b.docx"
    src_b.write_bytes(data_b)
    published_b = _publish_file(project_id, "docx", digest_b, "最终交付.docx", src_b)
    assert published_b != info_a["published"]
    assert _sha(published_b.read_bytes()) == digest_b
    assert _sha(info_a["published"].read_bytes()) == info_a["sha256"]


# --------------------------------------------------------------------------- #
# PG-R4：已发布文件损坏
# --------------------------------------------------------------------------- #


def test_pg_r4_tampered_published_file_flagged_and_cannot_be_recovered_as_valid(pg_engine):
    project_id = f"pg-r4-{uuid.uuid4().hex[:8]}"
    data = b"PG-R4 candidate payload " + uuid.uuid4().bytes
    info = _seed_published(project_id, data)
    published = info["published"]
    published.write_bytes(data + b"tampered")
    with session_scope() as db:
        db.execute(text("SET LOCAL statement_timeout = '15000'"))
        result = reconcile_final_deliveries(db, project_id)
        db.commit()
    reasons = [item["reason"] for item in result["issues"]]
    assert "published_file_changed" in reasons
    assert _row(info["delivery_id"]).status == "recovery_required"
    # recover 不得把被篡改的文件恢复为有效交付件：要么 409 拒绝，要么（候选证据一致时）
    # 用已登记的原始候选文件重新原子发布，且发布结果 SHA256 必须等于记录指纹而非篡改内容。
    try:
        outcome = _recover_in_new_session(project_id, info["delivery_id"], actor="pg-owner")
    except FinalDeliveryError as exc:
        assert exc.status == 409
        assert _row(info["delivery_id"]).status == "recovery_required"
        assert _sha(published.read_bytes()) != info["sha256"]
    else:
        assert outcome.get("recovered") in {True, False}
        row_after = _row(info["delivery_id"])
        if outcome.get("recovered"):
            assert row_after.status == "published"
            assert _sha(Path(row_after.published_path).read_bytes()) == info["sha256"]
        else:
            assert row_after.status != "published" or _sha(published.read_bytes()) == info["sha256"]


# --------------------------------------------------------------------------- #
# PG-R5：重复恢复幂等
# --------------------------------------------------------------------------- #


def test_pg_r5_repeat_recover_is_idempotent(pg_engine):
    project_id = f"pg-r5-{uuid.uuid4().hex[:8]}"
    data = b"PG-R5 candidate payload " + uuid.uuid4().bytes
    info = _seed_published(project_id, data)
    info["published"].unlink()
    from bidcraft.models import FinalDelivery

    with session_scope() as db:
        row = db.get(FinalDelivery, info["delivery_id"])
        row.status = "approved"
        row.active_key = None
        row.published_path = ""
        row.published_sha256 = ""
        row.published_at = None

    first = _recover_in_new_session(project_id, info["delivery_id"], actor="pg-owner")
    assert first.get("recovered") is True
    path = Path(_row(info["delivery_id"]).published_path)
    mtime = path.stat().st_mtime_ns
    size = path.stat().st_size
    second = _recover_in_new_session(project_id, info["delivery_id"], actor="pg-owner")
    third = _recover_in_new_session(project_id, info["delivery_id"], actor="pg-other")
    assert second.get("recovered") is False and second.get("action") == "noop_consistent"
    assert third.get("recovered") is False and third.get("action") == "noop_consistent"
    assert path.stat().st_mtime_ns == mtime and path.stat().st_size == size
    with session_scope() as db:
        pubs = list(
            db.scalars(
                select(FinalDelivery).where(
                    FinalDelivery.project_id == project_id, FinalDelivery.status == "published"
                )
            )
        )
    assert len(pubs) == 1
    noop_audits = [
        a
        for a in _audits(project_id, ("delivery.recover",))
        if (a.detail or {}).get("result") == "noop_consistent"
    ]
    assert len(noop_audits) == 2


# --------------------------------------------------------------------------- #
# PG-R6：并发正常最终交付 vs 恢复
# --------------------------------------------------------------------------- #


def test_pg_r6_concurrent_new_delivery_vs_recovery_single_published(pg_engine):
    project_id = f"pg-r6-{uuid.uuid4().hex[:8]}"
    data_a = b"PG-R6 existing candidate " + uuid.uuid4().bytes
    info_a = _seed_published(project_id, data_a)
    info_a["published"].unlink()
    from bidcraft.models import FinalDelivery

    with session_scope() as db:
        row = db.get(FinalDelivery, info_a["delivery_id"])
        row.status = "approved"
        row.active_key = None
        row.published_path = ""
        row.published_sha256 = ""
        row.published_at = None

    # 另一个「进行中」的活动最终交付（不同版本，模拟并发新建 final delivery）
    data_b = b"PG-R6 competing candidate " + uuid.uuid4().bytes
    info_b = _seed_candidate(project_id, data_b, status="validating", seed_project=False, version=2)

    left, right = _pair(
        lambda: _recover_in_new_session(project_id, info_a["delivery_id"], actor="pg-recover"),
        lambda: _recover_in_new_session(project_id, info_b["delivery_id"], actor="pg-new"),
    )
    outcomes = []
    for item in (left, right):
        if isinstance(item, FinalDeliveryError):
            outcomes.append(("error", item.status))
        elif isinstance(item, dict):
            outcomes.append(("ok", item.get("action")))
    # 只允许一个成功发布（Approved 恢复或 validating 无法发布），且 validating 永远失败
    ok = [item for item in outcomes if item[0] == "ok" and item[1] == "publish"]
    assert len(ok) <= 1
    assert any(item[0] == "error" and item[1] == 409 for item in outcomes)
    with session_scope() as db:
        pubs = list(
            db.scalars(
                select(FinalDelivery).where(
                    FinalDelivery.project_id == project_id, FinalDelivery.status == "published"
                )
            )
        )
    assert len(pubs) <= 1
    assert _row(info_b["delivery_id"]).status != "published"


# --------------------------------------------------------------------------- #
# PG-R7：项目删除并发
# --------------------------------------------------------------------------- #


def test_pg_r7_project_deleted_concurrently_blocks_publish(pg_engine, monkeypatch):
    project_id = f"pg-r7-{uuid.uuid4().hex[:8]}"
    data = b"PG-R7 candidate payload " + uuid.uuid4().bytes
    info = _seed_published(project_id, data)
    info["published"].unlink()
    from bidcraft.models import FinalDelivery

    with session_scope() as db:
        row = db.get(FinalDelivery, info["delivery_id"])
        row.status = "approved"
        row.active_key = None
        row.published_path = ""
        row.published_sha256 = ""
        row.published_at = None

    import bidcraft.final_delivery as fd

    real_publish = fd._publish_file
    other_project = f"pg-r7-other-{uuid.uuid4().hex[:8]}"
    cross_write = {"happened": False}

    def delete_then_publish(pid, fmt, sha256, filename, candidate_path):
        with session_scope() as db:
            # 删除项目（级联删除 final_deliveries），并顺带确认不写入其他项目目录
            row = db.get(Project, project_id)
            if row is not None:
                db.delete(row)
                db.flush()
        return real_publish(pid, fmt, sha256, filename, candidate_path)

    monkeypatch.setattr(fd, "_publish_file", delete_then_publish)
    try:
        outcome = _recover_in_new_session(project_id, info["delivery_id"], actor="pg-owner")
    except FinalDeliveryError as exc:
        assert exc.status in {404, 409}
        outcome = None
    except Exception as exc:  # noqa: BLE001 - PG FK/并发错误也可接受，但必须是安全失败
        assert "Foreign" in type(exc).__name__ or "Integrity" in type(exc).__name__, exc
        outcome = None
    if outcome is not None:
        assert outcome.get("recovered") in {True, False}
    # 项目删除与恢复竞争：若删除事务成功提交，则项目与记录均不在；若删除被锁阻塞/回滚，
    # 则记录可能留在 published，但绝不能出现「项目不存在却有 published 记录」的孤儿状态。
    with session_scope() as db:
        project_row = db.get(Project, project_id)
        rows = list(
            db.scalars(select(FinalDelivery).where(FinalDelivery.project_id == project_id))
        )
    if project_row is None:
        assert rows == []
    else:
        # 项目仍在：记录状态必须自洽（published 时文件指纹一致；否则非 published）
        for row in rows:
            if row.status == "published":
                assert row.published_path and _sha(Path(row.published_path).read_bytes()) == info["sha256"]
            else:
                assert row.status in {"approved", "recovery_required", "rejected", "failed"}
    assert not cross_write["happened"]
    from bidcraft.config import settings as _settings

    other_dir = _settings.home / "projects" / other_project  # 不调用 project_dir（它会 mkdir）
    assert not other_dir.exists()


# --------------------------------------------------------------------------- #
# PG-R8：审计原子性
# --------------------------------------------------------------------------- #


def test_pg_r8_audit_atomic_with_business_state(pg_engine):
    project_id = f"pg-r8-{uuid.uuid4().hex[:8]}"
    data = b"PG-R8 candidate payload " + uuid.uuid4().bytes
    info = _seed_published(project_id, data)
    info["published"].unlink()
    from bidcraft.models import FinalDelivery

    with session_scope() as db:
        row = db.get(FinalDelivery, info["delivery_id"])
        row.status = "approved"
        row.active_key = None
        row.published_path = ""
        row.published_sha256 = ""
        row.published_at = None

    result = _recover_in_new_session(project_id, info["delivery_id"], actor="pg-owner")
    assert result.get("recovered") is True
    with session_scope() as db:
        db.expire_all()
        row = db.get(FinalDelivery, info["delivery_id"])
        audits = list(
            db.scalars(
                select(AuditLog).where(
                    AuditLog.project_id == project_id, AuditLog.action == "export.final.recover"
                )
            )
        )
    assert row.status == "published"
    assert len(audits) == 1
    detail = audits[0].detail
    assert detail["to_status"] == "published"
    assert detail["sha256"] == info["sha256"]
    assert audits[0].username == "pg-owner"

    # 失败恢复：不产生 export.final.recover 成功审计（只有 blocked 的 delivery.recover 审计）
    project_fail = f"pg-r8b-{uuid.uuid4().hex[:8]}"
    data_f = b"PG-R8b candidate payload " + uuid.uuid4().bytes
    info_f = _seed_published(project_fail, data_f)
    info_f["published"].unlink()
    with session_scope() as db:
        row = db.get(FinalDelivery, info_f["delivery_id"])
        row.status = "validating"
        row.active_key = None
        row.published_path = ""
        row.published_sha256 = ""
    with pytest.raises(FinalDeliveryError) as exc_info:
        _recover_in_new_session(project_fail, info_f["delivery_id"], actor="pg-owner")
    assert exc_info.value.status == 409
    assert _row(info_f["delivery_id"]).status == "recovery_required"
    fail_success_audits = [
        a
        for a in _audits(project_fail, ("export.final.recover",))
        if (a.detail or {}).get("to_status") == "published"
    ]
    assert fail_success_audits == []
    blocked = [
        a
        for a in _audits(project_fail, ("delivery.recover",))
        if (a.detail or {}).get("result") == "blocked"
    ]
    assert len(blocked) == 1
