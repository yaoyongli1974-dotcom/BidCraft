"""API routes: 智能模板中心（v0.35.0 P1-02）。

挂载在既有 ``/projects`` 与 ``/enterprise`` 命名空间下，不新增根命名空间
（test_batch8_contract 锁定根命名空间必须进 Vite/desktop 代理面）：

* ``/projects/templates/center/...`` —— 个人 + 可见模板、版本/对比/实例化；
* ``/enterprise/{id}/templates``    —— 企业模板上传与列表（严格成员隔离）；
* ``/projects/{ref}/template-matches`` —— 项目级智能匹配（只读）。

沿用 ``/projects`` 与 ``/enterprise`` 前缀，不新增根命名空间。

权限全部在 :mod:`bidcraft.enterprise.templates` 判定：个人模板仅创建人，
企业模板成员可见 / owner 管理，平台模板仅超管可写；不可见一律 404。
"""

from __future__ import annotations

import sys

from fastapi import APIRouter, HTTPException, Query

_core = sys.modules['bidcraft.api.app']  # noqa: F841 运行期查找，保持 monkeypatch 生效

from ...enterprise import templates as template_center  # noqa: E402
from ..schemas import (  # noqa: E402
    TemplateCreate,
    TemplateInstantiate,
    TemplateUpdate,
    TemplateVersionCreate,
)
from ..shared import (  # noqa: E402
    Any,
    _iso,
    _project,
    _project_payload,
    _project_stats,
    billing_user,
    clock,
    session_scope,
    settings,
)

router = APIRouter()


def _bad_request(exc: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc) or "请求不合法")


def _forbidden(exc: Exception) -> HTTPException:
    return HTTPException(status_code=403, detail=str(exc) or "无权执行此操作")


# ---------------------------------------------------------------- 企业模板


@router.post("/enterprise/{enterprise_id}/templates", status_code=201)
async def enterprise_template_upload(
    enterprise_id: str,
    payload: TemplateCreate,
) -> dict[str, Any]:
    """上传企业模板（企业 owner 专属；文件校验失败 400，非成员 404）。"""

    data = template_center.decode_template_content(payload.file_b64 or payload.content_b64 or "")
    with session_scope() as db:
        user = billing_user(db)
        try:
            row = template_center.create_template(
                db,
                user,
                name=payload.name,
                filename=payload.filename,
                content=data,
                scope="enterprise",
                enterprise_id=enterprise_id,
                meta=payload.meta or {},
                note=payload.note,
            )
        except template_center.TemplateError as exc:
            raise _bad_request(exc) from exc
        except PermissionError as exc:
            raise _forbidden(exc) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise _bad_request(exc) from exc
        return template_center.template_payload(db, row, user, include_versions=True)


@router.get("/enterprise/{enterprise_id}/templates")
def enterprise_template_list(
    enterprise_id: str,
    keyword: str = "",
    industry: str = "",
    category: str = "",
    limit: int = 200,
) -> dict[str, Any]:
    with session_scope() as db:
        user = billing_user(db)
        rows = template_center.list_templates(
            db,
            user,
            enterprise_id=enterprise_id,
            keyword=keyword,
            industry=industry,
            category=category,
            limit=limit,
        )
        return {
            "items": [
                template_center.template_payload(db, row, user) for row in rows
            ]
        }


# ---------------------------------------------------------------- 个人/可见模板


@router.get("/projects/templates/personal")
def personal_template_list(
    keyword: str = "",
    industry: str = "",
    category: str = "",
    limit: int = 200,
) -> dict[str, Any]:
    """我的个人模板（仅创建人可见）。"""

    with session_scope() as db:
        user = billing_user(db)
        rows = template_center.list_templates(
            db,
            user,
            scope="personal",
            keyword=keyword,
            industry=industry,
            category=category,
            limit=limit,
        )
        return {
            "items": [
                template_center.template_payload(db, row, user) for row in rows
            ]
        }


@router.get("/projects/templates/center")
def all_template_list(
    scope: str = "",
    keyword: str = "",
    industry: str = "",
    category: str = "",
    limit: int = 200,
) -> dict[str, Any]:
    """当前用户可见的全部模板（个人 + 参与企业 + 已启用平台模板）。"""

    with session_scope() as db:
        user = billing_user(db)
        rows = template_center.list_templates(
            db,
            user,
            scope=scope or None,
            keyword=keyword,
            industry=industry,
            category=category,
            limit=limit,
        )
        return {
            "items": [
                template_center.template_payload(db, row, user) for row in rows
            ]
        }


@router.post("/projects/templates/center", status_code=201)
async def template_upload(payload: TemplateCreate) -> dict[str, Any]:
    """上传个人（或超管建平台）模板；企业模板请走 /enterprise/{id}/templates。"""

    if payload.scope == "enterprise" or payload.enterprise_id:
        raise _bad_request(
            "企业模板请通过 /enterprise/{enterprise_id}/templates 上传"
        )
    data = template_center.decode_template_content(payload.file_b64 or payload.content_b64 or "")
    with session_scope() as db:
        user = billing_user(db)
        try:
            row = template_center.create_template(
                db,
                user,
                name=payload.name,
                filename=payload.filename,
                content=data,
                scope=payload.scope or "personal",
                enterprise_id=None,
                meta=payload.meta or {},
                note=payload.note,
            )
        except template_center.TemplateError as exc:
            raise _bad_request(exc) from exc
        except PermissionError as exc:
            raise _forbidden(exc) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise _bad_request(exc) from exc
        return template_center.template_payload(db, row, user, include_versions=True)


