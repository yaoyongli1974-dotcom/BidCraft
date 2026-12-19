"""项目协作与版本管理（对标易标第三批 v0.26.0）。

模块划分：

* :mod:`bidcraft.collaboration.locks` —— 章节编辑锁（与审核锁分离）；
* :mod:`bidcraft.collaboration.revisions` —— 正文修订快照 / 对比 / 回滚；
* :mod:`bidcraft.collaboration.assignments` —— 章节责任分工；
* :mod:`bidcraft.collaboration.workflow` —— 投标里程碑流程与任务协作
  （P1-04：前置条件闸门 / 回滚留因 / 附件 / 整改 / 乐观并发）。

领域层只操作 ``Session``，不感知 HTTP；事务提交由调用方（``session_scope``）
负责。路由层见 :mod:`bidcraft.api.routes.collaboration`。
"""

from __future__ import annotations

from .assignments import (
    ASSIGNMENT_STATUSES,
    AssignmentError,
    assign_chapter,
    assignment_payload,
    complete_assignment,
    list_assignments,
    update_assignment,
)
from .locks import (
    DEFAULT_LOCK_TTL_SECONDS,
    acquire_section_lock,
    check_section_lock,
    reap_expired_locks,
    release_section_lock,
    renew_section_lock,
)
from .revisions import (
    RestoreBlocked,
    diff_section_revision,
    get_section_revision,
    list_section_revisions,
    restore_section_revision,
    revision_payload,
    save_section_revision,
    snapshot_on_save,
)
from .workflow import (
    BID_MILESTONE_STATUSES,
    BID_TASK_PRIORITIES,
    BID_TASK_STATUSES,
    DEFAULT_MILESTONE_PHASES,
    TASK_ATTACHMENT_MAX_BYTES,
    TASK_ATTACHMENT_SUFFIXES,
    ConcurrencyError,
    MilestoneBlocked,
    WorkflowError,
    add_rectification,
    advance_milestone,
    create_milestone,
    create_task,
    delete_attachment,
    delete_milestone,
    delete_task,
    evaluate_conditions,
    list_milestones,
    list_tasks,
    milestone_payload,
    resolve_attachment_path,
    rollback_milestone,
    seed_default_milestones,
    task_attachment_path,
    task_payload,
    update_milestone,
    update_task,
    upload_attachment,
)

__all__ = [
    "ASSIGNMENT_STATUSES",
    "BID_MILESTONE_STATUSES",
    "BID_TASK_PRIORITIES",
    "BID_TASK_STATUSES",
    "DEFAULT_LOCK_TTL_SECONDS",
    "DEFAULT_MILESTONE_PHASES",
    "TASK_ATTACHMENT_MAX_BYTES",
    "TASK_ATTACHMENT_SUFFIXES",
    "AssignmentError",
    "ConcurrencyError",
    "MilestoneBlocked",
    "RestoreBlocked",
    "WorkflowError",
    "acquire_section_lock",
    "add_rectification",
    "advance_milestone",
    "assign_chapter",
    "assignment_payload",
    "check_section_lock",
    "complete_assignment",
    "create_milestone",
    "create_task",
    "delete_attachment",
    "delete_milestone",
    "delete_task",
    "diff_section_revision",
    "evaluate_conditions",
    "get_section_revision",
    "list_assignments",
    "list_milestones",
    "list_section_revisions",
    "list_tasks",
    "milestone_payload",
    "reap_expired_locks",
    "release_section_lock",
    "renew_section_lock",
    "resolve_attachment_path",
    "restore_section_revision",
    "revision_payload",
    "rollback_milestone",
    "save_section_revision",
    "seed_default_milestones",
    "snapshot_on_save",
    "task_attachment_path",
    "task_payload",
    "update_assignment",
    "update_milestone",
    "update_task",
    "upload_attachment",
]
