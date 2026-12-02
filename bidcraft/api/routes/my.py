"""API routes: /my (从 app.py 迁移，URL 与响应格式不变)。"""

import sys

from fastapi import APIRouter

_core = sys.modules['bidcraft.api.app']  # 运行期查找，保持 monkeypatch 生效

from ..shared import (  # noqa: F401
    Any,
    File,
    FileResponse,
    Form,
    HTTPException,
    Job,
    Path,
    PersonnelCreate,
    PersonnelUpdate,
    QualificationCreate,
    QualificationUpdate,
    UploadFile,
    _active_kb_reindex,
    audit,
    billing_user,
    certificate_ocr,
    date,
    jobqueue,
    jobs,
    mimetypes,
    personnel,
    qualifications,
    session_scope,
    threading,
    user_docs,
)

router = APIRouter()


def _duplicate_error(exc: Exception) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "message": str(exc),
            "duplicate_id": getattr(exc, "existing_id", ""),
            "reason": getattr(exc, "reason", ""),
        },
    )


@router.get("/my/docs")
def my_docs() -> list[dict[str, Any]]:
    with session_scope() as db:
        user = billing_user(db)
        return [user_docs.doc_payload(row) for row in user_docs.list_docs(db, user.id)]


@router.post("/my/docs", status_code=202)
async def upload_my_doc(file: UploadFile = File(...)) -> dict[str, Any]:
    raw_name = (file.filename or "").strip()
    content = await file.read(user_docs.MAX_USER_DOC_BYTES + 1)
    dispatch: str | None = None
    with session_scope() as db:
        user = billing_user(db)
        try:
            doc = user_docs.save_upload(db, user, raw_name, content)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        kb_id = doc.kb_id
        error = jobqueue.check_backpressure(db, user.id or "")
        if error:
            raise HTTPException(status_code=429, detail=error)
        job = _active_kb_reindex(db, kb_id)
        if job is None:
            job = Job(
                project_id=None,
                kind="kb_reindex",
                status="queued",
                message="知识库重建索引排队中…",
                payload={
                    "owner_id": user.id,
                    "kb_id": kb_id,
                    "name": "个人知识库",
                },
            )
            db.add(job)
            db.flush()
            jobs.publish_event(job.id, "queued", jobs.job_payload(job), db=db)
            dispatch = job.id
        job_id = job.id
        payload = user_docs.doc_payload(doc)
        audit(
            db,
            None,
            "user_doc.upload",
            {"id": doc.id, "filename": doc.filename, "kb_id": kb_id, "job_id": job_id},
        )
    if dispatch is not None:
        jobqueue.submit(job_id=dispatch)
    return {"doc": payload, "job_id": job_id}


@router.delete("/my/docs/{doc_id}")
def delete_my_doc(doc_id: str) -> dict[str, Any]:
    with session_scope() as db:
        user = billing_user(db)
        row = user_docs.delete_doc(db, user, doc_id)
        audit(db, None, "user_doc.delete", {"id": row.id, "filename": row.filename})
        return {"deleted": True, "id": row.id}


@router.get("/my/docs/{doc_id}/file")
def my_doc_file(doc_id: str) -> FileResponse:
    with session_scope() as db:
        user = billing_user(db)
        row = user_docs.get_doc(db, user.id, doc_id)
        path = user_docs.verify_stored_file(db, row)
        return FileResponse(path, media_type=row.mime or None, filename=row.filename)


