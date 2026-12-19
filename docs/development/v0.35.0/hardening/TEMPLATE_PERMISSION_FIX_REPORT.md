# 平台公共模板权限修复报告（P1-02）

## 修复前问题

- `can_read()`：平台模板只要 `enabled` 且状态属于 `draft/pending/approved/published` 即可被任何登录用户读取。
- `list_templates()` 的 platform 过滤只判断 `enabled=True`（未限定 published），且智能匹配独立过滤 `published/approved`。
- 直接按 template_id 的详情/版本/比较/实例化接口都复用 `can_read`，因此同样泄露未发布模板。

## 修复内容（`bidcraft/enterprise/templates.py`）

- `can_read()`：平台模板仅 `enabled=True AND review_status == published` 对普通用户公开；管理员（`_is_admin`）始终可读。
- `list_templates()`：platform scope 与“未指定 scope”的并集查询都追加 `review_status == published`（管理员不受限）。
- 智能匹配 `match_templates()`：只允许 `enabled and published` 平台模板进入普通用户结果（管理员仍可全量）；已发布的平台模板即使维度零命中也会出现在匹配结果并说明未命中维度。
- 直接访问接口（详情/版本列表/版本比较/实例化）统一复用上述判定：不可见 404，可见不可管理 403；实例化另外要求 `enabled` 且 published（或管理员）。
- 个人/企业模板权限未改动（个人仅创建人；企业成员可读、owner 可写）。

## 验证矩阵（`tests/test_enterprise_template_center.py::test_platform_template_strict_visibility_matrix`）

| 模板状态 | 普通用户访问（列表/详情/版本/比较/实例化/匹配） |
| --- | --- |
| draft | 全部拒绝 |
| pending | 全部拒绝 |
| approved（未发布） | 全部拒绝 |
| published + enabled | 全部允许 |
| published + disabled | 全部拒绝 |
| archived | 全部拒绝 |
| 管理员 | 任意状态可读可管理 |

另验证：未发布平台模板不出现在 `/projects/{ref}/template-matches`，发布后出现；个人/企业模板原有隔离无回归。

## 测试证据

- `tests/test_enterprise_template_center.py`：23 passed（4 个新增权限用例）。
- `tests/test_template_matching.py` 全部通过。

## 限制

- 平台模板仍仅管理员维护（无审核工作流 UI）；“公开读取”严格依赖 `enabled+published`，历史已发布且停用的模板会立即不可见（预期）。
