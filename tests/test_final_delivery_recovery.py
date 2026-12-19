"""v0.35.3 RC2 P0：最终交付状态机故障恢复矩阵与路径/并发安全。

覆盖任务书 3.2 故障注入矩阵：
* 候选生成前/后进程退出（generating / candidate / validating）；
* 审批后进程退出（approved 但未发布）；
* 已发布文件与 DB 记录不一致（文件缺失 / 被篡改）；
* approved 的候选被改动；
* 恢复幂等、并发恢复、恢复审计完整性；
* 路径穿越与符号链接逃逸；跨项目同名文件的孤儿识别；项目删除并发。
"""

from __future__ import annotations

import hashlib
import sys
import threading
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from sqlalchemy import select  # noqa: E402

from bidcraft.config import settings  # noqa: E402
from bidcraft.db import session_scope  # noqa: E402
from bidcraft.final_delivery import (  # noqa: E402
    FinalDeliveryError,
    _orphan_deliverable_files,
    _publish_file,
    _safe_project_path,
)
from bidcraft.models import (  # noqa: E402
    AuditLog,
    FinalDelivery,
    Project,
)

sys.path.insert(0, str(Path(__file__).resolve().parent))




from test_final_delivery_authorization import build_ctx  # noqa: E402


@pytest.fixture()
def ctx(db):
    return build_ctx(db)



def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _prepare(ctx) -> tuple[str, str, Path, bytes]:
    """创建一条已发布最终交付（owner）并返回 (project, row_id, published_path, data)。"""

    from test_v0353_export_purpose_channels import _draft_digest, _seed_final_evidence

    p, owner = ctx["project"], ctx["owner"]
    digest = _draft_digest({"client": owner, "project": p})
    _seed_final_evidence(p, digest)
    resp = owner.post(f"/projects/{p}/export", json={"format": "docx", "purpose": "final"})
    assert resp.status_code == 200, resp.text
    with session_scope() as s:
        row = s.scalar(select(FinalDelivery).where(FinalDelivery.project_id == p))
        assert row is not None and row.status == "published"
        path = Path(row.published_path)
        row_id = row.id
    return p, row_id, path, path.read_bytes()


def _make_approved_row(p: str, row_id: str) -> None:
    """把已发布记录回退为「已批准但尚未发布记录」的中断态（模拟进程在发布后崩溃）。"""

    with session_scope() as s:
        row = s.get(FinalDelivery, row_id)
        row.status = "approved"
        row.active_key = None
        row.published_path = ""
        row.published_sha256 = ""
        row.published_at = None


def test_recover_approved_publishes_with_audit_and_is_idempotent(ctx):
    p, row_id, path, data = _prepare(ctx)
    digest = _sha(data)
    # 模拟：文件已落盘到 deliverables/，但发布记录事务未提交（状态停在 approved）
    path.unlink()
    _make_approved_row(p, row_id)
    owner = ctx["owner"]
    rec = owner.post(
        f"/projects/{p}/deliveries/{row_id}/recover", json={"reason": "进程中断后恢复发布"}
    )
    assert rec.status_code == 200, rec.text
    body = rec.json()
    assert body["recovered"] is True
    assert body["delivery"]["status"] == "published"
    assert body["delivery"]["sha256"] == digest
    published = Path(body["delivery"]["published_path"])
    assert published.is_file() and _sha(published.read_bytes()) == digest
    with session_scope() as s:
        row = s.get(FinalDelivery, row_id)
        assert row.status == "published" and row.active_key is None
        logs = list(
            s.scalars(
                select(AuditLog).where(
                    AuditLog.project_id == p, AuditLog.action == "export.final.recover"
                )
            )
        )
    assert logs
    detail = logs[-1].detail
    assert detail["from_status"] == "approved" and detail["to_status"] == "published"
    assert detail["sha256"] == digest and detail["reason"] == "进程中断后恢复发布"
    assert detail["actor"] == "fa-owner" and detail["user_id"]
    # 幂等：再次恢复不做任何发布变更（noop_consistent），不新增 published
    again = owner.post(f"/projects/{p}/deliveries/{row_id}/recover", json={"reason": "重复恢复验证"})
    assert again.status_code == 200, again.text
    assert again.json()["action"] == "noop_consistent"
    with session_scope() as s:
        pub = list(
            s.scalars(
                select(FinalDelivery).where(
                    FinalDelivery.project_id == p, FinalDelivery.status == "published"
                )
            )
        )
        assert len(pub) == 1
        recovers = list(
            s.scalars(
                select(AuditLog).where(
                    AuditLog.project_id == p,
                    AuditLog.action.in_(["export.final.recover", "delivery.recover"]),
                )
            )
        )
    assert len(recovers) == 2  # 两次恢复动作都留审计（第二次为 noop 一致性核对）