@router.get("/my/qualifications")
def my_qualifications(kind: str = "", status: str = "") -> list[dict[str, Any]]:
    with session_scope() as db:
        user = billing_user(db)
        try:
            rows = qualifications.list_qualifications(
                db, user, kind=kind, status=status
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return [qualifications.qualification_payload(row) for row in rows]


@router.get("/my/qualifications/{qualification_id}")
def my_qualification(qualification_id: str) -> dict[str, Any]:
    with session_scope() as db:
        user = billing_user(db)
        try:
            row = qualifications.get_visible_qualification(
                db, user, qualification_id
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return qualifications.qualification_payload(row)


@router.post("/my/certificates/recognize")
async def recognize_certificate(
    file: UploadFile = File(...), target: str = Form(...)
) -> dict[str, Any]:
    raw_name = (file.filename or "").strip()
    content = await file.read(
        max(qualifications.MAX_EVIDENCE_BYTES, personnel.MAX_EVIDENCE_BYTES) + 1
    )
    with session_scope() as db:
        billing_user(db)
        try:
            return certificate_ocr.recognize_certificate(
                db, target=target, filename=raw_name, content=content
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/my/preflight")
def my_preflight(deadline: str = "") -> dict[str, Any]:
    raw = (deadline or "").strip()
    due: date | None = None
    if raw:
        try:
            due = date.fromisoformat(raw[:10])
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail="日期格式无效，应为 YYYY-MM-DD"
            ) from exc
    with session_scope() as db:
        user = billing_user(db)
        return qualifications.preflight(db, user, deadline=due)


@router.post("/my/qualifications", status_code=201)
def create_my_qualification(payload: QualificationCreate) -> dict[str, Any]:
    with session_scope() as db:
        user = billing_user(db)
        try:
            row = qualifications.create_qualification(
                db, user, payload.model_dump()
            )
        except qualifications.DuplicateRecord as exc:
            raise _duplicate_error(exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        audit(
            db,
            None,
            "qualification.create",
            {"id": row.id, "kind": row.kind, "name": row.name},
        )
        return qualifications.qualification_payload(row)


@router.patch("/my/qualifications/{qualification_id}")
def update_my_qualification(
    qualification_id: str, payload: QualificationUpdate
) -> dict[str, Any]:
    with session_scope() as db:
        user = billing_user(db)
        try:
            row = qualifications.update_qualification(
                db,
                user,
                qualification_id,
                payload.model_dump(exclude_unset=True),
            )
        except qualifications.DuplicateRecord as exc:
            raise _duplicate_error(exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        audit(
            db,
            None,
            "qualification.update",
            {"id": row.id, "keys": sorted(payload.model_fields_set)},
        )
        return qualifications.qualification_payload(row)


@router.delete("/my/qualifications/{qualification_id}")
def delete_my_qualification(qualification_id: str) -> dict[str, Any]:
    with session_scope() as db:
        user = billing_user(db)
        row = qualifications.delete_qualification(db, user, qualification_id)
        audit(
            db,
            None,
            "qualification.delete",
            {"id": row.id, "name": row.name},
        )
        return {"deleted": True, "id": row.id}


@router.post("/my/qualifications/{qualification_id}/evidence", status_code=201)
async def upload_my_qualification_evidence(
    qualification_id: str, file: UploadFile = File(...)
) -> dict[str, Any]:
    raw_name = (file.filename or "").strip()
    content = await file.read(qualifications.MAX_EVIDENCE_BYTES + 1)
    with session_scope() as db:
        user = billing_user(db)
        # 企业共享资质：成员也可上传证据（私有记录仍仅所有者可见）。
        row = qualifications.get_visible_qualification(db, user, qualification_id)
        try:
            entry = qualifications.add_evidence(db, row, raw_name, content)
        except qualifications.DuplicateRecord as exc:
            raise _duplicate_error(exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        audit(
            db,
            None,
            "qualification.evidence",
            {"id": row.id, "filename": entry["filename"]},
        )
        return qualifications.qualification_payload(row)


@router.get("/my/qualifications/{qualification_id}/evidence/{filename}")
def my_qualification_evidence(
    qualification_id: str, filename: str
) -> FileResponse:
    with session_scope() as db:
        user = billing_user(db)
        row = qualifications.get_visible_qualification(db, user, qualification_id)
        path = qualifications.evidence_path(db, row, filename)
        media = mimetypes.guess_type(path.name)[0]
        return FileResponse(path, media_type=media, filename=path.name)


@router.delete("/my/qualifications/{qualification_id}/evidence/{filename}")
def delete_my_qualification_evidence(
    qualification_id: str, filename: str
) -> dict[str, Any]:
    with session_scope() as db:
        user = billing_user(db)
        row = qualifications.get_visible_qualification(db, user, qualification_id)
        name = qualifications.delete_evidence(db, row, filename)
        audit(
            db,
            None,
            "qualification.evidence",
            {"id": row.id, "filename": name, "action": "delete"},
        )
        return {"deleted": True, "filename": name}


@router.get("/my/personnel")
def my_personnel() -> list[dict[str, Any]]:
    with session_scope() as db:
        user = billing_user(db)
        rows = personnel.list_personnel(db, user)
        return [personnel.person_payload(row) for row in rows]


@router.post("/my/personnel", status_code=201)
def create_my_personnel(payload: PersonnelCreate) -> dict[str, Any]:
    with session_scope() as db:
        user = billing_user(db)
        try:
            row = personnel.create_personnel(db, user, payload.model_dump())
        except qualifications.DuplicateRecord as exc:
            raise _duplicate_error(exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        audit(
            db,
            None,
            "personnel.create",
            {"id": row.id, "name": row.name},
        )
        return personnel.person_payload(row)


@router.patch("/my/personnel/{person_id}")
def update_my_personnel(
    person_id: str, payload: PersonnelUpdate
) -> dict[str, Any]:
    with session_scope() as db:
        user = billing_user(db)
        try:
            row = personnel.update_personnel(
                db, user, person_id, payload.model_dump(exclude_unset=True)
            )
        except qualifications.DuplicateRecord as exc:
            raise _duplicate_error(exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        audit(
            db,
            None,
            "personnel.update",
            {"id": row.id, "keys": sorted(payload.model_fields_set)},
        )
        return personnel.person_payload(row)


@router.delete("/my/personnel/{person_id}")
def delete_my_personnel(person_id: str) -> dict[str, Any]:
    with session_scope() as db:
        user = billing_user(db)
        row = personnel.delete_personnel(db, user, person_id)
        audit(
            db,
            None,
            "personnel.delete",
            {"id": row.id, "name": row.name},
        )
        return {"deleted": True, "id": row.id}


@router.post("/my/personnel/{person_id}/evidence", status_code=201)
async def upload_my_personnel_evidence(
    person_id: str, file: UploadFile = File(...)
) -> dict[str, Any]:
    raw_name = (file.filename or "").strip()
    content = await file.read(personnel.MAX_EVIDENCE_BYTES + 1)
    with session_scope() as db:
        user = billing_user(db)
        # 企业共享人员：成员也可上传证据。
        row = personnel.find_visible_personnel(db, user, person_id)
        try:
            entry = personnel.add_evidence(db, row, raw_name, content)
        except qualifications.DuplicateRecord as exc:
            raise _duplicate_error(exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        audit(
            db,
            None,
            "personnel.evidence",
            {"id": row.id, "filename": entry["filename"]},
        )
        return personnel.person_payload(row)


@router.get("/my/personnel/{person_id}/evidence/{filename}")
def my_personnel_evidence(person_id: str, filename: str) -> FileResponse:
    with session_scope() as db:
        user = billing_user(db)
        row = personnel.find_visible_personnel(db, user, person_id)
        path = personnel.evidence_path(db, row, filename)
        media = mimetypes.guess_type(path.name)[0]
        return FileResponse(path, media_type=media, filename=path.name)


@router.delete("/my/personnel/{person_id}/evidence/{filename}")
def delete_my_personnel_evidence(
    person_id: str, filename: str
) -> dict[str, Any]:
    with session_scope() as db:
        user = billing_user(db)
        row = personnel.find_visible_personnel(db, user, person_id)
        name = personnel.delete_evidence(db, row, filename)
        audit(
            db,
            None,
            "personnel.evidence",
            {"id": row.id, "filename": name, "action": "delete"},
        )
        return {"deleted": True, "filename": name}


