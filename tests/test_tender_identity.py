from __future__ import annotations

from bidcraft.tender_identity import identity_warnings


def test_identity_warnings_accept_same_project_variants():
    assert (
        identity_warnings(
            project_name="某园区智能化工程（一期）",
            profile_name="某园区智能化工程（一期）",
            project_number="ZB-2026-0412",
            tender_number="JSZB-2026-118",
            extracted_name="某园区智能化工程（一期）",
            extracted_number="ZB-2026-0412",
            extracted_tender_number="JSZB-2026-118",
        )
        == []
    )
    # 名称带后缀仍视为同一项目
    assert (
        identity_warnings(
            project_name="某园区智能化工程",
            extracted_name="某园区智能化工程（一期）",
        )
        == []
    )


def test_identity_warnings_flag_wrong_project():
    result = identity_warnings(
        project_name="完全无关的项目",
        extracted_name="某园区智能化工程（一期）",
        extracted_number="ZB-2026-0412",
        project_number="OTHER-001",
    )
    assert len(result) == 2
    assert "项目名称" in result[0] and "传错" in result[0]
    assert "项目编号" in result[1]


def test_identity_warnings_skip_empty_baselines_and_tolerate_code_prefix():
    assert identity_warnings(extracted_name="任意项目", extracted_number="ZB-1") == []
    assert (
        identity_warnings(
            project_number="ZB-2026-0412",
            extracted_number="2026-0412",
        )
        == []
    )