def test_recover_recovery_required_published_file_missing_rejected(ctx):
    p, row_id, path, _data = _prepare(ctx)
    path.unlink()
    owner = ctx["owner"]
    rec = owner.post(f"/projects/{p}/deliveries/reconcile")
    assert rec.status_code == 200 and rec.json()["issues"]
    with session_scope() as s:
        assert s.get(FinalDelivery, row_id).status == "recovery_required"
    # 正式文件被删除且候选也缺失（无法以同指纹候选校验恢复）→ 409，保持 recovery_required
    candidate = settings.project_dir(p) / "final_delivery" / row_id / "candidate.docx"
    candidate.unlink()
    out = owner.post(
        f"/projects/{p}/deliveries/{row_id}/recover", json={"reason": "尝试恢复已丢失文件"}
    )
    assert out.status_code == 409, out.text
    assert "缺失" in out.json()["detail"] or "不一致" in out.json()["detail"]
    with session_scope() as s:
        row = s.get(FinalDelivery, row_id)
        assert row.status == "recovery_required"


def test_recover_tampered_published_file_rejected(ctx):
    p, row_id, path, data = _prepare(ctx)
    path.write_bytes(data + b"x")
    owner = ctx["owner"]
    rec = owner.post(f"/projects/{p}/deliveries/{row_id}/recover", json={"reason": "文件被篡改"})
    assert rec.status_code == 409, rec.text
    with session_scope() as s:
        row = s.get(FinalDelivery, row_id)
        assert row.status == "recovery_required"
    dl = owner.post(f"/projects/{p}/deliveries/{row_id}/download")
    assert dl.status_code == 409


def test_recover_rejects_candidate_sha_changed(ctx):
    p, row_id, path, data = _prepare(ctx)
    path.unlink()
    _make_approved_row(p, row_id)
    candidate = settings.project_dir(p) / "final_delivery" / row_id / "candidate.docx"
    assert candidate.is_file()
    candidate.write_bytes(data + b"tampered")
    out = ctx["owner"].post(
        f"/projects/{p}/deliveries/{row_id}/recover", json={"reason": "候选文件被改动后恢复"}
    )
    assert out.status_code == 409, out.text
    assert "候选文件" in out.json()["detail"]
    with session_scope() as s:
        row = s.get(FinalDelivery, row_id)
        assert row.status == "recovery_required"
        assert row.status != "published"


def test_recover_generating_candidate_validating_never_publish(ctx):
    p, row_id, path, _data = _prepare(ctx)
    path.unlink()
    owner = ctx["owner"]
    deliverables = settings.project_dir(p) / "deliverables"
    before = sorted(f.name for f in deliverables.iterdir()) if deliverables.is_dir() else []
    for status in ("generating", "candidate", "validating"):
        with session_scope() as s:
            row = s.get(FinalDelivery, row_id)
            row.status = status
            row.active_key = None
            row.published_path = ""
            row.published_sha256 = ""
        out = owner.post(
            f"/projects/{p}/deliveries/{row_id}/recover", json={"reason": f"{status} 状态恢复尝试"}
        )
        assert out.status_code == 409, f"{status}: {out.text}"
        with session_scope() as s:
            row = s.get(FinalDelivery, row_id)
            assert row.status == "recovery_required"
            assert row.published_path == ""
    dl = owner.post(f"/projects/{p}/deliveries/{row_id}/download")
    assert dl.status_code == 409
    # 检查没有新的正式交付件被生成
    after = sorted(f.name for f in deliverables.iterdir()) if deliverables.is_dir() else []
    assert after == before


