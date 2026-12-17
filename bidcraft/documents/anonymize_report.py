"""脱敏报告：发现清单、统计与 Markdown 渲染。

报告只呈现真实扫描/清洗结果：每条发现保留类别、风险、动作与位置；
统计口径为「发现 / 自动处置 / 待人工 / 未确认高风险」，高风险未确认
的项必须在报告里显式标注，绝不显示为「已通过」。
"""

from __future__ import annotations

from typing import Any

from .anonymize import ScanResult, sha256_file  # noqa: F401 - 便于调用方同点导入
from .anonymize_rules import (
    ACTION_KEEP_FLAG,
    RISK_HIGH,
    RULES_VERSION,
    category_label,
)


def build_scan_report(
    scan: ScanResult,
    *,
    source_filename: str = "",
    source_sha256: str = "",
    ocr_enabled: bool = False,
) -> dict[str, Any]:
    """把一次扫描结果转成可落库/可回显的报告字典。"""

    findings = [finding.to_dict() for finding in scan.findings]
    counts = scan.counts()
    high_pending = [
        item
        for item in findings
        if item["risk"] == RISK_HIGH and item["verdict"] != "confirmed"
    ]
    # 通过判定不能只看发现数量：OCR 未检查/失败的图片、待替换的图片文本都必须阻断。
    image_pending = [
        item
        for item in findings
        if item.get("requires_image_replacement")
        and not item.get("replacement_sha256")
        and item.get("verdict") != "rejected"
    ]
    unchecked_images = int(counts.get("images_unchecked") or 0)
    passed = (
        not high_pending
        and counts["pending"] == 0
        and not image_pending
        and unchecked_images == 0
    )
    return {
        "rules_version": RULES_VERSION,
        "source_filename": source_filename,
        "source_sha256": source_sha256,
        "ocr_enabled": ocr_enabled,
        "images": scan.images,
        "findings": findings,
        "counts": counts,
        "unchecked": scan.unchecked,
        "issues": scan.issues,
        "high_risk_unconfirmed": len(high_pending),
        "image_pending": len(image_pending),
        "unchecked_images": unchecked_images,
        "passed": passed,
    }


def _md_escape(value: Any) -> str:
    return (
        str(value if value is not None else "")
        .replace("|", "\\|")
        .replace("\r", " ")
        .replace("\n", " ")
    )


