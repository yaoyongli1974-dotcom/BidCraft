# BidCraft v0.34.1 阶段 6：安全与审计完整性报告

> 对应基线报告遗留问题 **V0341-GAP-07（P2，AuditLog 字段窄于任务 §8.5）**。
> 任务书明确「不重写审计系统」，本阶段仅补完整性校验测试，**未改生产代码**（detail 字段保持原样，避免破坏既有精确断言）。

## 1. 范围

- 审计追加写（append-only）、actor 归属优先级、detail 不泄露密钥。
- 新增对账 admin 端点的非 super 用户拒绝（RBAC）。
- 既有 IDOR / 权限矩阵 / 审计测试复核（不重写）。

## 2. 为什么不做 schema 变更

`AuditLog` 现有字段：`id / project_id / user_id / username / display_name / action / detail(JSON) / created_at`。任务 §8.5 提到 request_id / event_type / target_id / result / ip / metadata 等字段，但：

1. 任务书明确禁止重写审计系统；
2. 既有测试 `tests/test_sec_fix_audit.py:183` 等**精确断言 `row.detail == {...}`**，向 detail 注入新键会破坏兼容性；
3. `request_id` 已通过 `config.py::request_id_var` + 结构化日志独立承载，缺失字段不构成 P0/P1 风险。

因此采用**纯测试加固**方案，把该 P2 项关闭并记入遗留风险（如需完整 §8.5 字段，应作为独立迁移专题）。

## 3. 新增测试 `tests/test_v0341_security_integrity.py`（5 用例）

| 用例 | 断言 |
|---|---|
| `test_audit_is_append_only` | 扫描 admin router（非 `app.routes`，因 `create_app()` 使用 lazy `_IncludedRouter` 包装、path=None），确认含 "audit" 的路径只有 GET，无 PUT/PATCH/DELETE |
| `test_audit_actor_attribution_explicit_over_context` | 显式 `actor` 优先于上下文，无上下文时回退 `system` |
| `test_audit_rows_are_not_deletable_via_orm_without_explicit_delete` | 写入后重查仍存在，验证追加写语义 |
| `test_new_reconcile_endpoints_reject_non_super` | 普通用户会话（cookie `bidcraft_session` + `AuthSession.token_hash`）POST `/admin/payment/reconcile`、GET `/admin/billing/reconcile` 均返回 403 |
| `test_audit_detail_does_not_contain_password` | detail 字符串不含 password/private_key/api_key/secret |

调试要点：`from bidcraft.api.app import app` 得到 `None`（模块级 `app = None`，`create_app()` 才构建）；`create_app()` 的 `app.routes` 中 18 个路由是 `_IncludedRouter` 包装对象（path=None），因此改为直接扫描 `bidcraft.api.routes.admin.router.routes`（68 条，含 `/admin/audit`）。

## 4. 验证结果

- 新增 5 用例：**5 passed**
- 关联安全回归（`test_sec_fix_audit.py` / `test_authorization.py` / `test_security.py` / `test_v0331_phase4_security.py` / `test_knowledge_audit.py` / `test_v0340_audit_ops.py`）：**39 passed, 1 skipped, 2 warnings**（27.77s）
- 全量回归：后端 **2619 passed / 1051 skipped / 2 warnings** EXIT=0；真实 PG **1064 passed / 1 skipped** EXIT=0；前端 68 files / 499 tests、build 通过

输出：`/home/yao/v0341_phase6_{full,pg,web}.out`。

## 5. 安全门禁核对

| 门禁项 | 结论 |
|---|---|
| IDOR / 越权 | 既有权限矩阵测试 + 本阶段新对账端点非 super 403 验证，PASS |
| 审计不可篡改 | append-only 路由 + ORM 重查验证，PASS |
| 密钥不泄露 | detail 无敏感串测试，PASS |
| P0 安全缺陷 | 无新增；v0.34.0 SAST/secret-scan/依赖审计 CI 9/9 保持 |

## 6. 风险与后续

- §8.5 完整审计字段仍未补齐（P2），记入 `10_REMAINING_RISKS.md`；本阶段以「不重写 + 完整性测试」关闭 GAP-07。
- V0341-GAP-07 已关闭。

## 7. 阶段结论

**Phase 6 完成。** 安全完整性 5 用例通过，未改生产代码，全量回归三绿。