def test_recover_requires_owner_reason_and_is_audited(ctx):
    p, row_id, path, _data = _prepare(ctx)
    path.unlink()
    _make_approved_row(p, row_id)
    editor = ctx["editor"]
    denied = editor.post(f"/projects/{p}/deliveries/{row_id}/recover", json={"reason": "尝试恢复交付"})
    assert denied.status_code == 403
    short = ctx["owner"].post(f"/projects/{p}/deliveries/{row_id}/recover", json={"reason": "急"})
    assert short.status_code == 400
    not_found = ctx["owner"].post(
        f"/projects/{p}/deliveries/nonexistent/recover", json={"reason": "不存在的记录"}
    )
    assert not_found.status_code == 404
    ok = ctx["owner"].post(
        f"/projects/{p}/deliveries/{row_id}/recover", json={"reason": "恢复故障注入的交付记录"}
    )
    assert ok.status_code == 200, ok.text


def test_recover_concurrent_runs_produce_single_published_and_single_file(ctx, monkeypatch):
    p, row_id, path, data = _prepare(ctx)
    digest = _sha(data)
    path.unlink()
    _make_approved_row(p, row_id)
    import bidcraft.final_delivery as fd

    original = fd._publish_file
    gate = threading.Event()
    entered = threading.Event()

    def slow_publish(*args, **kwargs):
        entered.set()
        gate.wait(timeout=15)
        return original(*args, **kwargs)

    monkeypatch.setattr(fd, "_publish_file", slow_publish)
    results: list[int] = []

    def worker(username: str):
        from fastapi.testclient import TestClient

        from bidcraft.api import create_app

        client = TestClient(create_app())
        client.post("/auth/login", json={"username": username, "password": "fd-auth-pass-1"})
        r = client.post(f"/projects/{p}/deliveries/{row_id}/recover", json={"reason": "并发恢复测试"})
        results.append(r.status_code)

    t1 = threading.Thread(target=worker, args=("fa-owner",))
    t1.start()
    assert entered.wait(timeout=15), "第一个恢复未进入发布阶段"
    t2 = threading.Thread(target=worker, args=("fa-owner",))
    t2.start()
    t2.join(timeout=10)
    gate.set()
    t1.join(timeout=30)
    assert results.count(200) == 1, results
    assert all(code in {200, 409} for code in results), results
    with session_scope() as s:
        pub = list(
            s.scalars(
                select(FinalDelivery).where(
                    FinalDelivery.project_id == p, FinalDelivery.status == "published"
                )
            )
        )
        assert len(pub) == 1 and pub[0].published_sha256 == digest


def test_project_deleted_concurrently_blocks_publish(ctx, monkeypatch):
    """项目在 approved 后被删除：发布前核对发现项目不存在 → 不留下无记录正式交付件。"""

    from test_v0353_export_purpose_channels import _draft_digest, _seed_final_evidence

    import bidcraft.final_delivery as fd

    p, owner = ctx["project"], ctx["owner"]
    digest = _draft_digest({"client": owner, "project": p})
    _seed_final_evidence(p, digest)
    real_publish = fd._publish_file
    triggered = {"done": False}

    def delete_then_publish(project_id, fmt, sha256, filename, candidate_path):
        # 模拟 approved 后、发布前项目被并发删除（这里把 Project 行删掉前先移除 facts 引用）
        if not triggered["done"]:
            triggered["done"] = True
            with session_scope() as s:
                from bidcraft.models import Fact

                for fact in s.scalars(select(Fact).where(Fact.project_id == p)):
                    s.delete(fact)
                s.flush()
                for delivery in s.scalars(
                    select(FinalDelivery).where(FinalDelivery.project_id == p)
                ):
                    s.delete(delivery)
                s.flush()
                s.delete(s.get(Project, p))
        return real_publish(project_id, fmt, sha256, filename, candidate_path)

    monkeypatch.setattr(fd, "_publish_file", delete_then_publish)
    resp = owner.post(f"/projects/{p}/export", json={"format": "docx", "purpose": "final"})
    assert resp.status_code in {404, 409, 500}, resp.text
    # 项目记录被删除（级联删除 final_deliveries）→ 无任何「published 但无记录」的文件被登记
    with session_scope() as s:
        assert list(s.scalars(select(FinalDelivery).where(FinalDelivery.project_id == p))) == []


