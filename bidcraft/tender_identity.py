"""招标文件身份一致性提示（纯函数，无数据库 / 文件 IO）。

上传后立刻把抽取到的「项目名称 / 项目编号 / 招标编号」与项目已有资料
比对，只给出提示，不阻断上传。判定逻辑保持保守：缺一方、空值或看起来
属于同一项目的改写都不报警，避免正常重传被误判。
"""

from __future__ import annotations

from .knowledge_audit import similarity
from .textqa import _norm_value

# 名称相似度阈值：包含关系返回 1.0；非包含关系要求高度相似才不提示。
_NAME_THRESHOLD = 0.9


def _normal(value: object) -> str:
    return _norm_value("", str(value or "")).casefold()


def _names_match(extracted: str, baseline: str) -> bool:
    left, right = _normal(extracted), _normal(baseline)
    if not left or not right:
        return False
    return similarity(left, right) >= _NAME_THRESHOLD


def _codes_match(extracted: str, baseline: str) -> bool:
    left, right = _normal(extracted), _normal(baseline)
    if not left or not right:
        return False
    # 编号允许「包含」关系（同一编号的不同前缀写法），但不做模糊相似度。
    return left == right or left in right or right in left


def identity_warnings(
    *,
    project_name: str = "",
    profile_name: str = "",
    project_number: str = "",
    tender_number: str = "",
    extracted_name: str = "",
    extracted_number: str = "",
    extracted_tender_number: str = "",
) -> list[str]:
    """返回人可读的「可能传错招标文件」提示，空列表表示未发现异常。"""

    warnings: list[str] = []

    name_baselines = [item for item in (project_name, profile_name) if str(item or "").strip()]
    if (
        extracted_name
        and name_baselines
        and not any(_names_match(extracted_name, item) for item in name_baselines)
    ):
        warnings.append(
            f"招标文件中的项目名称「{extracted_name}」与项目资料「{name_baselines[0]}」不一致，请确认是否传错文件。"
        )

    if extracted_number and project_number and not _codes_match(extracted_number, project_number):
        warnings.append(
            f"招标文件中的项目编号「{extracted_number}」与项目已有编号「{project_number}」不一致，请确认是否传错文件。"
        )

    if (
        extracted_tender_number
        and tender_number
        and not _codes_match(extracted_tender_number, tender_number)
    ):
        warnings.append(
            f"招标文件中的招标编号「{extracted_tender_number}」与项目已有编号「{tender_number}」不一致，请确认是否传错文件。"
        )

    return warnings