@router.get("/projects/templates/center/{template_id}")
def template_detail(template_id: str) -> dict[str, Any]:
    with session_scope() as db:
        user = billing_user(db)
        try:
            row = template_center.get_visible_template(db, user, template_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return template_center.template_payload(db, row, user, include_versions=True)


@router.patch("/projects/templates/center/{template_id}")
def template_update(template_id: str, payload: TemplateUpdate) -> dict[str, Any]:
    """元数据 / 启用停用 / 审核发布状态流转（管理权限见 Service 层）。"""

    with session_scope() as db:
        user = billing_user(db)
        try:
            row = template_center.update_template(
                db,
                user,
                template_id,
                name=payload.name,
                meta=payload.meta,
                enabled=payload.enabled,
                review_status=payload.review_status,
                note=payload.note,
            )
        except template_center.TemplateError as exc:
            raise _bad_request(exc) from exc
        except PermissionError as exc:
            raise _forbidden(exc) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise _bad_request(exc) from exc
        return template_center.template_payload(db, row, user, include_versions=True)


@router.delete("/projects/templates/center/{template_id}")
def template_delete(template_id: str) -> dict[str, Any]:
    """删除模板：物理文件延后删除，版本级联删除；审核与 use_count 留审计。"""

    with session_scope() as db:
        user = billing_user(db)
        try:
            row = template_center.delete_template(db, user, template_id)
        except template_center.TemplateError as exc:
            raise _bad_request(exc) from exc
        except PermissionError as exc:
            raise _forbidden(exc) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {
            "deleted": True,
            "id": row.id,
            "name": row.name,
            "use_count": int(row.use_count or 0),
        }


@router.post("/projects/templates/center/{template_id}/versions", status_code=201)
async def template_version_upload(
    template_id: str,
    payload: TemplateVersionCreate,
) -> dict[str, Any]:
    """上传新版本：追加版本行并更新模板当前文件；不自动改动已有项目。"""

    data = template_center.decode_template_content(payload.file_b64 or payload.content_b64 or "")
    with session_scope() as db:
        user = billing_user(db)
        try:
            version = template_center.add_version(
                db,
                user,
                template_id,
                filename=payload.filename,
                content=data,
                note=payload.note,
            )
        except template_center.TemplateError as exc:
            raise _bad_request(exc) from exc
        except PermissionError as exc:
            raise _forbidden(exc) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise _bad_request(exc) from exc
        row = template_center.get_visible_template(db, user, template_id)
        return {
            **template_center.template_payload(db, row, user),
            "version_record": template_center.version_payload(version),
        }


@router.get("/projects/templates/center/{template_id}/versions")
def template_version_list(template_id: str) -> dict[str, Any]:
    with session_scope() as db:
        user = billing_user(db)
        try:
            versions = template_center.list_versions(db, user, template_id)
            row = template_center.get_visible_template(db, user, template_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {
            "template_id": row.id,
            "name": row.name,
            "items": [template_center.version_payload(version) for version in versions],
        }


@router.get("/projects/templates/center/{template_id}/compare")
def template_version_compare(
    template_id: str,
    from_: str | None = Query(default=None, alias="from"),
    to: str | None = Query(default=None, alias="to"),
) -> dict[str, Any]:
    with session_scope() as db:
        user = billing_user(db)
        try:
            return template_center.compare_versions(
                db, user, template_id, from_version=from_, to_version=to
            )
        except template_center.TemplateError as exc:
            raise _bad_request(exc) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/projects/templates/center/{template_id}/instantiate", status_code=201)
def template_instantiate(
    template_id: str, payload: TemplateInstantiate
) -> dict[str, Any]:
    """从模板创建新项目：快照模板版本引用进新项目 meta，可追溯；use_count +1。"""

    with session_scope() as db:
        user = billing_user(db)
        try:
            new_project = template_center.instantiate_template(
                db,
                user,
                template_id,
                name=payload.name,
                include_boq=payload.include_boq,
                include_images=payload.include_images,
            )
        except template_center.TemplateError as exc:
            raise _bad_request(exc) from exc
        except PermissionError as exc:
            raise _forbidden(exc) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            new_id = getattr(exc, "duplicate_project_id", "")
            if new_id:
                import shutil

                shutil.rmtree(settings.home / "projects" / new_id, ignore_errors=True)
            raise
        payload_out = _project_payload(
            new_project, _project_stats(db, new_project.id), "owner"
        )
        payload_out["template_source"] = (new_project.meta or {}).get(
            "template_source", {}
        )
        return payload_out


# ---------------------------------------------------------------- 项目级匹配


@router.get("/projects/{ref}/template-matches")
def project_template_matches(ref: str, limit: int = 20) -> dict[str, Any]:
    """按项目画像（行业/类别/评分方法/招标类型/地区/要求）推荐模板，含理由。"""

    with session_scope() as db:
        project, _role = _project(db, ref)
        user = billing_user(db)
        try:
            result = template_center.project_template_matches(db, user, project, limit=limit)
        except template_center.TemplateError as exc:
            raise _bad_request(exc) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {
            "project_id": project.id,
            "generated_at": _iso(clock.utc_now()),
            **result,
        }