def build_apply_report(
    *,
    job: dict[str, Any],
    findings: list[dict[str, Any]],
    residual: list[dict[str, Any]],
    validation: dict[str, Any],
    sanitized_sha256: str,
    rules_version: str = RULES_VERSION,
    images: list[dict[str, Any]] | None = None,
    unchecked: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """生成执行清洗后的最终报告（含残差复扫与格式校验）。"""

    unchecked = list(unchecked or [])
    images = list(images or [])
    images_replaced = [item for item in images if item.get("replacement_sha256")]
    images_unchecked = [
        item
        for item in unchecked
        if item.get("kind") == "image_ocr" and item.get("unchecked")
    ]
    image_pending = [
        item
        for item in findings
        if item.get("requires_image_replacement")
        and not item.get("replacement_sha256")
        and item.get("verdict") != "rejected"
    ]
    counts = {
        "found": sum(int(item.get("occurrences") or 1) for item in findings),
        "unique": len(findings),
        "replaced": sum(1 for item in findings if item.get("applied_action") == "replace"),
        "deleted": sum(1 for item in findings if item.get("applied_action") == "delete"),
        "kept": sum(1 for item in findings if item.get("applied_action") == "keep_flag"),
        "residual": len(residual),
        "unchecked": len(images_unchecked),
        "images_total": len(images),
        "images_checked": len(images) - len(images_unchecked),
        "images_unchecked": len(images_unchecked),
        "images_replaced": len(images_replaced),
        "images_pending_replace": len(image_pending),
    }
    high_unconfirmed = [
        item
        for item in findings
        if item.get("risk") == RISK_HIGH and item.get("applied_action") == ACTION_KEEP_FLAG
    ]
    # 通过条件：格式校验通过 + 无残留 + 无未确认高风险 + 无待替换图片 + 无 OCR 未检查。
    passed = (
        bool(validation.get("valid"))
        and not residual
        and not high_unconfirmed
        and not image_pending
        and not images_unchecked
        and bool(sanitized_sha256)
    )
    return {
        "rules_version": rules_version,
        "job": job,
        "counts": counts,
        "findings": findings,
        "residual": residual,
        "validation": validation,
        "sanitized_sha256": sanitized_sha256,
        "high_risk_unconfirmed": len(high_unconfirmed),
        "images": images,
        "unchecked": unchecked,
        "image_pending": len(image_pending),
        "images_unchecked": len(images_unchecked),
        "passed": passed,
    }


def render_markdown(report: dict[str, Any]) -> str:
    """把最终报告渲染成 Markdown（人工复核留档用）。"""

    counts = report.get("counts") or {}
    job = report.get("job") or {}
    validation = report.get("validation") or {}
    lines = [
        "# 文档脱敏报告",
        "",
        f"- 规则版本：`{_md_escape(report.get('rules_version'))}`",
        (
            f"- 源文件：`{_md_escape(job.get('source_filename') or '')}`"
            f"　源文件 SHA256：`{_md_escape(job.get('source_sha256') or '')}`"
        ),
        f"- 脱敏副本 SHA256：`{_md_escape(report.get('sanitized_sha256') or '')}`",
        (
            f"- 结论：**{'通过' if report.get('passed') else '未通过'}**"
            f"（格式校验：{'通过' if validation.get('valid') else '未通过'}，"
            f"残留命中：{counts.get('residual', 0)}，"
            f"高风险未确认：{report.get('high_risk_unconfirmed', 0)}）"
        ),
        "",
        "## 统计",
        "",
        f"- 发现：{counts.get('found', 0)} 处（去重 {counts.get('unique', 0)} 条）",
        f"- 自动处置：替换 {counts.get('replaced', 0)} 条，删除 {counts.get('deleted', 0)} 条",
        f"- 保留待人工：{counts.get('kept', 0)} 条",
        (
            f"- 图片：共 {counts.get('images_total', 0)} 张，"
            f"已检查 {counts.get('images_checked', 0)} 张，"
            f"未检查 {counts.get('images_unchecked', 0)} 张，"
            f"人工替换 {counts.get('images_replaced', 0)} 张"
        ),
        "",
        "## 发现明细",
        "",
        "| 类别 | 风险 | 动作 | 内容 | 位置 | 次数 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    findings = report.get("findings") or []
    if not findings:
        lines.append("（未发现敏感信息）")
    for item in findings:
        lines.append(
            "| {} | {} | {} | {} | {} | {} |".format(
                _md_escape(category_label(item.get("category") or "")),
                _md_escape(item.get("risk") or ""),
                _md_escape(item.get("applied_action") or item.get("action") or ""),
                _md_escape(item.get("matched_text") or ""),
                _md_escape(item.get("location") or ""),
                _md_escape(item.get("occurrences") or 1),
            )
        )
    residual = report.get("residual") or []
    if residual:
        lines += ["", "## 残留命中（清洗后仍存在）", ""]
        for item in residual:
            lines.append(
                f"- [{_md_escape(item.get('risk'))}] {_md_escape(item.get('matched_text'))}"
                f"（{_md_escape(item.get('location'))}）"
            )
    unchecked = report.get("unchecked") or []
    if unchecked:
        lines += ["", "## 未检查项", ""]
        for item in unchecked:
            lines.append(f"- {_md_escape(item)}")
    issues = (validation or {}).get("issues") or []
    if issues:
        lines += ["", "## 格式校验问题", ""]
        for issue in issues:
            lines.append(f"- [{_md_escape(issue.get('severity'))}] {_md_escape(issue.get('message'))}")
    return "\n".join(lines) + "\n"


def _md_text(value: Any) -> str:  # 兼容别名
    return _md_escape(value)


__all__ = [
    "build_apply_report",
    "build_scan_report",
    "render_markdown",
]
