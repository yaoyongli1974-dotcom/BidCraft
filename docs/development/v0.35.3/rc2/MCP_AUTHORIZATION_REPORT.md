# MCP / CLI / HTTP 强制最终交付权限统一报告（MCP_AUTHORIZATION_REPORT）

提交：`f10a854`

## 1. 现状问题（v0.35.3 基线）

| 入口 | 调用 `deliver_final` 的 force 处理 |
|---|---|
| HTTP `_export_final` | `force=True` 时角色必须是 owner/admin（403 预检）+ `authorize_force=lambda: _require_owner(role)` |
| CLI `export --purpose final --force` | 无 `authorize_force` → 服务层 `enforce_export_gate(force=True)` 因 `authorize_force=None` 跳过权限校验，直接放行 |
| MCP `export_document purpose=final force=true` | 无 `authorize_force` → 同上，**MCP 进程持有服务权限即隐式拥有强制交付能力** |

## 2. 整改

### 2.1 服务层 fail-closed（`bidcraft/final_delivery.py::deliver_final`）

```python
if force:
    if authorize_force is None:
        raise FinalDeliveryError(403, "强制最终交付缺少授权上下文：仅项目负责人/管理员可强制最终交付" + ...)
    reason = (force_reason or "").strip()
    if len(reason) < 4:
        raise FinalDeliveryError(400, "强制最终交付必须填写不少于 4 个字的原因")
```

* 在建立候选行、运行任何渲染/质检之前校验（不产生任何记录或文件）；
* `source == "mcp"` 的错误文案附加「（当前入口不支持强制最终交付）」；
* 与 `export_gate.enforce_export_gate` 的原因长度/权限口径一致（服务层先拦，gate 仍会再检查）。

### 2.2 HTTP（不变语义，路径收敛）

`_export_final`：`payload.force and role not in {"owner","admin"}` → 403；随后 `deliver_final(..., authorize_force=lambda: _require_owner(role))`。

### 2.3 CLI（显式本机管理员边界）

`bidcraft/cli.py`：
* 新增 `_cli_local_admin_authorize()`：本机 CLI 是受信任管理员边界（与 HTTP/MCP 区分）；
* `export --purpose final --force` 显式传 `authorize_force=_cli_local_admin_authorize`（仅 force=True 时传）；
* 原因 <4 字由服务层 400 → CLI exit 1；
* 审计：`export.final` + `delivery.final_force` 记录 `source=cli`、`forced=true`、`force_reason`、`actor=system`。

### 2.4 MCP（默认拒绝强制最终交付）

`bidcraft/mcp.py::_tool_export_document`：
* `purpose == "final" and force` → 直接 `ToolError("MCP 不支持强制最终交付（缺少可信的项目负责人身份上下文）…")`；
* 只读模式依旧先拒绝所有导出；
* 非 force 的 final 仍可用（`actor="system", source="mcp"`）；
* 工具 `description` 更新说明：PDF 不支持 final；`force=true` 仅适用 draft/preview；MCP 无项目角色上下文，final 的 force 一律拒绝，请由项目负责人在 Web/HTTP 或本机 CLI 执行；
* 参数无法伪造管理员：schema 无 role/actor 参数，`additionalProperties: false`。

## 3. 测试（`tests/test_final_delivery_authorization.py`，6 passed）

| 用例 | 覆盖 |
|---|---|
| `test_http_owner_force_final_with_reason_and_audit` | owner：短原因 400；≥4 字 200；`export.final` detail source=http / forced=true / force_reason / actor=fa-owner / user_id / sha256 |
| `test_http_admin_force_final_allowed` | super_admin effective role=admin → 200 |
| `test_http_editor_and_viewer_force_final_rejected` | editor/viewer → 403，无 published，无成功审计 |
| `test_cli_normal_and_force_final_with_audit` | CLI normal final 成功；CLI force 调用服务时确实传入可调用 `authorize_force` 且 source=cli；审计含 source=cli/forced/force_reason/actor=system；原因「急」→ exit 1「4 个字」 |
| `test_mcp_force_final_denied_by_default` | MCP force final（只读与非只读）→ isError + 提示；无 published；MCP 非 force final 仍成功 |
| `test_deliver_final_force_without_context_fails_closed` | 直接调用 `deliver_final(force=True)` 无回调 → 403；有回调但原因过短 → 400；无 FinalDelivery 行 |

## 4. 遗留风险

* MCP 通过 stdio 由本机进程启动；若部署者把 MCP 暴露给多用户且外部能传 `force`，现被默认拒绝——若未来 MCP 接入真实用户身份（例如带 token），可以为其提供 `authorize_force` 回调，届时再打开。
* CLI 是「本机管理员」信任边界：任何能执行 CLI 的本机用户等同于管理员——与既有 `bidcraft run`/`bidcraft export --force` 的本地观念一致，写入文档（README / CLI help）。
