"""API routes: /projects/{ref}/milestones 与 /projects/{ref}/tasks（P1-04）。

投标里程碑流程与任务协作。业务实现位于 :mod:`bidcraft.collaboration.workflow`；
本模块只做鉴权、参数与 HTTP 语义映射：

* 权限：读 = 项目成员（viewer 可读）；写 = owner/editor/admin；
  非成员一律 404（不泄露项目存在性）。
* 并发：任务/里程碑更新携带 ``updated_at`` 乐观锁，过期返回 409。
* 审计：milestone.* / task.* 全部留痕。
* 附件：上传/下载/删除均校验 safe filename 与项目目录约束；
  删除任务/附件在事务提交后清理物理文件。
"""

from __future__ import annotations

import sys

from fastapi import APIRouter, File, HTTPException, UploadFile

_core = sys.modules['bidcraft.api.app']  # noqa: F841 运行期查找，保持 monkeypatch 生效

from ...collaboration import workflow as wf  # noqa: E402
from ...models import BidTask  # noqa: E402
from ..schemas import (  # noqa: E402
    BidMilestoneAdvance,
    BidMilestoneCreate,
    BidMilestoneRollback,
    BidMilestoneUpdate,
    BidTaskCreate,
    BidTaskRectify,
    BidTaskUpdate,
)
from ..shared import (  # noqa: E402,F401
    FileResponse,
    _project,
    _require_write,
    audit,
    current_user,
    session_scope,
)

router = APIRouter()


def _actor() -> dict:
    return current_user() or {}


def _conflict(message: str) -> HTTPException:
    return HTTPException(status_code=409, detail=message)


def _map_errors(exc: Exception) -> HTTPException:
    if isinstance(exc, wf.ConcurrencyError):
        return _conflict(str(exc))
    if isinstance(exc, wf.MilestoneBlocked):
        return HTTPException(
            status_code=409,
            detail={"message": str(exc), "conditions": exc.conditions},
        )
    if isinstance(exc, wf.WorkflowError):
        return HTTPException(status_code=exc.status, detail=str(exc))
    if isinstance(exc, LookupError):
        raise exc  # app 全局 handler 映射为 404
    return exc  # type: ignore[return-value]


def _cleanup_files(project_id: str, task_id: str, stored_names: list[str]) -> None:
    for stored_name in stored_names:
        try:
            path = wf.resolve_attachment_path(project_id, task_id, stored_name)
            path.unlink(missing_ok=True)
        except LookupError:
            continue
        except OSError:  # pragma: no cover - 磁盘故障不阻断响应
            pass


# --------------------------------------------------------------------------- #
# 里程碑
# --------------------------------------------------------------------------- #
@router.get("/projects/{ref}/milestones")
def milestones(ref: str) -> dict:
    """项目里程碑列表（读 = 项目成员；未初始化时返回空列表不自动播种）。"""
    with session_scope() as db:
        project, _role = _project(db, ref)
        rows = wf.list_milestones(db, project.id)
        return {
            "project_id": project.id,
            "milestones": [wf.milestone_payload(db, row) for row in rows],
        }


@router.post("/projects/{ref}/milestones/seed", status_code=201)
def seed_milestones(ref: str) -> dict:
    """按默认阶段初始化里程碑（幂等；已有里程碑时直接返回现状）。"""
    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        rows = wf.seed_default_milestones(db, project.id, actor=_actor())
        audit(db, project.id, "milestone.seed.http", {"count": len(rows)})
        return {
            "project_id": project.id,
            "milestones": [wf.milestone_payload(db, row) for row in rows],
        }


@router.post("/projects/{ref}/milestones", status_code=201)
def create_milestone(ref: str, payload: BidMilestoneCreate) -> dict:
    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        try:
            row = wf.create_milestone(
                db,
                project.id,
                key=payload.key,
                name=payload.name,
                position=payload.position,
                owner_id=payload.owner_id,
                due_at=payload.due_at,
                requirements=payload.requirements,
                note=payload.note,
                actor=_actor(),
            )
        except wf.WorkflowError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        return wf.milestone_payload(db, row)


@router.put("/projects/{ref}/milestones/{milestone_id}")
def edit_milestone(ref: str, milestone_id: str, payload: BidMilestoneUpdate) -> dict:
    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        updates = payload.model_dump(exclude_unset=True)
        expected = updates.pop("updated_at", None)
        try:
            row = wf.update_milestone(
                db,
                project.id,
                milestone_id,
                updates=updates,
                updated_at=expected,
                actor=_actor(),
            )
        except wf.ConcurrencyError as exc:
            raise _conflict(str(exc)) from exc
        except wf.WorkflowError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return wf.milestone_payload(db, row)


@router.post("/projects/{ref}/milestones/{milestone_id}/advance")
def advance_milestone(ref: str, milestone_id: str, payload: BidMilestoneAdvance) -> dict:
    """推进里程碑：前置条件不满足返回 409 + 逐项条件快照。"""
    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        try:
            row = wf.advance_milestone(
                db,
                project.id,
                milestone_id,
                note=payload.note,
                updated_at=payload.updated_at,
                actor=_actor(),
            )
        except wf.ConcurrencyError as exc:
            raise _conflict(str(exc)) from exc
        except wf.MilestoneBlocked as exc:
            raise _map_errors(exc) from exc
        except wf.WorkflowError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return wf.milestone_payload(db, row)


