"""API routes: 企业经营数据分析（v0.35.0 P1-05）。

挂载在既有 ``/enterprise`` 与 ``/projects`` 命名空间下，不新增根命名空间：

* ``GET    /enterprise/{enterprise_id}/metrics`` —— 企业投标结果与效率指标；
* ``GET    /enterprise/metrics?enterprise_id=...`` —— 同上的查询参数形式；
* ``GET    /projects/{ref}/outcome``   —— 读取项目投标结果（未登记返回 null）；
* ``PUT    /projects/{ref}/outcome``   —— 登记/更新项目投标结果（写权限 + 审计）；
* ``DELETE /projects/{ref}/outcome``   —— 删除误录结果（写权限 + 审计）。

权限：企业指标为企业成员只读（非成员 404，不泄露企业是否存在，复用
:func:`bidcraft.enterprise.assets.get_enterprise`）；结果写操作要求项目写权限
（owner/editor/系统超管），项目对调用者不可见一律 404。所有指标只在 Service
层 :mod:`bidcraft.enterprise.metrics` 用真实业务行计算，未录结果不推断。
"""

from __future__ import annotations

import sys

from fastapi import APIRouter, HTTPException

_core = sys.modules['bidcraft.api.app']  # noqa: F841 运行期查找，保持 monkeypatch 生效

from ...enterprise import assets  # noqa: E402
from ...enterprise import metrics as enterprise_metrics_service  # noqa: E402
from ..schemas import BidOutcomeUpdate  # noqa: E402
from ..shared import (  # noqa: E402
    Any,
    _project,
    _require_write,
    audit,
    billing_user,
    current_user,
    session_scope,
)

router = APIRouter()


def _bad_request(exc: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc) or "请求不合法")


def _metrics_payload(db, enterprise) -> dict[str, Any]:
    payload = enterprise_metrics_service.enterprise_metrics(db, enterprise)
    payload["enterprise_name"] = enterprise.name
    return payload


@router.get("/enterprise/metrics")
def enterprise_metrics_by_query(enterprise_id: str) -> dict[str, Any]:
    """企业指标（查询参数形式）：与 ``/enterprise/{id}/metrics`` 同口径。"""

    with session_scope() as db:
        user = billing_user(db)
        enterprise = assets.get_enterprise(db, user, enterprise_id)
        return _metrics_payload(db, enterprise)


@router.get("/enterprise/{enterprise_id}/metrics")
def enterprise_metrics(enterprise_id: str) -> dict[str, Any]:
    """企业经营数据分析：结果统计、分布拆分与效率指标（成员只读）。"""

    with session_scope() as db:
        user = billing_user(db)
        enterprise = assets.get_enterprise(db, user, enterprise_id)
        return _metrics_payload(db, enterprise)


@router.get("/projects/{ref}/outcome")
def project_outcome_get(ref: str) -> dict[str, Any]:
    """读取项目投标结果；未登记时 ``outcome`` 为 null（不推断）。"""

    with session_scope() as db:
        project, _role = _project(db, ref)
        row = enterprise_metrics_service.get_outcome(db, project)
        return {
            "project_id": project.id,
            "outcome": (
                enterprise_metrics_service.outcome_payload(row) if row is not None else None
            ),
        }


@router.put("/projects/{ref}/outcome")
def project_outcome_put(ref: str, payload: BidOutcomeUpdate) -> dict[str, Any]:
    """登记或修改项目投标结果（写权限；服务端盖章记录人/时间并写审计）。"""

    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        try:
            row, created = enterprise_metrics_service.record_outcome(
                db,
                project,
                current_user() or {},
                result=payload.result,
                reason_code=payload.reason_code,
                reason_text=payload.reason_text,
                contract_amount=payload.contract_amount,
                note=payload.note,
            )
        except ValueError as exc:
            raise _bad_request(exc) from exc
        audit(
            db,
            project.id,
            "project.outcome_set",
            {
                "outcome_id": row.id,
                "result": row.result,
                "reason_code": row.reason_code,
                "created": created,
            },
        )
        return {
            "project_id": project.id,
            "created": created,
            "outcome": enterprise_metrics_service.outcome_payload(row),
        }


@router.delete("/projects/{ref}/outcome")
def project_outcome_delete(ref: str) -> dict[str, Any]:
    """删除误录的投标结果（写权限 + 审计）。"""

    with session_scope() as db:
        project, role = _project(db, ref)
        _require_write(role)
        row = enterprise_metrics_service.get_outcome(db, project)
        if row is None:
            raise HTTPException(status_code=404, detail="投标结果未登记")
        removed_id, removed_result = row.id, row.result
        enterprise_metrics_service.delete_outcome(db, project)
        audit(
            db,
            project.id,
            "project.outcome_delete",
            {"outcome_id": removed_id, "result": removed_result},
        )
        return {"project_id": project.id, "deleted": True, "id": removed_id}
