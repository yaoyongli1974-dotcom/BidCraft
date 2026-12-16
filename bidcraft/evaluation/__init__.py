"""投标质量评估中心（对标易标第四批 v0.27.0）。

把现有规则核对、★/▲ 判定、来源追溯、评分覆盖、章节确认、导出门禁等结果
**聚合**成一份可审计的质量报告。刻意不重复实现任何合规/判定规则——本包只读
现有权威组件的结果。
"""

from .commercial import collect_commercial_completeness
from .coverage import (
    calculate_chapter_coverage,
    calculate_evidence_coverage,
    calculate_plan_coverage,
    calculate_requirement_coverage,
    calculate_scoring_coverage,
    collect_coverage_findings,
)
from .learning import (
    LESSON_LABEL,
    MAX_LESSONS,
    lesson_items,
    lessons_block,
    lessons_payload,
)
from .quality_calibration import (
    binned_calibration,
    brier_score,
    calibrate_ratings,
    collect_quality_calibration,
    expert_status,
    load_ratings,
    pearson_correlation,
    spearman_correlation,
)
from .quality_metrics import collect_quality_metrics
from .remediation import (
    RemediationError,
    add_finding_evidence,
    assign_finding,
    evidence_file,
    finding_detail,
)
from .report import (
    FINDING_STATUSES,
    build_quality_report,
    find_report_for_job,
    finding_for_project,
    finding_payload,
    list_reports,
    load_report,
    report_payload,
    update_finding,
)
from .retrieval_metrics import (
    collect_retrieval_metrics,
    evaluate_benchmark,
    load_benchmark,
    mrr,
    ndcg_at_k,
    precision_at_k,
    recall_at_k,
    retrieval_status,
)
from .risk import (
    build_risk_recommendations,
    calculate_risk_summary,
    classify_quality_risks,
    collect_project_risks,
    collect_tool_audit_failures,
)
from .scorer import (
    DIMENSION_WEIGHTS,
    calculate_dimension_scores,
    calculate_overall_quality,
    evaluate_project_quality,
)
from .tender_dataset import DATASET_SCHEMA, dataset_status, load_dataset
from .tender_quality import collect_tender_quality
from .version_diff import report_diff

__all__ = [
    "DATASET_SCHEMA",
    "DIMENSION_WEIGHTS",
    "FINDING_STATUSES",
    "LESSON_LABEL",
    "MAX_LESSONS",
    "RemediationError",
    "add_finding_evidence",
    "assign_finding",
    "binned_calibration",
    "brier_score",
    "build_quality_report",
    "build_risk_recommendations",
    "calculate_chapter_coverage",
    "calculate_dimension_scores",
    "calculate_evidence_coverage",
    "calculate_overall_quality",
    "calculate_plan_coverage",
    "calculate_requirement_coverage",
    "calculate_risk_summary",
    "calculate_scoring_coverage",
    "calibrate_ratings",
    "classify_quality_risks",
    "collect_commercial_completeness",
    "collect_coverage_findings",
    "collect_project_risks",
    "collect_quality_calibration",
    "collect_quality_metrics",
    "collect_retrieval_metrics",
    "collect_tender_quality",
    "collect_tool_audit_failures",
    "dataset_status",
    "evaluate_benchmark",
    "evaluate_project_quality",
    "evidence_file",
    "expert_status",
    "find_report_for_job",
    "finding_detail",
    "finding_for_project",
    "finding_payload",
    "lesson_items",
    "lessons_block",
    "lessons_payload",
    "list_reports",
    "load_benchmark",
    "load_dataset",
    "load_ratings",
    "load_report",
    "mrr",
    "ndcg_at_k",
    "pearson_correlation",
    "precision_at_k",
    "recall_at_k",
    "report_diff",
    "report_payload",
    "retrieval_status",
    "spearman_correlation",
    "update_finding",
]
