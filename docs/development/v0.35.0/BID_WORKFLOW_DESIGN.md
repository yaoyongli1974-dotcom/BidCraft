# 投标里程碑与任务协作设计（P1-04）

## 默认里程碑阶段（`bidcraft/collaboration/workflow.py`）

`registration` 项目登记 → `analysis` 招标文件分析 → `decision` 投标决策 → `scheme` 方案编制 → `commercial` 商务标编制 → `review` 内部审核 → `blind_check` 暗标检查 → `final_qa` 最终质检 → `delivery` 文件交付 → `retro` 结果复盘。

支持项目自定义里程碑（`POST /projects/{ref}/milestones`，`key` 项目内唯一）。

## 阶段流转与前置条件

- 状态：`pending / active / blocked / skipped / done`；`done` 只能通过 `advance` 进入。
- 推进（`advance`）由服务端校验前置条件：最终交付（`delivery`）前必须满足必要审批/质检/暗标检查等真实业务状态；不满足返回 409。
- 回退（`rollback`）必须填写 ≥4 字原因并写审计；可回到 `active/pending/blocked/skipped`。
- 并发：请求携带 `updated_at` 乐观锁，过期返回 409。
- 任务状态与业务一致：任务有 `open / in_progress / blocked / done / cancelled`、优先级、截止时间、协作人、附件、整改记录；逾期由服务端按 `due_at < now` 推导。

## 任务与附件

- 负责人/协作人必须是项目成员（服务端校验）。
- 任务附件保存在项目目录内，上传有大小/数量限制与路径净化；下载按任务归属定位。
- 整改记录 append-only（`POST /tasks/{id}/rectify`）。
- 审计：`milestone.seed / milestone.advance / milestone.rollback / milestone.* / task.*` 等。

## API（`/projects` 命名空间）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/projects/{ref}/milestones` | 里程碑列表（未初始化返回空，不自动播种） |
| POST | `/projects/{ref}/milestones/seed` | 按默认阶段初始化（幂等） |
| POST / PUT / DELETE | `/projects/{ref}/milestones[/{id}]` | 自定义阶段的增改删 |
| POST | `/projects/{ref}/milestones/{id}/advance` | 推进（校验前置条件） |
| POST | `/projects/{ref}/milestones/{id}/rollback` | 回退（原因 ≥4 字） |
| GET / POST | `/projects/{ref}/tasks` | 任务列表（过滤 milestone/status/assignee/overdue_only）与创建 |
| PUT / DELETE | `/projects/{ref}/tasks/{id}` | 编辑（乐观锁）/ 删除 |
| POST | `/projects/{ref}/tasks/{id}/rectify` | 追加整改记录 |
| POST / GET / DELETE | `/projects/{ref}/tasks/{id}/attachments[/{name}]` | 附件上传/下载/删除 |

## 数据库（迁移 `0028_bid_workflow`）

- `bid_milestones`：project_id、key、name、position、status、owner_id、due_at、requirements JSON、note、timestamps；项目内唯一约束 `(project_id, key)`。
- `bid_tasks`：project_id、milestone_id、title、description、assignee_id、collaborators JSON、due_at、priority、status、rectifications JSON、attachments JSON、timestamps；FK 显式 `ondelete`。
- 迁移与模型一致，SQLite/PostgreSQL 通用，幂等。

## 前端与测试

- `CollabTab` 内嵌 `BidWorkflowPanel`：里程碑初始化/推进/回退、任务创建/完成、逾期标记。
- 后端测试：`tests/test_bid_milestones.py`、`tests/test_bid_task_permissions.py`、`tests/test_bid_delivery_workflow.py`（跨项目权限、并发 409、阶段回退、前置条件、逾期）。

## 限制与风险

- 前置条件依赖既有审批/质检/暗标状态，若相关模块未启用则按「无该前置数据」判定；不伪造进度。
- 未实现里程碑甘特图与自定义工作流引擎（按任务书本轮范围）。
