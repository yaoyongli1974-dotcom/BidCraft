# 质检多版本差异与整改闭环（P0-03）

## 版本关联

- 报告快照不可变：每次评估生成新 `QualityReport`（`report_version` 递增），历史报告与 finding 行不覆盖、不删除。
- 关联字段：`project_id`、`report_version`、`previous_report_id`（同谱系上一份报告）、`source`、`artifact_id`、`artifact_sha256`、`created_by`、`created_at`。
- 过程质量报告链接过程谱系上一份报告；交付质检报告链接同 artifact 谱系上一份报告。

## 问题差异（`bidcraft/evaluation/version_diff.py`）

- 计算入口：`report_diff(db, project_id, from_id, to_id)`（只读）。
- 匹配优先级：
  1. 稳定指纹：`evidence.fingerprint / stable_key / rule_id / code`；同指纹多行时用位置键消歧，仍冲突则进入 `unmatched`。
  2. 位置键：类别 + 规范化标题 + 证据位置/页码/条款/章节/要求/评分点锚点。
  3. 两者皆无的 finding 一律 `unmatched`，**禁止仅按标题判断已修复或新增**。
- 分类桶：`added`（新增）、`fixed`（已修复）、`persisting`（持续存在）、`reopened`（重新出现：旧版本已处置、新版本为 open）、`escalated`（风险等级升级）、`deescalated`（降级）、`unmatched`（无法确定对应关系，含 `side: from|to` 与 `reason`）。
- 摘要包含总数变化、各桶数量、阻断/高风险数量变化、综合分 delta、等级/结论变化；另附维度分变化、谱系信息与 `digest`（规范化 JSON 的 SHA256，保证可复现）。
- 不变量：`total_from = fixed + persisting + reopened + escalated + deescalated + unmatched_from`，`total_to = added + persisting + reopened + escalated + deescalated + unmatched_to`。

## 整改闭环（`bidcraft/evaluation/remediation.py`）

- finding 新增列：`assignee_id`（项目成员引用，应用层校验）、`due_at`、`evidence_files`（JSON 元数据：显示名/存储名/sha256/size/mime/上传人/时间）、`history`（append-only 事件：assign / status / reopen / evidence）、`reopened_at`、`reopened_by`。
- 支持动作：指派负责人（必须是项目 owner 或成员）、设置整改期限（YYYY-MM-DD 或 ISO，统一存 naive UTC）、上传整改证据（≤20MB，扩展名白名单，原子写 + sha256，写库失败清理文件）、处置（handled/ignored）、重新打开（清空处置结论并写 `reopened_at/by` 与历史）、逾期推导（open 且 `due_at < now`）。
- 历史结论保留：重开只清空当前处置字段，历史事件保留在 `history`，旧报告 finding 不动。
- 审计：`quality.finding_update`、`quality.finding_assign`、`quality.finding_assign.http`、`quality.finding_evidence`、`quality.finding_evidence.http`、`quality.finding.http`。

## API（`/projects` 命名空间）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/projects/{ref}/evaluation/reports/diff?from=&to=` | 两份报告差异（`from==to` 400；跨项目/不存在 404） |
| GET | `/projects/{ref}/evaluation/findings/{finding_id}` | finding 详情（含历史/负责人/证据/逾期） |
| POST | `/projects/{ref}/evaluation/findings/{finding_id}/assignment` | `{assignee, due_at?, note?}`（仅项目成员） |
| POST | `/projects/{ref}/evaluation/findings/{finding_id}/evidence` | multipart 上传整改证据 |
| GET | `/projects/{ref}/evaluation/findings/{finding_id}/evidence/{stored_name}` | 下载已登记证据 |
| PATCH | `/projects/{ref}/evaluation/findings/{finding_id}` | 既有处置/重开（新增历史与重开字段） |

## 前端

- `QualityDiffPanel`：选择版本 A/B，展示总问题变化、新增/修复/持续/重现/升降级/无法对应、阻断问题变化、维度分变化与差异指纹。
- `FindingRemediationPanel`：指派人/期限、上传证据、标记完成/重新打开与历史展开。
- 测试：`tests/test_quality_version_diff.py`、`tests/test_quality_finding_lifecycle.py`、`web/src/pages/tabs/QualityTab.versionDiff.test.tsx`。

## 限制与风险

- 指纹缺失的历史 finding 只能进入 `unmatched`（保守策略）。
- 证据文件随项目目录保存，备份/迁移需包含 `finding-evidence/` 目录。
- 未提供删除历史报告或 finding 的任何写接口（防虚假质量提升）。