def test_path_safety_traversal_and_symlink_rejected(tmp_path):
    from bidcraft.evaluation.delivery_quality import sha256_file

    project_id = "path-safety-project"
    root = settings.project_dir(project_id)
    root.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside-secret.docx"
    outside.write_bytes(b"secret-outside")
    # 数据库路径逃逸：../ 与绝对路径（项目目录外）均返回 None
    assert _safe_project_path(project_id, "../outside-secret.docx") is None
    assert _safe_project_path(project_id, str(outside)) is None
    # 项目目录内相对/绝对路径允许
    inside = root / "deliverables" / "ok.docx"
    inside.parent.mkdir(parents=True, exist_ok=True)
    inside.write_bytes(b"ok")
    assert _safe_project_path(project_id, str(inside)) == inside.resolve()
    assert _safe_project_path(project_id, "deliverables/ok.docx") == inside.resolve()
    # 符号链接目录指向项目外 → 拒绝
    # 注：个别环境（受限 FS / Windows 权限）无法创建 symlink；此时只跳过符号链接断言，
    # 路径穿越断言仍会执行（不整条 skip 整个路径安全测试）。
    link_dir = root / "deliverables" / "link"
    if link_dir.is_symlink() or link_dir.exists():
        link_dir.unlink()
    symlink_ok = True
    try:
        link_dir.symlink_to(outside.parent, target_is_directory=True)
    except OSError:  # pragma: no cover
        symlink_ok = False
    if not symlink_ok:
        pytest.skip("当前环境不支持创建符号链接（路径穿越断言已通过）")
    assert _safe_project_path(project_id, str(link_dir / "outside-secret.docx")) is None
    # deliverables/ 本身是符号链接 → _publish_file 拒绝
    bad_project = "path-safety-link-project"
    bad_root = settings.project_dir(bad_project)
    bad_root.mkdir(parents=True, exist_ok=True)
    bad_deliverables = bad_root / "deliverables"
    if bad_deliverables.is_symlink() or bad_deliverables.exists():
        if bad_deliverables.is_symlink() or bad_deliverables.is_file():
            bad_deliverables.unlink()
        else:
            import shutil

            shutil.rmtree(bad_deliverables, ignore_errors=True)
    bad_deliverables.symlink_to(outside.parent, target_is_directory=True)
    src = bad_root / "candidate.docx"
    src.write_bytes(b"x")
    with pytest.raises(FinalDeliveryError):
        _publish_file(bad_project, "docx", sha256_file(src), "x.docx", src)


def test_orphan_detection_is_per_project_not_global_basename(ctx, tmp_path):
    p = ctx["project"]
    other = "other-orphan-project"
    d_p = settings.project_dir(p) / "deliverables"
    d_p.mkdir(parents=True, exist_ok=True)
    d_o = settings.project_dir(other) / "deliverables"
    d_o.mkdir(parents=True, exist_ok=True)
    # 两个项目存在同名文件：other 的同名文件不得被当作 p 的引用
    (d_p / "same-name.docx").write_bytes(b"orphan-in-p")
    (d_o / "same-name.docx").write_bytes(b"orphan-in-other")
    with session_scope() as s:
        orphans = _orphan_deliverable_files(s, p)
    assert any("same-name.docx" in item for item in orphans), orphans
    assert all(item.startswith(p) for item in orphans)
    with session_scope() as s:
        all_orphans = _orphan_deliverable_files(s, None)
    assert any(item.startswith(other) for item in all_orphans)


def test_reconciled_published_file_via_download_blocked_after_tamper(ctx):
    p, row_id, path, _data = _prepare(ctx)
    path.write_bytes(b"changed")
    owner = ctx["owner"]
    dl = owner.post(f"/projects/{p}/deliveries/{row_id}/download")
    assert dl.status_code == 409
    rec = owner.post(f"/projects/{p}/deliveries/reconcile")
    assert rec.status_code == 200
    reasons = [item["reason"] for item in rec.json()["issues"]]
    assert "published_file_changed" in reasons
    listed = owner.get(f"/projects/{p}/deliveries/{row_id}").json()
    assert listed["status"] == "recovery_required"