@router.post("/projects/{ref}/milestones/{milestone_id}/rollback")
def rollback_milestone(ref: str, milestone_id: str, payload: BidMilestoneRollback) -> dict:
    """回滚里程碑：必须填写原因（≥4 字），审计留痕。"""
    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        try:
            row = wf.rollback_milestone(
                db,
                project.id,
                milestone_id,
                reason=payload.reason,
                to_status=payload.to_status,
                updated_at=payload.updated_at,
                actor=_actor(),
            )
        except wf.ConcurrencyError as exc:
            raise _conflict(str(exc)) from exc
        except wf.WorkflowError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return wf.milestone_payload(db, row)


@router.delete("/projects/{ref}/milestones/{milestone_id}")
def remove_milestone(ref: str, milestone_id: str) -> dict:
    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        try:
            wf.delete_milestone(db, project.id, milestone_id, actor=_actor())
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"deleted": True}


# --------------------------------------------------------------------------- #
# 任务
# --------------------------------------------------------------------------- #
@router.get("/projects/{ref}/tasks")
def tasks(
    ref: str,
    milestone_id: str | None = None,
    status: str | None = None,
    assignee_id: str | None = None,
    overdue_only: bool = False,
) -> dict:
    with session_scope() as db:
        project, _role = _project(db, ref)
        rows = wf.list_tasks(
            db,
            project.id,
            milestone_id=milestone_id,
            status=status,
            assignee_id=assignee_id,
            overdue_only=overdue_only,
        )
        return {
            "project_id": project.id,
            "tasks": [wf.task_payload(row) for row in rows],
        }


@router.post("/projects/{ref}/tasks", status_code=201)
def create_task(ref: str, payload: BidTaskCreate) -> dict:
    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        try:
            row = wf.create_task(
                db,
                project.id,
                title=payload.title,
                description=payload.description,
                milestone_id=payload.milestone_id,
                assignee_id=payload.assignee_id,
                collaborators=payload.collaborators,
                due_at=payload.due_at,
                priority=payload.priority,
                created_by=str(_actor().get("username") or "system"),
            )
        except wf.WorkflowError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return wf.task_payload(row)


@router.put("/projects/{ref}/tasks/{task_id}")
def edit_task(ref: str, task_id: str, payload: BidTaskUpdate) -> dict:
    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        updates = payload.model_dump(exclude_unset=True)
        expected = updates.pop("updated_at", None)
        try:
            row = wf.update_task(
                db,
                project.id,
                task_id,
                updates=updates,
                updated_at=expected,
                actor=_actor(),
            )
        except wf.ConcurrencyError as exc:
            raise _conflict(str(exc)) from exc
        except wf.WorkflowError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return wf.task_payload(row)


@router.post("/projects/{ref}/tasks/{task_id}/rectify")
def rectify_task(ref: str, task_id: str, payload: BidTaskRectify) -> dict:
    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        try:
            row = wf.add_rectification(
                db,
                project.id,
                task_id,
                note=payload.note,
                actor=_actor(),
                updated_at=payload.updated_at,
            )
        except wf.ConcurrencyError as exc:
            raise _conflict(str(exc)) from exc
        except wf.WorkflowError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return wf.task_payload(row)


@router.delete("/projects/{ref}/tasks/{task_id}")
def remove_task(ref: str, task_id: str) -> dict:
    stored_names: list[str] = []
    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        try:
            row = wf._task_by_id(db, project.id, task_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        stored_names = [
            str(item.get("stored_name") or "") for item in (row.attachments or [])
        ]
        try:
            wf.delete_task(db, project.id, task_id, actor=_actor())
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
    # 事务提交成功后清理物理附件文件。
    _cleanup_files(project.id, task_id, stored_names)
    return {"deleted": True}


@router.post("/projects/{ref}/tasks/{task_id}/attachments", status_code=201)
async def upload_task_attachment(
    ref: str, task_id: str, file: UploadFile = File(...)
) -> dict:
    data = await file.read()
    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        try:
            meta = wf.upload_attachment(
                db,
                project.id,
                task_id,
                filename=file.filename or "",
                data=data,
                actor=_actor(),
            )
        except wf.WorkflowError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        fresh = db.get(BidTask, task_id)
        return {"attachment": meta, "task": wf.task_payload(fresh) if fresh else None}


@router.get("/projects/{ref}/tasks/{task_id}/attachments/{stored_name}")
def download_task_attachment(ref: str, task_id: str, stored_name: str):
    with session_scope() as db:
        project, _role = _project(db, ref)
        try:
            row = wf._task_by_id(db, project.id, task_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        meta = next(
            (
                item
                for item in (row.attachments or [])
                if str(item.get("stored_name") or "") == stored_name
            ),
            None,
        )
        if meta is None:
            raise HTTPException(status_code=404, detail="附件不存在")
        try:
            path = wf.resolve_attachment_path(project.id, task_id, stored_name)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if not path.is_file():
            raise HTTPException(status_code=404, detail="附件文件不存在")
        download_name = str(meta.get("filename") or stored_name)
        media_type = str(meta.get("mime") or "application/octet-stream")
        return FileResponse(
            path,
            filename=download_name,
            media_type=media_type if "/" in media_type else "application/octet-stream",
        )


@router.delete("/projects/{ref}/tasks/{task_id}/attachments/{stored_name}")
def remove_task_attachment(ref: str, task_id: str, stored_name: str) -> dict:
    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        try:
            removed = wf.delete_attachment(
                db, project.id, task_id, stored_name, actor=_actor()
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except wf.WorkflowError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    # 事务提交成功后清理物理文件。
    _cleanup_files(project.id, task_id, [stored_name])
    return {"deleted": True, "attachment": removed}
