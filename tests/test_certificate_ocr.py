"""证书识别与重复登记拦截的聚焦回归。"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

SAMPLE_QUALIFICATION = """资质证书
资质名称：电子与智能化工程专业承包二级
证书编号：D234567890
持证人：某某科技有限公司
发证机关：省住房和城乡建设厅
发证日期：2024年1月1日
有效期至：2027年12月31日
"""

SAMPLE_PERSON = """一级建造师注册证书
证书名称：一级建造师注册证书
姓名：张三
证书编号：P-2026-001
发证单位：住房和城乡建设部
有效期起：2023-05-01
有效期至：2026-04-30
注册专业：机电工程
职务：项目经理
社保缴纳 24 个月
"""


def _client(username: str = "certuser"):
    from fastapi.testclient import TestClient

    from bidcraft.api import create_app

    client = TestClient(create_app())
    response = client.post(
        "/auth/register",
        json={
            "username": username,
            "password": "cert-pass-1",
            "display_name": username,
            "accept_terms": True,
        },
    )
    assert response.status_code == 201, response.text
    return client, response.json()["user"]


def test_extract_fields_from_chinese_certificate():
    from bidcraft.certificate_ocr import extract_fields

    fields = extract_fields(SAMPLE_QUALIFICATION, "qualification")
    assert fields["name"] == "电子与智能化工程专业承包二级"
    assert fields["cert_no"] == "D234567890"
    assert fields["holder"] == "某某科技有限公司"
    assert fields["issuer"] == "省住房和城乡建设厅"
    assert fields["valid_from"] == "2024-01-01"
    assert fields["valid_to"] == "2027-12-31"
    assert fields["kind"] == "license"

    person = extract_fields(SAMPLE_PERSON, "personnel")
    assert person["name"] == "一级建造师注册证书"
    assert person["holder"] == "张三"
    assert person["cert_no"] == "P-2026-001"
    assert person["valid_from"] == "2023-05-01"
    assert person["valid_to"] == "2026-04-30"
    assert person["specialty"] == "机电工程"
    assert person["title"] == "项目经理"
    assert person["social_months"] == 24
    assert person["kind"] == "person"


def test_recognize_route_returns_draft_without_writing(db, monkeypatch):
    from bidcraft import certificate_ocr

    monkeypatch.setattr(
        certificate_ocr,
        "_extract_text",
        lambda *args, **kwargs: SAMPLE_QUALIFICATION,
    )
    client, _user = _client("certdraft")
    response = client.post(
        "/my/certificates/recognize",
        files={"file": ("cert.png", b"fake-image", "image/png")},
        data={"target": "qualification"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["target"] == "qualification"
    assert body["kind"] == "license"
    assert body["cert_no"] == "D234567890"
    assert body["valid_to"] == "2027-12-31"
    assert body["confidence"] == "high"
    assert body["warnings"] == []
    assert "电子与智能化" in body["raw_text_preview"]
    # 识别不落库
    assert client.get("/my/qualifications").json() == []


def test_recognize_route_rejects_bad_target_and_suffix(db):
    client, _user = _client("certbad")
    bad_target = client.post(
        "/my/certificates/recognize",
        files={"file": ("cert.png", b"fake", "image/png")},
        data={"target": "bogus"},
    )
    assert bad_target.status_code == 400
    bad_suffix = client.post(
        "/my/certificates/recognize",
        files={"file": ("cert.exe", b"MZ", "application/octet-stream")},
        data={"target": "qualification"},
    )
    assert bad_suffix.status_code == 400
    assert "仅支持" in bad_suffix.json()["detail"]


def test_dedup_normalization():
    from bidcraft.qualifications import normalize_cert_no, normalize_text

    assert normalize_cert_no(" ｄ－２３４ ５６７_８９０—/ ") == "D234567890"
    assert normalize_cert_no("D-234/567_890") == "D234567890"
    assert normalize_text(" 某某 科技（集团）有限公司 ") == "某某科技集团有限公司"


def _create_qualification(client, **overrides):
    body = {
        "kind": "license",
        "name": "电子与智能化工程专业承包二级",
        "holder": "某某科技有限公司",
        "cert_no": "D234567890",
        "issuer": "省住建厅",
        "valid_from": "2024-01-01",
        "valid_to": "2027-12-31",
    }
    body.update(overrides)
    response = client.post("/my/qualifications", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def test_qualification_duplicate_cert_no_blocked_and_update_allowed(db):
    owner, _user = _client("qualdup")
    existing = _create_qualification(owner)

    duplicate = owner.post(
        "/my/qualifications",
        json={
            "kind": "license",
            "name": "另一个名称",
            "holder": "另一家公司",
            "cert_no": " d－234 567_890 ",
        },
    )
    assert duplicate.status_code == 409
    detail = duplicate.json()["detail"]
    assert detail["reason"] == "cert_no"
    assert detail["duplicate_id"] == existing["id"]
    assert "现有记录" in detail["message"]

    # 续期 = 更新现有记录，而不是新登记；自身不与自己冲突。
    renewed = owner.patch(
        f"/my/qualifications/{existing['id']}",
        json={"cert_no": "D-234567890", "valid_to": "2030-12-31"},
    )
    assert renewed.status_code == 200, renewed.text
    assert renewed.json()["valid_to"] == "2030-12-31"


def test_qualification_duplicate_name_holder_fallback(db):
    owner, _user = _client("qualname")
    first = _create_qualification(
        owner, name="安全生产许可证", cert_no="", holder="某某科技有限公司"
    )
    same = owner.post(
        "/my/qualifications",
        json={
            "kind": "safety",
            "name": "安全生产许可证",
            "holder": "某某科技有限公司",
            "cert_no": "",
        },
    )
    assert same.status_code == 409
    detail = same.json()["detail"]
    assert detail["reason"] == "name_holder"
    assert detail["duplicate_id"] == first["id"]
    assert "现有记录" in detail["message"]
    # 同 scope 不同持有人不冲突（证书号为空也不再误判）。
    other = owner.post(
        "/my/qualifications",
        json={
            "kind": "safety",
            "name": "安全生产许可证",
            "holder": "另一家公司",
            "cert_no": "",
        },
    )
    assert other.status_code == 201, other.text


def _create_person(client, **overrides):
    body = {
        "name": "张三",
        "title": "项目经理",
        "specialty": "机电工程",
        "cert_name": "一级建造师注册证书",
        "cert_no": "P-2026-001",
        "issuer": "住房和城乡建设部",
        "valid_from": "2023-05-01",
        "valid_to": "2026-04-30",
        "social_months": 24,
        "locked": False,
        "note": "",
    }
    body.update(overrides)
    response = client.post("/my/personnel", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def test_personnel_certificate_fields_and_duplicate_block(db):
    owner, _user = _client("persondup")
    existing = _create_person(owner)
    assert existing["cert_name"] == "一级建造师注册证书"
    assert existing["issuer"] == "住房和城乡建设部"
    assert existing["valid_from"] == "2023-05-01"
    assert existing["valid_to"] == "2026-04-30"
    assert existing["evidence"] == []

    duplicate = owner.post(
        "/my/personnel",
        json={"name": "张三", "cert_no": " p－2026 001 "},
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"]["reason"] == "cert_no"
    assert duplicate.json()["detail"]["duplicate_id"] == existing["id"]

    renewed = owner.patch(
        f"/my/personnel/{existing['id']}",
        json={"cert_no": "P2026001", "valid_to": "2028-04-30"},
    )
    assert renewed.status_code == 200, renewed.text
    assert renewed.json()["valid_to"] == "2028-04-30"

    # 证书号为空时按姓名回退；同名不同证书号仍可登记（不同证书）。
    first_blank = _create_person(owner, name="李四", cert_no="")
    same_name = owner.post("/my/personnel", json={"name": "李四", "cert_no": ""})
    assert same_name.status_code == 409
    assert same_name.json()["detail"]["reason"] == "name_holder"
    assert same_name.json()["detail"]["duplicate_id"] == first_blank["id"]


def test_personnel_evidence_routes_and_sha256_dedup(db):
    owner, _user = _client("personevidence")
    other, _other = _client("personevidence2")
    person = _create_person(owner)
    person_id = person["id"]

    uploaded = owner.post(
        f"/my/personnel/{person_id}/evidence",
        files={"file": ("注册证书.png", b"\x89PNG\r\n\x1a\ncert", "image/png")},
    )
    assert uploaded.status_code == 201, uploaded.text
    body = uploaded.json()
    assert len(body["evidence"]) == 1
    entry = body["evidence"][0]
    assert entry["filename"] == "注册证书.png"
    assert entry["sha256"]

    duplicate = owner.post(
        f"/my/personnel/{person_id}/evidence",
        files={"file": ("副本.png", b"\x89PNG\r\n\x1a\ncert", "image/png")},
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"]["reason"] == "evidence_sha256"
    assert duplicate.json()["detail"]["duplicate_id"] == person_id

    downloaded = owner.get(
        f"/my/personnel/{person_id}/evidence/注册证书.png"
    )
    assert downloaded.status_code == 200
    assert downloaded.content == b"\x89PNG\r\n\x1a\ncert"
    assert other.get(
        f"/my/personnel/{person_id}/evidence/注册证书.png"
    ).status_code == 404

    deleted = owner.delete(
        f"/my/personnel/{person_id}/evidence/注册证书.png"
    )
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "filename": "注册证书.png"}
    assert owner.get("/my/personnel").json()[0]["evidence"] == []


def test_qualification_detail_route_visibility(db):
    owner, _user = _client("qualdetail")
    other, _other = _client("qualdetail2")
    created = _create_qualification(owner)

    visible = owner.get(f"/my/qualifications/{created['id']}")
    assert visible.status_code == 200
    assert visible.json()["id"] == created["id"]
    assert visible.json()["cert_no"] == "D234567890"
    assert other.get(f"/my/qualifications/{created['id']}").status_code == 404
